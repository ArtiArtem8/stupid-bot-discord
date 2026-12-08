"""Bot-owned background work completes before Discord shutdown and final save."""

import asyncio
import unittest
from typing import override
from unittest.mock import AsyncMock, MagicMock, patch

from discord.ext import commands

from stupidbot.app.bot import StupidBot
from stupidbot.app.cog_loader import CogLoader
from tests.storage.fixtures import temporary_database


class TestBotShutdown(unittest.IsolatedAsyncioTestCase):
    @override
    async def asyncSetUp(self) -> None:
        self.database_path, _ = await temporary_database(self)

    async def test_successful_startup_still_starts_and_closes_background_loops(
        self,
    ) -> None:
        ready = asyncio.Event()
        loader = MagicMock(spec=CogLoader)
        bot = StupidBot(cog_loader=loader, database_path=self.database_path)
        with (
            patch.object(bot.tree, "sync", new=AsyncMock()) as sync,
            patch.object(
                bot, "wait_until_ready", new=AsyncMock(side_effect=ready.wait)
            ),
        ):
            try:
                await bot.restore_state()
                await bot.setup_hook()
                for loop in (
                    bot.autosave_task,
                    bot.update_activity_task,
                    bot.health_task,
                ):
                    self.assertIsNotNone(loop.get_task())
                    self.assertTrue(loop.is_running())
                loader.start_watcher.assert_called_once()
            finally:
                await bot.close()
        loader.load_cogs.assert_awaited_once()
        sync.assert_awaited_once()
        loader.close.assert_awaited_once()
        self.assertTrue(bot.is_closed())
        for loop in (bot.autosave_task, bot.update_activity_task, bot.health_task):
            task = loop.get_task()
            self.assertIsNotNone(task)
            if task is not None:
                self.assertTrue(task.done())

    async def test_close_before_startup_is_idempotent(self) -> None:
        bot = StupidBot(database_path=self.database_path)
        await bot.close()
        await bot.close()
        self.assertTrue(bot.is_closed())
        self.assertIsNone(bot.autosave_task.get_task())
        self.assertIsNone(bot.update_activity_task.get_task())
        self.assertIsNone(bot.health_task.get_task())

    async def test_partial_startup_failure_still_closes_loaded_resources(self) -> None:
        loader = MagicMock(spec=CogLoader)
        loader.load_cogs.side_effect = RuntimeError("partial load")
        bot = StupidBot(cog_loader=loader, database_path=self.database_path)
        with patch.object(commands.Bot, "close", new=AsyncMock()) as discord_close:
            with self.assertRaises(RuntimeError):
                await bot.restore_state()
                await bot.setup_hook()
            await bot.close()
        loader.close.assert_awaited_once()
        discord_close.assert_awaited_once()

    async def test_cancelled_and_concurrent_close_wait_for_inflight_autosave(
        self,
    ) -> None:
        started = asyncio.Event()
        cancelling = asyncio.Event()
        release = asyncio.Event()
        persisted = asyncio.Event()
        loader = MagicMock(spec=CogLoader)
        bot = StupidBot(cog_loader=loader, database_path=self.database_path)

        async def save() -> float:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelling.set()
                await release.wait()
                persisted.set()
            return 0.0

        async def library_close() -> None:
            self.assertTrue(persisted.is_set())
            activity = bot.update_activity_task.get_task()
            self.assertIsNotNone(activity)
            if activity is not None:
                self.assertTrue(activity.done())

        with (
            patch.object(bot, "wait_until_ready", new=AsyncMock()),
            patch.object(bot, "change_presence", new=AsyncMock()),
            patch.object(bot.uptime_manager, "elapsed_microseconds", return_value=0),
            patch.object(
                bot.uptime_manager, "save_state", new=AsyncMock(side_effect=save)
            ),
            patch.object(
                commands.Bot, "close", new=AsyncMock(side_effect=library_close)
            ) as discord_close,
        ):
            bot.update_activity_task.start()
            bot.autosave_task.start()
            await started.wait()
            first = asyncio.create_task(bot.close())
            await cancelling.wait()
            first.cancel()
            second = asyncio.create_task(bot.close())
            checkpoint = asyncio.Event()
            asyncio.get_running_loop().call_soon(checkpoint.set)
            await checkpoint.wait()
            first.cancel()
            self.assertFalse(first.done())
            self.assertFalse(second.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await first
            await second
            await bot.close()
        loader.close.assert_awaited_once()
        discord_close.assert_awaited_once()
        autosave = bot.autosave_task.get_task()
        self.assertIsNotNone(autosave)
        if autosave is not None:
            self.assertTrue(autosave.done())

    async def test_watcher_failure_does_not_skip_discord_shutdown(self) -> None:
        loader = MagicMock(spec=CogLoader)
        loader.close.side_effect = RuntimeError("watcher failed")
        bot = StupidBot(cog_loader=loader, database_path=self.database_path)
        with (
            patch.object(commands.Bot, "close", new=AsyncMock()) as discord_close,
            self.assertLogs("stupidbot.app.bot", level="ERROR"),
        ):
            await bot.close()
        discord_close.assert_awaited_once()
