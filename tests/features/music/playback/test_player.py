"""Tests for queue-entry and playback-attempt transitions."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
import mafic

from stupidbot.features.music.playback.models import (
    PLAYBACK_USER_DATA_KEY,
    PlaybackAttempt,
    QueueEntry,
)
from stupidbot.features.music.playback.player import MusicPlayer
from tests.features.music.fixtures import make_entry, player_payload


def _make_player(*, current: QueueEntry | None = None) -> MusicPlayer:
    guild = MagicMock(spec=discord.Guild, id=123)
    channel = MagicMock(spec=discord.VoiceChannel, guild=guild)
    player = MusicPlayer(MagicMock(spec=discord.Client), channel)
    player.current_attempt = PlaybackAttempt(1, current) if current else None
    if current:
        player.set_state(player_payload(guild.id, current.track))
    return player


def _require_attempt(attempt: PlaybackAttempt | None) -> PlaybackAttempt:
    if attempt is None:
        raise AssertionError("expected playback attempt")
    return attempt


class TestMusicPlayer(unittest.IsolatedAsyncioTestCase):
    def test_stuck_position_does_not_advance_with_wall_time(self) -> None:
        player = _make_player(current=make_entry("current", length=60_000))
        with patch("mafic.player.monotonic", return_value=0.0):
            player.update_state(
                {"time": 0, "position": 1000, "connected": True, "ping": 1}
            )
        attempt = _require_attempt(player.current_attempt)
        with patch("mafic.player.monotonic", return_value=10.0) as clock:
            self.assertEqual(player.position, 11_000)
            player.mark_stuck(attempt)
            self.assertEqual(player.position, 1000)
            player.update_state(
                {"time": 9000, "position": 1000, "connected": True, "ping": 1}
            )
            self.assertEqual(player.position, 1000)
            player.update_state(
                {"time": 9000, "position": 2000, "connected": True, "ping": 1}
            )
            self.assertIsNone(player.stuck_attempt)
            clock.return_value = 11.0
            self.assertEqual(player.position, 3000)

    async def test_stuck_status_clears_after_backward_seek_and_reported_progress(
        self,
    ) -> None:
        player = _make_player(current=make_entry("current", length=120_000))
        player.update_state(
            {"time": 0, "position": 60_000, "connected": True, "ping": 1}
        )
        attempt = _require_attempt(player.current_attempt)
        player.mark_stuck(attempt)
        with patch.object(player, "seek", new_callable=AsyncMock):
            self.assertTrue(await player.seek_attempt(attempt, 10_000))
        self.assertIs(player.stuck_attempt, attempt)
        player.update_state(
            {"time": 100, "position": 10_000, "connected": True, "ping": 1}
        )
        self.assertIs(player.stuck_attempt, attempt)
        player.update_state(
            {"time": 200, "position": 11_000, "connected": True, "ping": 1}
        )
        self.assertIsNone(player.stuck_attempt)

    def test_stuck_status_does_not_clear_on_paused_or_disconnected_progress(
        self,
    ) -> None:
        player = _make_player(current=make_entry("current"))
        attempt = _require_attempt(player.current_attempt)
        player.set_state(
            player_payload(123, attempt.entry.track, paused=True, position=1000)
        )
        player.mark_stuck(attempt)
        player.update_state(
            {"time": 100, "position": 2000, "connected": True, "ping": 1}
        )
        self.assertIs(player.stuck_attempt, attempt)
        player.set_state(player_payload(123, attempt.entry.track, position=2000))
        player.update_state(
            {"time": 200, "position": 3000, "connected": False, "ping": 1}
        )
        self.assertIs(player.stuck_attempt, attempt)

    def test_new_player_starts_not_stale_and_can_be_marked_stale(self) -> None:
        player = _make_player()
        self.assertFalse(player.is_stale)
        player.mark_stale()
        self.assertTrue(player.is_stale)

    async def test_play_sends_exact_attempt_token_in_user_data(self) -> None:
        player = _make_player()
        attempt = PlaybackAttempt(1, make_entry("tagged"))
        with patch.object(player, "play", new=AsyncMock()) as play:
            await player.launch(attempt, attempt.entry.track, position=0, paused=False)

        await_args = play.await_args
        if await_args is None:
            self.fail("MusicPlayer did not call Mafic play")
        self.assertEqual(
            await_args.kwargs["user_data"],
            {PLAYBACK_USER_DATA_KEY: attempt.event_token},
        )

    async def test_seek_attempt_waits_for_lock_and_refuses_replacement(self) -> None:
        expected_entry = make_entry("expected", entry_id=1)
        replacement_entry = make_entry("replacement", entry_id=2)
        player = _make_player(current=expected_entry)
        expected = _require_attempt(player.current_attempt)
        replacement = PlaybackAttempt(2, replacement_entry)
        entered = asyncio.Event()

        async def guarded_seek() -> bool:
            entered.set()
            return await player.seek_attempt(expected, 4_000)

        await player.operations.acquire()
        with patch.object(player, "seek", new=AsyncMock()) as seek_mock:
            task = asyncio.create_task(guarded_seek())
            await entered.wait()
            player.current_attempt = replacement
            player.operations.release()
            sought = await task

        self.assertFalse(sought)
        self.assertIs(player.current_attempt, replacement)
        seek_mock.assert_not_awaited()

    async def test_seek_attempt_allows_expected_attempt_with_empty_mafic_cache(
        self,
    ) -> None:
        player = _make_player()
        replacement = PlaybackAttempt(2, make_entry("replacement", entry_id=2))
        player.current_attempt = replacement
        self.assertIsNone(player.current)

        with patch.object(player, "seek", new=AsyncMock()) as seek_mock:
            result = await player.seek_attempt(replacement, 10_000)

        self.assertTrue(result)
        self.assertIs(player.current_attempt, replacement)
        seek_mock.assert_awaited_once_with(10_000)

    async def test_toggle_pause_waits_for_lock_and_refuses_replacement(self) -> None:
        player = _make_player(current=make_entry("expected"))
        expected = _require_attempt(player.current_attempt)
        replacement = PlaybackAttempt(2, make_entry("replacement", entry_id=2))
        entered = asyncio.Event()

        async def guarded_toggle() -> bool | None:
            entered.set()
            return await player.toggle_pause_for_attempt(expected)

        await player.operations.acquire()
        with (
            patch.object(player, "update", new=AsyncMock()) as update_mock,
            patch.object(player, "pause", new=AsyncMock()) as pause_mock,
            patch.object(player, "resume", new=AsyncMock()) as resume_mock,
        ):
            task = asyncio.create_task(guarded_toggle())
            await entered.wait()
            self.assertFalse(task.done())
            player.current_attempt = replacement
            player.operations.release()
            paused = await task

        self.assertIsNone(paused)
        self.assertIs(player.current_attempt, replacement)
        update_mock.assert_not_awaited()
        pause_mock.assert_not_awaited()
        resume_mock.assert_not_awaited()

    async def test_toggle_pause_uses_one_update_and_returns_new_state(self) -> None:
        player = _make_player(current=make_entry("expected"))
        expected = _require_attempt(player.current_attempt)

        for initial, new_state in ((False, True), (True, False)):
            with self.subTest(initial=initial):
                player.set_state(
                    player_payload(123, expected.entry.track, paused=initial)
                )
                with patch.object(player, "update", new=AsyncMock()) as update_mock:
                    paused = await player.toggle_pause_for_attempt(expected)

                self.assertIs(paused, new_state)
                update_mock.assert_awaited_once_with(pause=new_state)

    async def test_voice_server_update_propagates_error_without_cleanup(
        self,
    ) -> None:
        player = _make_player()
        with (
            patch.object(player, "cleanup") as cleanup,
            patch.object(
                mafic.Player,
                "on_voice_server_update",
                new=AsyncMock(side_effect=aiohttp.ClientConnectionError("down")),
            ),
            self.assertRaises(aiohttp.ClientConnectionError),
        ):
            await player.on_voice_server_update(
                {"token": "test-token", "guild_id": "123", "endpoint": "voice.test"}
            )
        cleanup.assert_not_called()

    async def test_update_propagates_error_without_cleanup(self) -> None:
        player = _make_player()
        with (
            patch.object(player, "cleanup") as cleanup,
            patch.object(
                mafic.Player,
                "update",
                new=AsyncMock(side_effect=mafic.HTTPNotFound("Session not found")),
            ),
            self.assertRaises(mafic.HTTPNotFound),
        ):
            await player.update(pause=True)
        cleanup.assert_not_called()
