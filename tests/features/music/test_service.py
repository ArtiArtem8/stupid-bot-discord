"""Music command results, shutdown, and recovery."""

import asyncio
import unittest
from typing import override
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from stupidbot.features.music.contracts import ControllerDestroyReason
from stupidbot.features.music.playback.player import MusicPlayer
from stupidbot.features.music.results import (
    MUSIC_SERVICE_UNAVAILABLE_MESSAGE,
    MusicResultStatus,
    VoiceCheckResult,
)
from stupidbot.features.music.runtime.session import MusicSession
from stupidbot.features.music.service import CoreMusicService
from stupidbot.features.music.volume import VolumeSettings
from tests.features.music.fixtures import make_playlist


class TestCoreMusicServiceAvailability(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_drains_recovery_before_disconnecting(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def drain() -> None:
            entered.set()
            await release.wait()

        self.voice_lifecycle.cleanup = AsyncMock(side_effect=drain)
        self.bot.guilds = [MagicMock(id=123)]
        self.connection.disconnect = AsyncMock()
        cleanup = asyncio.create_task(self.service.cleanup())
        await entered.wait()
        self.connection.disconnect.assert_not_awaited()
        self.connection.cleanup.assert_not_awaited()
        release.set()
        await cleanup
        self.connection.disconnect.assert_awaited_once()
        self.connection.cleanup.assert_awaited_once()
        self.state.end_session.assert_called_once_with(123)
        self.state.cancel_timer.assert_called_once_with(123)
        self.ui.controller.destroy_for_guild.assert_awaited_once_with(
            123, ControllerDestroyReason.VOICE_DISCONNECT
        )

    async def test_cleanup_disposes_connection_when_disconnect_fails(self) -> None:
        self.voice_lifecycle.cleanup = AsyncMock()
        self.bot.guilds = [MagicMock()]
        self.connection.disconnect = AsyncMock(side_effect=RuntimeError("disconnect"))
        with self.assertRaisesRegex(RuntimeError, "disconnect"):
            await self.service.cleanup()
        self.connection.cleanup.assert_awaited_once()

    @override
    def setUp(self) -> None:
        self.bot = MagicMock()
        self.connection = MagicMock()
        self.connection.drain_join = AsyncMock()
        self.connection.stop_connecting = AsyncMock()
        self.connection.ensure_available = AsyncMock(return_value=False)
        self.connection.start_lazy_connect = MagicMock()
        self.connection.cleanup = AsyncMock()
        self.connection.stop_connecting = AsyncMock()
        self.connection.get_player = MagicMock(return_value=None)
        self.connection.is_known_unavailable = MagicMock(return_value=True)
        self.connection.is_player_usable = MagicMock(return_value=True)
        self.connection.get_player_node = MagicMock(return_value=None)
        self.connection.detach_stale_voice_client = AsyncMock()
        self.connection.invalidate_player = AsyncMock()
        self.state = MagicMock()
        session = MusicSession(123)
        self.state.get_session.return_value = session
        self.state.get_or_create_session.return_value = session
        self.volume_repo = MagicMock()
        self.volume_repo.get_volume = AsyncMock(return_value=80)
        self.volume_repo.save = AsyncMock()
        self.playback_events = MagicMock()
        self.playback_events.cleanup = AsyncMock()
        self.voice_lifecycle = MagicMock()
        self.voice_lifecycle.is_healing.return_value = False
        self.voice_lifecycle.is_leaving.return_value = False
        self.voice_lifecycle.cleanup = AsyncMock()
        self.voice_lifecycle.cancel_heal = AsyncMock()
        self.ui = MagicMock()
        self.ui.controller.destroy_for_guild = AsyncMock()
        self.state.end_session.return_value = None
        self.service = CoreMusicService(
            self.bot,
            self.connection,
            self.state,
            VolumeSettings(self.volume_repo),
            self.playback_events,
            MagicMock(),
            self.voice_lifecycle,
            self.ui,
        )

    async def test_initialize_does_not_raise_when_connection_unavailable(self) -> None:
        await self.service.initialize()

        self.playback_events.setup.assert_called_once()
        self.voice_lifecycle.setup.assert_called_once()
        self.assertTrue(self.service._initialized)
        self.connection.ensure_available.assert_not_awaited()
        self.connection.start_lazy_connect.assert_called_once()

    async def test_play_returns_unavailable_join_failure_without_player_lookup(
        self,
    ) -> None:
        guild = MagicMock()
        guild.id = 123
        channel = MagicMock()
        self.connection.join = AsyncMock(
            return_value=(VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None)
        )

        result = await self.service.play(guild, channel, "query", 1, 2)

        self.assertIs(result.status, MusicResultStatus.FAILURE)
        self.assertEqual(
            result.data,
            (VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None),
        )
        self.connection.get_player.assert_not_called()

    async def test_play_rejects_join_that_lost_its_player(self) -> None:
        guild = MagicMock(id=123)
        self.connection.join = AsyncMock(return_value=(VoiceCheckResult.SUCCESS, None))

        result = await self.service.play(guild, MagicMock(), "query", 1, 2)

        self.assertIs(result.status, MusicResultStatus.FAILURE)
        self.assertEqual(
            result.data, (VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None)
        )
        self.connection.get_player.assert_any_call(
            guild.id,
            failure_context="successful_join",
        )

    async def test_play_propagates_unexpected_loader_failure(self) -> None:
        guild = MagicMock(id=123)
        player = MagicMock()
        error = RuntimeError("programming failure")
        player.fetch_tracks = AsyncMock(side_effect=error)
        self.connection.get_player.return_value = player

        with (
            patch.object(
                self.service,
                "join",
                new=AsyncMock(return_value=(VoiceCheckResult.SUCCESS, None)),
            ),
            self.assertRaises(RuntimeError) as raised,
        ):
            await self.service.play(guild, MagicMock(), "query", 1, 2)

        self.assertIs(raised.exception, error)

    async def test_play_returns_failure_for_empty_fetch(self) -> None:
        guild = MagicMock(id=123)
        player = MagicMock()
        player.guild = guild
        player.fetch_tracks = AsyncMock(return_value=[])
        join = AsyncMock(return_value=(VoiceCheckResult.SUCCESS, None))
        self.connection.get_player.return_value = player

        with (
            patch.object(self.service, "join", join),
            self.assertLogs(
                "stupidbot.features.music.service",
                level="DEBUG",
            ) as captured,
        ):
            result = await self.service.play(guild, MagicMock(), "query", 1, 2)

        self.assertIs(result.status, MusicResultStatus.FAILURE)
        self.assertEqual(result.message, "Nothing found")
        self.assertIn("guild=123", captured.records[0].getMessage())
        self.assertIn("query='query'", captured.records[0].getMessage())

    async def test_play_empty_playlist_returns_nothing_found(self) -> None:
        guild = MagicMock(id=123)
        playlist = make_playlist("Empty", [])
        player = MagicMock()
        player.fetch_tracks = AsyncMock(return_value=playlist)
        player.enqueue_tracks = AsyncMock()
        join = AsyncMock(return_value=(VoiceCheckResult.SUCCESS, None))
        self.connection.get_player.return_value = player

        with patch.object(self.service, "join", join):
            result = await self.service.play(guild, MagicMock(), "query", 1, 2)

        self.assertIs(result.status, MusicResultStatus.FAILURE)
        self.assertEqual(result.message, "Nothing found")
        player.enqueue_tracks.assert_not_awaited()

    async def test_no_player_command_returns_unavailable_when_known_down(self) -> None:
        result = await self.service.pause(123)

        self.assertIs(result.status, MusicResultStatus.FAILURE)
        self.assertEqual(result.message, MUSIC_SERVICE_UNAVAILABLE_MESSAGE)

    async def test_set_volume_propagates_unexpected_player_failure(self) -> None:
        error = RuntimeError("programming failure")
        player = MagicMock()
        player.set_volume = AsyncMock(side_effect=error)
        self.connection.get_player.return_value = player
        self.volume_repo.save = AsyncMock()

        with self.assertRaises(RuntimeError) as raised:
            await self.service.set_volume(123, 80)

        self.assertIs(raised.exception, error)

    async def test_leave_usable_music_player_succeeds_from_disconnect_result(
        self,
    ) -> None:
        guild = MagicMock(id=123)
        player = MagicMock(spec=MusicPlayer)
        guild.voice_client = player
        disconnect = AsyncMock(return_value=True)
        destroy = AsyncMock()

        with (
            patch.object(self.connection, "disconnect", disconnect),
            patch.object(self.ui.controller, "destroy_for_guild", destroy),
            patch.object(self.service, "end_session", AsyncMock()),
        ):
            result = await self.service.leave(guild)

        self.assertIs(result.status, MusicResultStatus.SUCCESS)
        self.assertEqual(result.message, "Disconnected")
        disconnect.assert_awaited_once_with(guild, force=True)
        self.connection.is_player_usable.assert_not_called()
        self.connection.is_known_unavailable.assert_not_called()

    async def test_leave_succeeds_when_lavalink_is_known_unavailable(
        self,
    ) -> None:
        guild = MagicMock(id=123)
        player = MagicMock(spec=MusicPlayer)
        guild.voice_client = player
        self.connection.is_known_unavailable.return_value = True

        with (
            patch.object(self.connection, "disconnect", AsyncMock(return_value=True)),
            patch.object(self.ui.controller, "destroy_for_guild", AsyncMock()),
            patch.object(self.service, "end_session", AsyncMock()),
        ):
            result = await self.service.leave(guild)

        self.assertIs(result.status, MusicResultStatus.SUCCESS)
        self.connection.is_known_unavailable.assert_not_called()

    async def test_leave_generic_voice_client_succeeds_from_disconnect_result(
        self,
    ) -> None:
        guild = MagicMock(id=123)
        guild.voice_client = MagicMock(spec=discord.VoiceProtocol)
        disconnect = AsyncMock(return_value=True)

        with (
            patch.object(self.connection, "disconnect", disconnect),
            patch.object(self.ui.controller, "destroy_for_guild", AsyncMock()),
            patch.object(self.service, "end_session", AsyncMock()),
        ):
            result = await self.service.leave(guild)

        self.assertIs(result.status, MusicResultStatus.SUCCESS)
        self.assertEqual(result.message, "Disconnected")
        disconnect.assert_awaited_once_with(guild, force=True)

    async def test_leave_returns_error_when_voice_client_remains(self) -> None:
        guild = MagicMock(id=123)
        guild.voice_client = MagicMock(spec=discord.VoiceProtocol)

        with (
            patch.object(self.connection, "disconnect", AsyncMock(return_value=False)),
            patch.object(self.ui.controller, "destroy_for_guild", AsyncMock()),
            patch.object(self.service, "end_session", AsyncMock()),
        ):
            result = await self.service.leave(guild)

        self.assertIs(result.status, MusicResultStatus.ERROR)
        self.assertEqual(
            result.message,
            "Не удалось отключиться от голосового канала.",
        )
        self.assertNotEqual(result.message, MUSIC_SERVICE_UNAVAILABLE_MESSAGE)

    async def test_leave_already_disconnected_keeps_local_cleanup(self) -> None:
        guild = MagicMock(id=123)
        guild.voice_client = None
        self.state.get_session.return_value = None
        disconnect = AsyncMock()
        destroy = AsyncMock()
        end_session = AsyncMock()

        with (
            patch.object(self.connection, "disconnect", disconnect),
            patch.object(self.ui.controller, "destroy_for_guild", destroy),
            patch.object(self.service, "end_session", end_session),
        ):
            result = await self.service.leave(guild)

        self.assertIs(result.status, MusicResultStatus.FAILURE)
        self.assertEqual(result.message, "Not connected")
        destroy.assert_awaited_once_with(
            guild.id,
            ControllerDestroyReason.VOICE_DISCONNECT,
        )
        end_session.assert_awaited_once_with(guild.id)
        self.state.cancel_timer.assert_called_once_with(guild.id)
        disconnect.assert_not_awaited()
