"""Tests for music cog startup when Lavalink is unavailable."""

import asyncio
import time
import unittest
from collections.abc import Awaitable, Callable
from typing import cast, override
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands

from stupidbot.discord_ui.feedback import FeedbackType, FeedbackUI
from stupidbot.features.music.contracts import MusicSessionCounts
from stupidbot.features.music.discord import music_cog
from stupidbot.features.music.discord.music_cog import (
    MusicCog,
    _format_voice_result_message,
)
from stupidbot.features.music.playback.models import (
    PlaybackAttempt,
    QueueSnapshot,
    RepeatMode,
    TrackRequester,
)
from stupidbot.features.music.playback.player import MusicPlayer
from stupidbot.features.music.repository import VolumeStore
from stupidbot.features.music.results import (
    MUSIC_RECOVERING_MESSAGE,
    MUSIC_SERVICE_UNAVAILABLE_MESSAGE,
    MusicErrorCode,
    MusicResult,
    MusicResultReason,
    MusicResultStatus,
    VoiceCheckResult,
    VoiceJoinResult,
)
from stupidbot.features.music.runtime.session import MusicSession
from stupidbot.features.music.runtime.state import StateManager
from stupidbot.features.music.service import CoreMusicService
from stupidbot.i18n.policy import Language, PresentationContext
from tests.features.music.fixtures import make_entry, make_track


class TestMusicCogAvailability(unittest.IsolatedAsyncioTestCase):
    async def test_failure_reason_controls_feedback_independently_of_text(self) -> None:
        cases = (
            (
                MusicResultReason.RECOVERING,
                "Reconnecting; try again shortly.",
                FeedbackType.INFO,
                "Восстанавливаю соединение. Попробуйте ещё раз после завершения.",
            ),
            (
                MusicErrorCode.MUSIC_NODE_UNAVAILABLE,
                "Music is temporarily unavailable.",
                FeedbackType.WARNING,
                MUSIC_SERVICE_UNAVAILABLE_MESSAGE,
            ),
            (
                MusicResultReason.NO_PLAYER,
                MUSIC_RECOVERING_MESSAGE,
                FeedbackType.WARNING,
                "Нет проигрывателя",
            ),
        )
        for reason, message, feedback_type, description in cases:
            with self.subTest(reason=reason):
                interaction = MagicMock(guild=MagicMock(id=123))
                result = MusicResult[None](
                    MusicResultStatus.FAILURE, message, reason=reason
                )
                with patch.object(FeedbackUI, "send", new=AsyncMock()) as feedback:
                    await self.cog._send_no_player_or_unavailable(interaction, result)
                feedback.assert_awaited_once()
                self.assertEqual(
                    feedback.call_args.kwargs["feedback_type"], feedback_type
                )
                self.assertEqual(feedback.call_args.kwargs["description"], description)
                self.assertTrue(feedback.call_args.kwargs["ephemeral"])

    async def test_recovery_result_uses_private_info_feedback(self) -> None:
        interaction = MagicMock(guild=MagicMock(id=123))
        result = MusicResult[None](
            MusicResultStatus.FAILURE,
            MUSIC_RECOVERING_MESSAGE,
            reason=MusicResultReason.RECOVERING,
        )
        with patch.object(FeedbackUI, "send", new_callable=AsyncMock) as feedback:
            await self.cog._send_no_player_or_unavailable(interaction, result)
        self.assertEqual(
            feedback.call_args.kwargs["description"],
            "Восстанавливаю соединение. Попробуйте ещё раз после завершения.",
        )
        self.assertEqual(feedback.call_args.kwargs["feedback_type"], FeedbackType.INFO)
        self.assertTrue(feedback.call_args.kwargs["ephemeral"])

    @override
    def setUp(self) -> None:
        self.bot_mock = MagicMock(spec=commands.Bot)
        self.service_initialize = AsyncMock(return_value=None)
        self.service_mock = MagicMock(spec=CoreMusicService)
        self.service_mock.initialize = self.service_initialize
        with patch.object(
            music_cog,
            "create_music_components",
            return_value=MagicMock(service=self.service_mock),
        ):
            self.cog = MusicCog(self.bot_mock, MagicMock(spec=VolumeStore))
        self.auto_leave_start = MagicMock()
        self.auto_leave_is_running = MagicMock(return_value=False)
        auto_leave_monitor_mock = MagicMock()
        auto_leave_monitor_mock.start = self.auto_leave_start
        auto_leave_monitor_mock.is_running = self.auto_leave_is_running
        auto_leave_monitor_mock.get_task.return_value = None
        self.cog.auto_leave_monitor = auto_leave_monitor_mock

    async def test_on_ready_does_not_raise_when_service_init_is_soft(self) -> None:
        await self.cog.on_ready()

        self.service_initialize.assert_awaited_once()

    async def test_cog_load_does_not_raise_when_service_init_is_soft(self) -> None:
        self.bot_mock.is_ready.return_value = True

        await self.cog.cog_load()

        self.service_initialize.assert_awaited_once()
        self.auto_leave_start.assert_called_once()

    async def test_repeated_cog_load_does_not_start_second_monitor(self) -> None:
        self.bot_mock.is_ready.return_value = False
        self.auto_leave_is_running.side_effect = (False, True)

        await self.cog.cog_load()
        await self.cog.cog_load()

        self.auto_leave_start.assert_called_once()

    async def test_cog_unload_awaits_controller_cleanup(self) -> None:
        components = MagicMock()
        components.controllers.cleanup = AsyncMock()
        self.cog.components = components

        with patch.object(self.cog.service, "cleanup", new=AsyncMock()) as cleanup:
            await self.cog.cog_unload()

        cleanup.assert_awaited_once_with()
        components.controllers.cleanup.assert_awaited_once_with()

    async def test_cog_unload_drains_monitor_before_disposing_service(self) -> None:
        entered = asyncio.Event()
        cancelling = asyncio.Event()
        release = asyncio.Event()

        async def monitor() -> None:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelling.set()
                await release.wait()

        monitor_task = asyncio.create_task(monitor())
        await entered.wait()
        loop = MagicMock()
        loop.get_task.return_value = monitor_task
        loop.cancel.side_effect = monitor_task.cancel
        self.cog.auto_leave_monitor = loop
        components = MagicMock()
        components.controllers.cleanup = AsyncMock()
        self.cog.components = components
        with patch.object(self.cog.service, "cleanup", new=AsyncMock()) as cleanup:
            unload = asyncio.create_task(self.cog.cog_unload())
            await cancelling.wait()
            cleanup.assert_not_awaited()
            release.set()
            await unload
        self.assertTrue(monitor_task.cancelled())
        cleanup.assert_awaited_once()

    async def test_cog_unload_cleans_controller_tasks_when_service_cleanup_fails(
        self,
    ) -> None:
        components = MagicMock()
        components.controllers.cleanup = AsyncMock()
        self.cog.components = components

        with (
            patch.object(
                self.cog.service,
                "cleanup",
                new=AsyncMock(side_effect=RuntimeError("bug")),
            ),
            self.assertRaises(RuntimeError),
        ):
            await self.cog.cog_unload()

        components.controllers.cleanup.assert_awaited_once_with()

    def test_unavailable_voice_message_has_no_raw_backend_details(self) -> None:
        message = _format_voice_result_message(
            VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE,
            None,
            None,
        )

        self.assertEqual(message, MUSIC_SERVICE_UNAVAILABLE_MESSAGE)
        self.assertNotIn("ClientConnectorError", message)
        self.assertNotIn("localhost", message)
        self.assertNotIn("traceback", message.lower())

    async def test_leave_success_sends_disconnected_message(self) -> None:
        guild = MagicMock()
        interaction = MagicMock(guild=guild)
        interaction.command = self.cog.leave
        interaction.user = MagicMock(
            spec=discord.Member,
            guild_permissions=discord.Permissions(manage_guild=True),
        )
        service_leave = AsyncMock(
            return_value=MusicResult(
                MusicResultStatus.SUCCESS,
                "Disconnected",
                reason=MusicResultReason.DISCONNECTED,
            )
        )

        with (
            patch.object(self.cog.service, "leave", service_leave),
            patch(
                "stupidbot.features.music.discord.music_cog.send_info",
                new_callable=AsyncMock,
            ) as send_info,
            patch.object(
                self.cog,
                "_send_no_player_or_unavailable",
                new_callable=AsyncMock,
            ) as send_no_player,
            patch(
                "stupidbot.features.music.discord.music_cog.send_error",
                new_callable=AsyncMock,
            ) as send_error,
        ):
            await self.cog.leave._do_call(interaction, {})

        send_info.assert_awaited_once_with(
            interaction,
            "Отключился",
            title="До свидания ❤️",
            ephemeral=True,
        )
        send_no_player.assert_not_awaited()
        send_error.assert_not_awaited()

    async def test_leave_not_connected_uses_no_player_warning(self) -> None:
        guild = MagicMock()
        interaction = MagicMock(guild=guild)
        interaction.command = self.cog.leave
        interaction.user = MagicMock(
            spec=discord.Member,
            guild_permissions=discord.Permissions(manage_guild=True),
        )
        result: MusicResult[None] = MusicResult(
            MusicResultStatus.FAILURE,
            "Not connected",
            reason=MusicResultReason.NOT_CONNECTED,
        )

        with (
            patch.object(
                self.cog.service,
                "leave",
                AsyncMock(return_value=result),
            ),
            patch.object(FeedbackUI, "send", new=AsyncMock()) as send_feedback,
            patch(
                "stupidbot.features.music.discord.music_cog.send_error",
                new_callable=AsyncMock,
            ) as send_error,
        ):
            await self.cog.leave._do_call(interaction, {})

        send_feedback.assert_awaited_once_with(
            interaction,
            feedback_type=FeedbackType.WARNING,
            description="Нет проигрывателя",
            ephemeral=True,
            title=None,
            delete_after=None,
        )
        send_error.assert_not_awaited()

    async def test_leave_disconnect_error_uses_send_error(self) -> None:
        guild = MagicMock()
        interaction = MagicMock(guild=guild)
        interaction.command = self.cog.leave
        interaction.user = MagicMock(
            spec=discord.Member,
            guild_permissions=discord.Permissions(manage_guild=True),
        )
        message = "Не удалось отключиться от голосового канала."
        result: MusicResult[None] = MusicResult(
            MusicResultStatus.ERROR, message, reason=MusicResultReason.DISCONNECT_FAILED
        )

        with (
            patch.object(
                self.cog.service,
                "leave",
                AsyncMock(return_value=result),
            ),
            patch.object(
                self.cog,
                "_send_no_player_or_unavailable",
                new_callable=AsyncMock,
            ) as send_no_player,
            patch(
                "stupidbot.features.music.discord.music_cog.send_error",
                new_callable=AsyncMock,
            ) as send_error,
        ):
            await self.cog.leave._do_call(interaction, {})

        send_error.assert_awaited_once_with(
            interaction,
            message,
            ephemeral=True,
        )
        send_no_player.assert_not_awaited()


class TestMusicCogJoinVisibility(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self) -> None:
        with patch.object(music_cog, "create_music_components"):
            self.cog = MusicCog(
                MagicMock(spec=commands.Bot), MagicMock(spec=VolumeStore)
            )

    async def test_join_passes_channel_to_service_and_reports_result(self) -> None:
        channel = MagicMock(spec=discord.VoiceChannel)
        guild = MagicMock(spec=discord.Guild)
        guild.voice_client = None
        interaction = MagicMock(guild=guild)
        interaction.command = self.cog.join
        interaction.user = MagicMock(
            spec=discord.Member, voice=MagicMock(channel=channel)
        )
        join = AsyncMock(return_value=(VoiceCheckResult.SUCCESS, None))

        with (
            patch.object(self.cog.service, "join", join),
            patch.object(
                self.cog, "_get_voice_channel_for_play", AsyncMock(return_value=channel)
            ),
            patch.object(self.cog, "_send_join_feedback", new=AsyncMock()) as feedback,
        ):
            await self.cog.join._do_call(interaction, {})

        join.assert_awaited_once_with(guild, channel)
        feedback.assert_awaited_once_with(
            interaction,
            result=VoiceCheckResult.SUCCESS,
            channel=channel,
            from_channel=None,
            delete_after=60,
            warn_on_failure=True,
            ephemeral=True,
        )

    async def test_join_success_feedback_is_private(self) -> None:
        interaction = MagicMock()
        channel = MagicMock()

        with patch(
            "stupidbot.features.music.discord.music_cog.send_info",
            new=AsyncMock(),
        ) as send_info:
            await self.cog._send_join_feedback(
                interaction,
                VoiceCheckResult.SUCCESS,
                channel,
                None,
                ephemeral=True,
            )

        send_info.assert_awaited_once_with(
            interaction,
            _format_voice_result_message(
                VoiceCheckResult.SUCCESS,
                channel,
                None,
            ),
            delete_after=None,
            ephemeral=True,
        )

    async def test_join_failure_feedback_is_private(self) -> None:
        interaction = MagicMock()
        channel = MagicMock()

        with patch(
            "stupidbot.features.music.discord.music_cog.send_warning",
            new=AsyncMock(),
        ) as send_warning:
            await self.cog._send_join_feedback(
                interaction,
                VoiceCheckResult.USER_NOT_IN_VOICE,
                channel,
                None,
                warn_on_failure=True,
                ephemeral=True,
            )

        send_warning.assert_awaited_once_with(
            interaction,
            _format_voice_result_message(
                VoiceCheckResult.USER_NOT_IN_VOICE,
                channel,
                None,
            ),
            ephemeral=True,
            delete_after=None,
        )

    async def test_join_error_feedback_is_private(self) -> None:
        interaction = MagicMock()
        channel = MagicMock()

        with patch(
            "stupidbot.features.music.discord.music_cog.send_error",
            new=AsyncMock(),
        ) as send_error:
            await self.cog._send_join_feedback(
                interaction,
                VoiceCheckResult.CONNECTION_FAILED,
                channel,
                None,
                ephemeral=True,
            )

        send_error.assert_awaited_once_with(
            interaction,
            _format_voice_result_message(
                VoiceCheckResult.CONNECTION_FAILED,
                channel,
                None,
            ),
            ephemeral=True,
        )

    async def test_play_join_failure_feedback_remains_public(self) -> None:
        interaction = MagicMock()
        channel = MagicMock()
        result = MusicResult[VoiceJoinResult](
            VoiceCheckResult.CONNECTION_FAILED.status,
            "Connection failed",
            data=(VoiceCheckResult.CONNECTION_FAILED, None),
            reason=MusicResultReason.CONNECTION_FAILED,
        )

        with patch.object(
            self.cog,
            "_send_join_feedback",
            new=AsyncMock(),
        ) as send_feedback:
            data = await self.cog._resolve_play_response_data(
                interaction, result, channel
            )

        self.assertIsNone(data)
        send_feedback.assert_awaited_once_with(
            interaction,
            result=VoiceCheckResult.CONNECTION_FAILED,
            channel=channel,
            from_channel=None,
            delete_after=60,
            ephemeral=False,
        )


class TestMusicQueueVisibility(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self) -> None:
        with patch.object(music_cog, "create_music_components"):
            self.cog = MusicCog(
                MagicMock(spec=commands.Bot), MagicMock(spec=VolumeStore)
            )

    async def test_public_queue_panel_is_silent(self) -> None:
        interaction = MagicMock(
            guild_id=1,
            guild=MagicMock(id=1),
            locale=discord.Locale.american_english,
            guild_locale=discord.Locale.russian,
        )
        interaction.extras = {}
        interaction.user = MagicMock(spec=discord.Member, id=42)
        interaction.response = MagicMock(spec=discord.InteractionResponse)
        interaction.response.send_message = AsyncMock()
        snapshot = QueueSnapshot(None, (make_entry("track"),), RepeatMode.OFF)

        with (
            patch.object(
                self.cog.service,
                "get_queue",
                AsyncMock(
                    return_value=MusicResult[QueueSnapshot](
                        MusicResultStatus.SUCCESS,
                        "",
                        data=snapshot,
                        reason=MusicResultReason.QUEUE_RETRIEVED,
                    )
                ),
            ),
            patch(
                "stupidbot.features.music.discord.music_cog.interaction_context",
                new=AsyncMock(
                    return_value=PresentationContext(Language.RU, ZoneInfo("UTC"))
                ),
            ),
        ):
            # discord.py types Command.callback as a bound-or-unbound union.
            callback = cast(Callable[..., Awaitable[None]], MusicCog.queue.callback)
            await callback(self.cog, interaction, ephemeral=False)

        interaction.response.send_message.assert_awaited_once()
        sent = interaction.response.send_message.await_args
        if sent is None:
            self.fail("Expected the queue panel")
        self.assertFalse(sent.kwargs["ephemeral"])
        self.assertTrue(sent.kwargs["silent"])

    async def test_public_queue_after_command_check_is_silent(self) -> None:
        interaction = MagicMock(
            guild_id=1,
            guild=MagicMock(id=1),
            locale=discord.Locale.american_english,
            guild_locale=discord.Locale.russian,
        )
        interaction.extras = {}
        interaction.command = MusicCog.queue
        interaction.namespace = [("ephemeral", False)]
        interaction.user = MagicMock(spec=discord.Member, id=42)
        interaction.client = MagicMock()
        interaction.client.block_manager = MagicMock()
        interaction.client.block_manager.is_user_blocked = AsyncMock(return_value=False)
        interaction.response = MagicMock(spec=discord.InteractionResponse)
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        interaction.delete_original_response = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock(
            return_value=MagicMock(spec=discord.WebhookMessage)
        )

        async def defer(*, thinking: bool, ephemeral: bool) -> None:
            self.assertTrue(thinking)
            self.assertFalse(ephemeral)
            interaction.response.is_done.return_value = True
            interaction.response.type = (
                discord.InteractionResponseType.deferred_channel_message
            )

        interaction.response.defer = AsyncMock(side_effect=defer)
        snapshot = QueueSnapshot(None, (make_entry("track"),), RepeatMode.OFF)

        with (
            patch.object(
                self.cog.service,
                "get_queue",
                AsyncMock(
                    return_value=MusicResult[QueueSnapshot](
                        MusicResultStatus.SUCCESS,
                        "",
                        data=snapshot,
                        reason=MusicResultReason.QUEUE_RETRIEVED,
                    )
                ),
            ),
            patch(
                "stupidbot.features.music.discord.music_cog.interaction_context",
                new=AsyncMock(
                    return_value=PresentationContext(Language.RU, ZoneInfo("UTC"))
                ),
            ),
        ):
            self.assertTrue(await self.cog.interaction_check(interaction))
            callback = cast(Callable[..., Awaitable[None]], MusicCog.queue.callback)
            await callback(self.cog, interaction, ephemeral=False)

        interaction.response.defer.assert_awaited_once_with(
            thinking=True, ephemeral=False
        )
        interaction.edit_original_response.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        sent = interaction.followup.send.await_args
        if sent is None:
            self.fail("Expected the queue panel")
        self.assertTrue(sent.kwargs["silent"])
        self.assertFalse(sent.kwargs.get("ephemeral", False))
        interaction.delete_original_response.assert_awaited_once()


class TestMusicSessionCounts(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.state = StateManager()
        components = MagicMock(state=self.state)
        with patch.object(
            music_cog, "create_music_components", return_value=components
        ):
            self.cog = MusicCog(
                MagicMock(spec=commands.Bot), MagicMock(spec=VolumeStore)
            )

    def add_session(self, guild_id: int = 1) -> tuple[MusicSession, MagicMock]:
        player = MagicMock(spec=MusicPlayer)
        player.current_attempt = None
        player.connected = True
        player.paused = False
        player.stuck_attempt = None
        session = MusicSession(guild_id)
        session.player = player
        self.state.sessions[guild_id] = session
        return session, player

    def prepare_launch(
        self, session: MusicSession, player: MagicMock, *, start: bool = False
    ) -> PlaybackAttempt:
        admitted = session.admit(
            player,
            [make_track("track")],
            TrackRequester(5, 6),
            "end",
            permitted=True,
        )
        self.assertTrue(admitted)
        attempt = session.prepare_launch(player)
        if attempt is None:
            self.fail("Expected a launch attempt")
        if start:
            session.started(attempt)
        return attempt

    def assert_counts(self, *, sessions: int, playing: int) -> None:
        self.assertEqual(
            self.cog.session_counts(),
            MusicSessionCounts(sessions=sessions, playing=playing),
        )

    def test_empty_registered_session_counts_without_playing(self) -> None:
        self.state.sessions[1] = MusicSession(1)
        self.assert_counts(sessions=1, playing=0)

    def test_prepared_run_is_not_playing_until_started(self) -> None:
        session, player = self.add_session()
        attempt = self.prepare_launch(session, player)
        self.assert_counts(sessions=1, playing=0)
        session.started(attempt)
        self.assert_counts(sessions=1, playing=1)

    def test_refused_launch_keeps_session_without_counting_playing(self) -> None:
        session, player = self.add_session()
        attempt = self.prepare_launch(session, player)
        session.discard_unlaunched(player, attempt, track_refused=True)
        self.assertIsNotNone(session.current)
        self.assert_counts(sessions=1, playing=0)

    def test_paused_run_is_not_playing(self) -> None:
        session, player = self.add_session()
        self.prepare_launch(session, player, start=True)
        player.paused = True
        self.assert_counts(sessions=1, playing=0)
        player.paused = False
        self.assert_counts(sessions=1, playing=1)

    def test_started_run_without_live_attempt_is_not_playing(self) -> None:
        session, player = self.add_session()
        attempt = self.prepare_launch(session, player, start=True)
        player.current_attempt = None
        self.assert_counts(sessions=1, playing=0)
        player.current_attempt = attempt
        self.assert_counts(sessions=1, playing=1)

    def test_disconnected_or_stuck_run_is_not_playing(self) -> None:
        session, player = self.add_session()
        self.prepare_launch(session, player, start=True)
        player.connected = False
        self.assert_counts(sessions=1, playing=0)
        player.connected = True
        player.stuck_attempt = MagicMock()
        self.assert_counts(sessions=1, playing=0)
        player.stuck_attempt = None
        self.assert_counts(sessions=1, playing=1)
        session.detach()
        self.assert_counts(sessions=1, playing=0)

    def test_recovery_session_stays_counted_until_registry_removes_it(self) -> None:
        session, player = self.add_session()
        self.prepare_launch(session, player, start=True)
        session.recovery_deadline = time.monotonic() + 60
        self.assert_counts(sessions=1, playing=0)
        session.recovery_deadline = time.monotonic() - 1
        self.assertTrue(session.recovery_expired)
        self.assert_counts(sessions=1, playing=0)
        self.state.end_session(1)
        self.assert_counts(sessions=0, playing=0)
