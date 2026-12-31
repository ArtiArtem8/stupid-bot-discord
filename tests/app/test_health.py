"""Diagnostics remain available when storage or optional services are unavailable."""

import asyncio
import logging
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord

from stupidbot import settings as config
from stupidbot.app.bot import StupidBot
from stupidbot.app.cog_loader import CogLoader
from stupidbot.app.health import HealthSnapshot
from stupidbot.app.owner_cog import OwnerCog
from stupidbot.common.health import TaskHealth
from stupidbot.features.music.contracts import MusicSessionCounts
from stupidbot.features.music.discord.music_cog import MusicCog
from stupidbot.features.music.playback.player import MusicPlayer
from stupidbot.features.preferences.models import Preferences, PreferenceScope
from stupidbot.features.preferences.repository import PreferencesRepository
from stupidbot.features.voice.journal import JournalCounts
from stupidbot.storage.database import DatabaseHealth
from tests.async_clock import simulated_time
from tests.storage.fixtures import temporary_database


def healthy_snapshot() -> HealthSnapshot:
    return HealthSnapshot(
        ready=True,
        latency_ms=12,
        uptime_seconds=60,
        checkpoint_us=1_761_000_000_000_000,
        database=DatabaseHealth(0, False, 0, 0),
        tasks=(TaskHealth("autosave_task", True),),
        voice_enabled=True,
        voice_writer=True,
        voice_pending=0,
        voice_counts=JournalCounts(2, 2, 2, 0, 0),
        voice_last_commit_at=None,
        analytics="ready",
        music_ready=True,
        renderer_ready=True,
        voice_connected=0,
        music_sessions=0,
        music_playing=0,
    )


class TestHealthCommand(unittest.IsolatedAsyncioTestCase):
    def make_context(self) -> tuple[OwnerCog, MagicMock, MagicMock]:
        bot = MagicMock(spec=StupidBot)
        bot.health_snapshot.return_value = healthy_snapshot()
        bot.preferences_repository = MagicMock(spec=PreferencesRepository)
        bot.preferences_repository.get.return_value = Preferences()
        interaction = MagicMock(spec=discord.Interaction)
        interaction.response = MagicMock(spec=discord.InteractionResponse)
        interaction.response.is_done.return_value = False
        interaction.extras = {}
        interaction.locale = discord.Locale.american_english
        interaction.client = bot
        interaction.followup.send = AsyncMock()
        interaction.guild = None
        interaction.user.id = 42
        return OwnerCog(bot), interaction, bot

    async def test_non_owner_cannot_run_health(self) -> None:
        cog, interaction, bot = self.make_context()
        bot.is_owner.return_value = False
        self.assertFalse(await cog.health._check_can_run(interaction))
        bot.health_snapshot.assert_not_called()
        interaction.followup.send.assert_not_awaited()

    async def test_health_acknowledges_before_preferences_and_survives_failure(
        self,
    ) -> None:
        cog, interaction, bot = self.make_context()

        async def fail_preferences(
            scope: PreferenceScope, subject_id: int
        ) -> Preferences:
            self.assertEqual(scope, PreferenceScope.USER)
            self.assertEqual(subject_id, 42)
            interaction.response.defer.assert_awaited_once_with(
                ephemeral=True, thinking=True
            )
            raise RuntimeError("Database is closing")

        bot.preferences_repository.get.side_effect = fail_preferences
        await cog.health._do_call(interaction, {})
        bot.preferences_repository.get.assert_awaited_once()
        bot.health_snapshot.assert_called_once()
        call = interaction.followup.send.await_args
        if call is None:
            self.fail("Missing health response")
        self.assertTrue(call.kwargs["ephemeral"])
        embed = call.kwargs["embed"]
        self.assertIn("busy_total=0", embed.fields[0].value)
        self.assertIn(
            "voice_connected=0 music_sessions=0 music_playing=0",
            embed.fields[0].value,
        )
        self.assertLessEqual(len(embed.fields[0].value), 1024)

    async def test_slow_preferences_do_not_block_diagnostics(self) -> None:
        cog, interaction, bot = self.make_context()
        cancelled = asyncio.Event()

        async def wait_preferences(
            _scope: PreferenceScope, _subject_id: int
        ) -> Preferences:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

            return Preferences()

        bot.preferences_repository.get.side_effect = wait_preferences
        await asyncio.wait_for(cog.health._do_call(interaction, {}), timeout=2)
        self.assertTrue(cancelled.is_set())
        bot.preferences_repository.get.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()


class TestHealthSnapshot(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_requires_no_database_admission(self) -> None:
        path, _ = await temporary_database(self)
        bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))
        self.addAsyncCleanup(bot.close)
        await bot.restore_state()
        with patch.object(
            bot._database, "transaction", side_effect=AssertionError("Unexpected SQL")
        ):
            snapshot = bot.health_snapshot()
        self.assertEqual(snapshot.analytics, "ready")
        self.assertFalse(snapshot.music_ready)
        self.assertFalse(snapshot.renderer_ready)
        self.assertEqual(snapshot.database.admitted, 0)
        self.assertIsNotNone(snapshot.uptime_seconds)

    def test_disabled_voice_is_distinct_from_failed_writer(self) -> None:
        snapshot = replace(healthy_snapshot(), voice_enabled=False, voice_writer=False)
        self.assertFalse(snapshot.degraded)
        self.assertIn("voice_collection=disabled", snapshot.lines())
        enabled = replace(snapshot, voice_enabled=True)
        self.assertTrue(enabled.degraded)
        failed_task = replace(
            snapshot, tasks=(TaskHealth("autosave_task", False, failed=True),)
        )
        self.assertTrue(failed_task.degraded)
        self.assertIn("tasks=autosave_task:failed", failed_task.lines())

    def test_optional_service_unavailability_does_not_mark_core_failure(
        self,
    ) -> None:
        snapshot = replace(healthy_snapshot(), music_ready=False, renderer_ready=False)
        self.assertFalse(snapshot.degraded)
        self.assertIn(
            "analytics=ready lavalink_ready=False renderer_ready=False",
            snapshot.lines(),
        )

    def test_normal_analytics_update_is_not_degraded(self) -> None:
        snapshot = replace(healthy_snapshot(), analytics="updating")
        self.assertFalse(snapshot.degraded)
        self.assertIn(
            "analytics=updating lavalink_ready=True renderer_ready=True",
            snapshot.lines(),
        )
        for status in ("recovering", "unavailable", "closed"):
            with self.subTest(status=status):
                self.assertTrue(replace(snapshot, analytics=status).degraded)

    async def test_periodic_log_skips_missed_checks_after_suspend(self) -> None:
        path, _ = await temporary_database(self)
        bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))
        self.addAsyncCleanup(bot.close)
        snapshot = healthy_snapshot()

        with (
            simulated_time() as clock,
            patch.object(bot, "wait_until_ready", new=AsyncMock()),
            patch.object(bot, "health_snapshot", return_value=snapshot),
            self.assertLogs("stupidbot.app.bot", level="INFO") as captured,
        ):
            bot.health_task.start()
            try:
                await clock.advance(0)
                self.assertEqual(len(captured.records), 1)

                await clock.advance(12 * 60 * 60 + 1)
                await clock.advance(295)
                self.assertEqual(len(captured.records), 2)

                await clock.advance(10)
                self.assertEqual(len(captured.records), 3)
            finally:
                await bot.close()

    async def test_periodic_log_reports_new_failures_without_latching_warning(
        self,
    ) -> None:
        path, _ = await temporary_database(self)
        bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))
        self.addAsyncCleanup(bot.close)
        first = healthy_snapshot()
        busy = replace(first, database=DatabaseHealth(0, False, 1, 0))
        with (
            patch.object(bot, "health_snapshot", side_effect=(first, busy, busy)),
            self.assertLogs("stupidbot.app.bot", level="INFO") as captured,
        ):
            for _ in range(3):
                bot._log_health()
        self.assertEqual(
            [record.levelno for record in captured.records],
            [logging.INFO, logging.WARNING, logging.INFO],
        )
        self.assertTrue(
            all("\n" not in record.getMessage() for record in captured.records)
        )

    async def test_collection_setting_is_reflected_without_starting_a_writer(
        self,
    ) -> None:
        path, _ = await temporary_database(self)
        bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))
        self.addAsyncCleanup(bot.close)
        with patch.object(config, "VOICE_PROBE_ENABLED", False):
            snapshot = bot.health_snapshot()
        self.assertFalse(snapshot.voice_enabled)
        self.assertIsNone(snapshot.voice_counts)

    async def test_snapshot_reports_voice_and_music_activity(self) -> None:
        path, _ = await temporary_database(self)
        bot = StupidBot(database_path=path, cog_loader=MagicMock(spec=CogLoader))
        self.addAsyncCleanup(bot.close)

        music_cog = MagicMock(spec=MusicCog)
        music_cog.session_counts.return_value = MusicSessionCounts(
            sessions=2, playing=1
        )
        connected_player = MagicMock(spec=MusicPlayer)
        connected_player.is_connected.return_value = True
        connecting_client = MagicMock(spec=discord.VoiceClient)
        connecting_client.is_connected.return_value = False

        with (
            patch.object(bot, "get_cog", return_value=music_cog),
            patch.object(
                StupidBot,
                "voice_clients",
                new_callable=PropertyMock,
                return_value=[connected_player, connecting_client],
            ),
        ):
            snapshot = bot.health_snapshot()
        self.assertEqual(
            (
                snapshot.voice_connected,
                snapshot.music_sessions,
                snapshot.music_playing,
            ),
            (1, 2, 1),
        )
        self.assertIn(
            "voice_connected=1 music_sessions=2 music_playing=1",
            snapshot.lines(),
        )

    def test_active_idle_music_session_is_not_degraded(self) -> None:
        idle = replace(
            healthy_snapshot(),
            voice_connected=1,
            music_sessions=1,
            music_playing=0,
        )
        self.assertFalse(idle.degraded)
        self.assertIn(
            "voice_connected=1 music_sessions=1 music_playing=0",
            idle.lines(),
        )
        playing = replace(idle, music_playing=1)
        self.assertFalse(playing.degraded)

    async def test_journal_replacement_resets_only_voice_failure_baselines(
        self,
    ) -> None:
        for failed, rejected in ((1, 0), (5, 0), (0, 1), (0, 5), (0, 0)):
            with self.subTest(failed=failed, rejected=rejected):
                path, _ = await temporary_database(self)
                bot = StupidBot(
                    database_path=path, cog_loader=MagicMock(spec=CogLoader)
                )
                self.addAsyncCleanup(bot.close)
                journal = bot.create_voice_journal()
                before = replace(
                    healthy_snapshot(),
                    database=DatabaseHealth(0, False, 3, 4),
                    voice_counts=JournalCounts(12, 7, 2, 5, 5),
                )
                after = replace(
                    before,
                    voice_counts=JournalCounts(
                        2 + failed + rejected, 2 + failed, 2, failed, rejected
                    ),
                )
                with (
                    patch.object(
                        bot, "health_snapshot", side_effect=(before, after, after)
                    ),
                    self.assertLogs("stupidbot.app.bot", level="INFO") as captured,
                ):
                    bot._log_health()
                    await journal.close()
                    self.assertIsNot(bot.create_voice_journal(), journal)
                    bot._log_health()
                    bot._log_health()

                expected = logging.WARNING if failed or rejected else logging.INFO
                self.assertEqual(
                    [record.levelno for record in captured.records],
                    [logging.WARNING, expected, logging.INFO],
                )
