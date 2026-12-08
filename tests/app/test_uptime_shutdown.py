"""Verify final uptime is committed before the shared database closes."""

import asyncio
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from stupidbot import settings as config
from stupidbot.app.bot import StupidBot
from stupidbot.app.cog_loader import CogLoader
from stupidbot.common.asyncio import run_in_thread
from stupidbot.features.voice.facts import VoiceLifecycle, VoiceSnapshot
from stupidbot.features.voice.repository import VoiceRepository
from stupidbot.storage.database import Database, migrate, open_engine
from stupidbot.storage.schema import runtime_checkpoint
from tests.async_clock import simulated_time
from tests.features.voice.fixtures import raw_records, record
from tests.storage.fixtures import temporary_database


class TestUptimeShutdown(unittest.IsolatedAsyncioTestCase):
    async def test_autosave_skips_missed_checkpoints_after_suspend(self) -> None:
        bot = object.__new__(StupidBot)
        loop = bot.autosave_task
        loop.before_loop(AsyncMock())
        save = AsyncMock(return_value=1.0)
        interval = config.AUTOSAVE_UPTIME_INTERVAL

        with simulated_time() as clock, patch.object(bot, "save_state", new=save):
            task = loop.start()
            try:
                await clock.advance(0)
                save.assert_awaited_once()

                await clock.advance(12 * 60 * 60 + 1)
                await clock.advance(interval - 5)
                self.assertEqual(save.await_count, 2)

                await clock.advance(10)
                self.assertEqual(save.await_count, 3)
            finally:
                loop.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_autosave_retries_transient_database_errors_next_interval(
        self,
    ) -> None:
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        errors = (
            PoolTimeoutError("Pool checkout timed out"),
            OperationalError("checkpoint", None, busy),
        )
        interval = config.AUTOSAVE_UPTIME_INTERVAL
        for error in errors:
            with self.subTest(error=type(error).__name__):
                bot = object.__new__(StupidBot)
                loop = bot.autosave_task
                loop.before_loop(AsyncMock())
                save = AsyncMock(side_effect=(error, 1.0))
                with (
                    simulated_time() as clock,
                    patch.object(bot, "save_state", new=save),
                ):
                    task = loop.start()
                    try:
                        await clock.advance(0)
                        await clock.advance(interval - 5)
                        save.assert_awaited_once()

                        await clock.advance(10)
                        self.assertEqual(save.await_count, 2)
                        self.assertFalse(loop.failed())
                    finally:
                        loop.cancel()
                        await asyncio.gather(task, return_exceptions=True)

    async def test_unclassified_checkpoint_error_still_propagates(self) -> None:
        bot = object.__new__(StupidBot)
        error = OperationalError(
            "checkpoint", None, sqlite3.OperationalError("bad SQL")
        )
        with patch.object(bot, "save_state", side_effect=error):
            with self.assertRaises(OperationalError) as raised:
                await bot.autosave_task.coro(bot)
        self.assertIs(raised.exception, error)

    async def test_storage_closes_after_voice_or_final_uptime_failure(self) -> None:
        for failing_step in ("voice", "uptime"):
            with self.subTest(failing_step=failing_step):
                path, reader = await temporary_database(self)
                bot = StupidBot(
                    database_path=path, cog_loader=MagicMock(spec=CogLoader)
                )
                await bot.restore_state()
                journal = bot.create_voice_journal()
                failure = RuntimeError(f"{failing_step} failure")
                with (
                    patch.object(
                        journal,
                        "close",
                        new=AsyncMock(
                            side_effect=failure if failing_step == "voice" else None
                        ),
                    ),
                    patch.object(
                        bot.uptime_manager,
                        "save_state",
                        new=AsyncMock(
                            wraps=bot.uptime_manager.save_state,
                            side_effect=failure if failing_step == "uptime" else None,
                        ),
                    ) as save,
                    self.assertRaises(RuntimeError) as raised,
                ):
                    await bot.close()
                self.assertIs(raised.exception, failure)
                save.assert_awaited_once_with(final=True)
                self.assertTrue(bot.is_closed())
                with self.assertRaisesRegex(RuntimeError, "closing"):
                    await bot.volume_repository.get_volume(1)
                async with reader.transaction() as connection:
                    origin = await connection.scalar(
                        select(runtime_checkpoint.c.origin)
                    )
                self.assertEqual(
                    origin, "shutdown" if failing_step == "voice" else "startup"
                )

    async def test_failed_voice_startup_keeps_the_confirmed_uptime_baseline(
        self,
    ) -> None:
        path, reader = await temporary_database(self)
        bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))

        async def fail() -> None:
            raise RuntimeError("voice restore failed")

        with patch.object(bot.voice_analytics, "start", new=fail):
            with self.assertRaisesRegex(RuntimeError, "voice restore failed"):
                await bot.restore_state()
        self.assertEqual(bot.voice_analytics.status, "unavailable")
        self.assertTrue(bot.uptime_manager.restored)
        await bot.close()
        async with reader.transaction() as connection:
            origin = await connection.scalar(select(runtime_checkpoint.c.origin))
        self.assertEqual(origin, "shutdown")

    async def test_cancelled_voice_startup_keeps_the_confirmed_uptime_baseline(
        self,
    ) -> None:
        path, reader = await temporary_database(self)
        bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))
        entered = asyncio.Event()

        async def blocked() -> None:
            entered.set()
            await asyncio.Event().wait()

        with patch.object(bot.voice_analytics, "start", new=blocked):
            restoring = asyncio.create_task(bot.restore_state())
            await asyncio.wait_for(entered.wait(), 2)
            restoring.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await restoring
        self.assertTrue(bot.uptime_manager.restored)
        await bot.close()
        async with reader.transaction() as connection:
            origin = await connection.scalar(select(runtime_checkpoint.c.origin))
        self.assertEqual(origin, "shutdown")

    async def test_startup_failure_before_the_uptime_commit_skips_the_final_save(
        self,
    ) -> None:
        path, reader = await temporary_database(self)
        bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))

        async def fail() -> None:
            raise RuntimeError("birthday recovery failed")

        with patch.object(bot.birthday_repository, "recover_deliveries", new=fail):
            with self.assertRaisesRegex(RuntimeError, "birthday recovery failed"):
                await bot.restore_state()
        self.assertFalse(bot.uptime_manager.restored)
        save = AsyncMock()
        with patch.object(bot.uptime_manager, "save_state", new=save):
            await bot.close()
        save.assert_not_awaited()
        async with reader.transaction() as connection:
            self.assertIsNone(
                await connection.scalar(select(runtime_checkpoint.c.origin))
            )

    async def test_close_waits_for_admitted_operation_and_saves_final_checkpoint(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "app.sqlite"
            await run_in_thread(lambda: migrate(path))
            bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))
            await bot.restore_state()
            entered = asyncio.Event()
            release = asyncio.Event()
            final_started = asyncio.Event()
            save = bot.uptime_manager.save_state

            async def final_save(*, final: bool = False) -> float:
                self.assertTrue(final)
                final_started.set()
                return await save(final=final)

            async def hold() -> None:
                async with bot._database.transaction():
                    entered.set()
                    await release.wait()

            holder = asyncio.create_task(hold())
            await entered.wait()
            with patch.object(bot.uptime_manager, "save_state", side_effect=final_save):
                closing = asyncio.create_task(bot.close())
                await final_started.wait()
                self.assertFalse(closing.done())
                closing.cancel()
                release.set()
                await holder
                with self.assertRaises(asyncio.CancelledError):
                    await closing
            await bot.close()
            with self.assertRaisesRegex(RuntimeError, "closing"):
                await bot.volume_repository.get_volume(1)
            reader = Database(open_engine(path))
            try:
                async with reader.transaction() as connection:
                    origin = await connection.scalar(
                        select(runtime_checkpoint.c.origin)
                    )
                self.assertEqual(origin, "shutdown")
            finally:
                await reader.close()

    async def test_shutdown_drains_accepted_voice_facts_before_final_uptime(
        self,
    ) -> None:
        path, _ = await temporary_database(self)
        bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))
        await bot.restore_state()
        journal = bot.create_voice_journal()
        journal.start()
        facts = [
            record(0, VoiceSnapshot(())),
            record(1, VoiceLifecycle(stopped=True), guild=None),
        ]
        for fact in facts:
            journal.submit(fact)
        await bot.close()
        reader = Database(open_engine(path))
        try:
            history = await VoiceRepository(reader).history()
            self.assertEqual(raw_records(history), tuple(facts))
            async with reader.transaction() as connection:
                self.assertEqual(
                    await connection.scalar(select(runtime_checkpoint.c.origin)),
                    "shutdown",
                )
        finally:
            await reader.close()

    async def test_failed_presence_is_retried_before_deduplicating(self) -> None:
        path, _ = await temporary_database(self)
        bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))
        self.addAsyncCleanup(bot.close)
        await bot.restore_state()
        previous_activity = bot.uptime_manager.last_activity_str
        with (
            patch.object(
                bot.uptime_manager, "elapsed_microseconds", return_value=120_000_000
            ),
            patch.object(
                bot, "change_presence", side_effect=[OSError("Disconnected"), None]
            ) as presence,
        ):
            with self.assertRaises(OSError):
                await bot.update_activity_task.coro(bot)
            self.assertEqual(bot.uptime_manager.last_activity_str, previous_activity)
            await bot.update_activity_task.coro(bot)
            self.assertNotEqual(bot.uptime_manager.last_activity_str, previous_activity)
            await bot.update_activity_task.coro(bot)
            self.assertEqual(presence.await_count, 2)

    async def test_presence_uses_the_same_elapsed_duration_as_persistence(self) -> None:
        path, _ = await temporary_database(self)
        bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))
        self.addAsyncCleanup(bot.close)
        await bot.restore_state()
        with (
            patch.object(
                bot.uptime_manager, "elapsed_microseconds", return_value=120_000_000
            ) as elapsed,
            patch.object(bot, "change_presence", new_callable=AsyncMock) as presence,
        ):
            await bot.update_activity_task.coro(bot)
            self.assertEqual(await bot.save_state(), 120.0)
            self.assertEqual(elapsed.call_count, 2)
            presence.assert_awaited_once()
        async with bot._database.transaction() as connection:
            self.assertEqual(
                await connection.scalar(select(runtime_checkpoint.c.accumulated_us)),
                120_000_000,
            )
