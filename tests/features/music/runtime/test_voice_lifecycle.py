"""Tests for voice and node lifecycle orchestration."""

import asyncio
import unittest
from typing import override
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from stupidbot.features.music.playback.player import MusicPlayer
from stupidbot.features.music.runtime import state as state_module
from stupidbot.features.music.runtime import voice_lifecycle as lifecycle_module
from stupidbot.features.music.runtime.session import MusicSession
from stupidbot.features.music.runtime.state import StateManager
from stupidbot.features.music.runtime.voice_lifecycle import VoiceLifecycleHandlers


class TestVoiceLifecycleHandlers(unittest.IsolatedAsyncioTestCase):
    async def test_move_successor_uses_only_remaining_marker_budget(self) -> None:
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        successor_delay_entered = asyncio.Event()
        release_successor_delay = asyncio.Event()
        clock = MagicMock(monotonic=MagicMock(return_value=100.0))
        player = MagicMock(spec=MusicPlayer)
        player.guild = MagicMock(id=123, voice_client=player)
        self.bot.user.id = 99
        member = MagicMock(id=99, guild=player.guild)
        before = MagicMock(channel=MagicMock())
        after = MagicMock(channel=MagicMock())

        async def delay(_seconds: float) -> None:
            if first_entered.is_set():
                successor_delay_entered.set()
                await release_successor_delay.wait()

        async def wait_ready(_player: object, **_kwargs: object) -> bool:
            if not first_entered.is_set():
                first_entered.set()
                await release_first.wait()
                return False
            return True

        sleep = AsyncMock(side_effect=delay)
        self.connection.wait_voice_ready.side_effect = wait_ready
        with (
            patch.object(lifecycle_module, "time", clock),
            patch.object(asyncio, "sleep", sleep),
        ):
            try:
                await self.handlers._on_websocket_closed(
                    MagicMock(
                        player=player,
                        code=4022,
                        reason="Call terminated",
                        by_discord=False,
                    )
                )
                first = self.handlers._voice_transition_validation_tasks[123]
                await first_entered.wait()
                sleep.assert_awaited_once_with(2.0)
                clock.monotonic.return_value = 101.0
                await self.handlers._handle_bot_voice_state_update(
                    member, before, after
                )
                successor = self.handlers._voice_transition_validation_tasks[123]
                self.assertIsNot(successor, first)
                clock.monotonic.return_value = 115.5
                await successor_delay_entered.wait()
                sleep.assert_awaited_with(0.5)
                clock.monotonic.return_value = 115.75
                release_successor_delay.set()
                await asyncio.gather(first, successor, return_exceptions=True)
                self.connection.wait_voice_ready.assert_awaited_with(
                    player, timeout=0.25
                )
            finally:
                release_first.set()
                release_successor_delay.set()
                await self.handlers.cleanup()

    async def test_cleanup_waits_for_superseded_validator(self) -> None:
        entered = asyncio.Event()
        cancelling = asyncio.Event()
        replacement_entered = asyncio.Event()
        replacement_cancelled = asyncio.Event()
        release = asyncio.Event()

        async def validate(_guild_id: int, _player: object) -> None:
            if not entered.is_set():
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelling.set()
                    await release.wait()
            else:
                replacement_entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    replacement_cancelled.set()

        with patch.object(
            self.handlers, "_validate_voice_transition_recovery", side_effect=validate
        ):
            self.handlers._schedule_voice_transition_validation(
                123, self._make_player()
            )
            await entered.wait()
            self.handlers._schedule_voice_transition_validation(
                123, self._make_player()
            )
            await cancelling.wait()
            await replacement_entered.wait()
            cleanup = asyncio.create_task(self.handlers.cleanup())
            await replacement_cancelled.wait()
            self.assertFalse(cleanup.done())
            release.set()
            await cleanup
        self.connection.invalidate_player.assert_not_awaited()

    async def test_cleanup_rejects_late_events_and_removes_listeners_once(self) -> None:
        self.handlers.setup()
        await self.handlers.cleanup()
        await self.handlers.cleanup()
        self.handlers.setup()
        await self.handlers._on_websocket_closed(
            MagicMock(player=self._make_player(), code=4006)
        )
        self.handlers._schedule_voice_transition_validation(123, self._make_player())
        self.assertFalse(self.handlers._voice_transition_validation_tasks)
        self.assertEqual(self.bot.add_listener.call_count, 4)
        self.assertEqual(self.bot.remove_listener.call_count, 4)
        self.playback.recover.assert_not_called()
        self.ui.controller.destroy_for_guild.assert_not_awaited()

    async def test_new_move_supersedes_pending_failed_validation(self) -> None:
        player = self._make_player()
        self.handlers._recent_voice_transitions[123] = 1.0

        async def wait_ready(*_args: object, **_kwargs: object) -> bool:
            self.handlers._recent_voice_transitions[123] = 2.0
            return False

        self.connection.wait_voice_ready.side_effect = wait_ready
        with patch(
            "stupidbot.features.music.runtime.voice_lifecycle.asyncio.sleep",
            new_callable=AsyncMock,
        ):
            await self.handlers._validate_voice_transition_recovery(123, player)
        self.ui.controller.destroy_for_guild.assert_not_awaited()
        self.connection.invalidate_player.assert_not_awaited()

    async def test_cancelled_validator_preserves_new_transition_marker(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def wait(_delay: float) -> None:
            entered.set()
            await release.wait()

        player = self._make_player()
        self.handlers._recent_voice_transitions[123] = 1.0
        with patch(
            "stupidbot.features.music.runtime.voice_lifecycle.asyncio.sleep", wait
        ):
            self.handlers._schedule_voice_transition_validation(123, player)
            old = self.handlers._voice_transition_validation_tasks[123]
            await entered.wait()
            self.handlers._recent_voice_transitions[123] = 2.0
            self.handlers._schedule_voice_transition_validation(123, player)
            new = self.handlers._voice_transition_validation_tasks[123]
            await asyncio.gather(old, return_exceptions=True)
            self.assertEqual(self.handlers._recent_voice_transitions[123], 2.0)
            self.assertIs(self.handlers._voice_transition_validation_tasks[123], new)
            new.cancel()
            await asyncio.gather(new, return_exceptions=True)

    @override
    def setUp(self) -> None:
        self.bot = MagicMock()
        self.connection = MagicMock()
        self.connection.is_current_player.return_value = True
        self.connection.is_transitioning.return_value = False
        self.connection.wait_voice_ready = AsyncMock(return_value=True)
        self.connection.detach_stale_voice_client = AsyncMock()
        self.connection.invalidate_player = AsyncMock()
        self.connection.is_player_usable.return_value = True
        self.state = MagicMock()
        self.state.get_session.return_value = None
        self.state.is_timer_active.return_value = False
        self.state.cancel_timer = MagicMock()
        self.ui = MagicMock()
        self.ui.spawn_controller = AsyncMock()
        self.ui.controller.destroy_for_guild = AsyncMock()
        self.playback = MagicMock(recover=AsyncMock(return_value=False))
        self.handlers = VoiceLifecycleHandlers(
            self.bot,
            self.connection,
            self.state,
            self.ui,
            self.playback,
        )

    def _make_player(self) -> MagicMock:
        player = MagicMock()
        player.guild.id = 123
        return player

    async def test_non_current_websocket_close_has_no_side_effects(self) -> None:
        player = self._make_player()
        event = MagicMock(
            player=player,
            code=4006,
            reason="stale websocket",
            by_discord=False,
        )
        self.connection.is_current_player.return_value = False

        with (
            patch.object(self.handlers, "heal", new=AsyncMock()) as heal,
            patch.object(
                self.handlers, "_schedule_voice_transition_validation"
            ) as schedule,
        ):
            await self.handlers._on_websocket_closed(event)

        heal.assert_not_awaited()
        schedule.assert_not_called()
        self.connection.detach_stale_voice_client.assert_not_awaited()

    async def test_websocket_close_after_recent_move_defers_controller_cleanup(
        self,
    ) -> None:
        self.bot.user.id = 99
        member = MagicMock()
        member.id = 99
        member.guild.id = 1
        before = MagicMock()
        before.channel = MagicMock(name="old-channel")
        before.channel.name = "old"
        after = MagicMock()
        after.channel = MagicMock(name="new-channel")
        after.channel.name = "new"
        event = MagicMock()
        event.code = 4022
        event.reason = "Disconnected: Call terminated"
        event.by_discord = False
        event.player.guild.id = 1

        await self.handlers._handle_bot_voice_state_update(member, before, after)
        self.playback.recover.assert_not_called()

        with patch.object(
            self.handlers, "_schedule_voice_transition_validation"
        ) as schedule:
            await self.handlers._on_websocket_closed(event)

        self.ui.controller.destroy_for_guild.assert_not_awaited()
        schedule.assert_called_once_with(1, event.player)

    async def test_repeated_websocket_close_after_move_does_not_destroy_controller(
        self,
    ) -> None:
        self.bot.user.id = 99
        member = MagicMock()
        member.id = 99
        member.guild.id = 1
        before = MagicMock()
        before.channel = MagicMock(name="old-channel")
        before.channel.name = "old"
        after = MagicMock()
        after.channel = MagicMock(name="new-channel")
        after.channel.name = "new"
        event = MagicMock()
        event.code = 4022
        event.reason = "Disconnected: Call terminated"
        event.by_discord = False
        event.player.guild.id = 1

        await self.handlers._handle_bot_voice_state_update(member, before, after)

        with patch.object(
            self.handlers, "_schedule_voice_transition_validation"
        ) as schedule:
            await self.handlers._on_websocket_closed(event)
            await self.handlers._on_websocket_closed(event)

        self.ui.controller.destroy_for_guild.assert_not_awaited()
        self.assertEqual(schedule.call_count, 2)

    async def test_delayed_transition_validation_preserves_recovered_controller(
        self,
    ) -> None:
        player = MagicMock(connected=True, channel=MagicMock(), current=MagicMock())
        self.connection.get_player.return_value = player

        with patch(
            "stupidbot.features.music.runtime.voice_lifecycle.asyncio.sleep",
            new=AsyncMock(),
        ):
            await self.handlers._validate_voice_transition_recovery(1, player)

        self.ui.controller.destroy_for_guild.assert_not_awaited()

    async def test_delayed_validation_requires_recovered_voice_channel(self) -> None:
        self.connection.wait_voice_ready.return_value = False
        player = MagicMock(connected=True, channel=None, current=MagicMock())
        player.guild.id = 1
        session = MusicSession(1)
        session.player = player
        self.state.get_session.return_value = session

        with patch(
            "stupidbot.features.music.runtime.voice_lifecycle.asyncio.sleep",
            new=AsyncMock(),
        ):
            await self.handlers._validate_voice_transition_recovery(1, player)

        self.playback.recover.assert_awaited_once_with(
            session, self.ui, force_reconnect=False
        )
        self.assertIsNotNone(session.recovery_deadline)

    async def test_delayed_validation_logs_unexpected_background_failure(self) -> None:
        self.connection.wait_voice_ready.return_value = False
        self.connection.is_player_usable.return_value = False
        player = MagicMock(connected=False, current=None)
        player.guild.id = 1
        session = MusicSession(1)
        session.player = player
        self.state.get_session.return_value = session
        self.playback.recover.side_effect = RuntimeError("programming failure")

        with (
            patch(
                "stupidbot.features.music.runtime.voice_lifecycle.asyncio.sleep",
                new=AsyncMock(),
            ),
            self.assertLogs(
                "stupidbot.features.music.runtime.voice_lifecycle",
                level="ERROR",
            ),
        ):
            await self.handlers._validate_voice_transition_recovery(1, player)

    def test_empty_channel_reason_for_channel_without_humans(self) -> None:
        channel = MagicMock()
        channel.members = [MagicMock(bot=True)]

        reason = self.handlers.empty_channel_reason(channel)

        self.assertEqual(reason, "empty")

    def test_empty_channel_reason_for_all_deafened_humans(self) -> None:
        member = MagicMock(bot=False)
        member.voice.self_deaf = True
        member.voice.deaf = False
        channel = MagicMock()
        channel.members = [member]

        reason = self.handlers.empty_channel_reason(channel)

        self.assertEqual(reason, "all_deafened")

    def test_empty_channel_reason_is_none_for_active_human(self) -> None:
        member = MagicMock(bot=False)
        member.voice.self_deaf = False
        member.voice.deaf = False
        channel = MagicMock()
        channel.members = [member]

        reason = self.handlers.empty_channel_reason(channel)

        self.assertIsNone(reason)


class TestBotVoiceMoveTimers(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self) -> None:
        self.bot = MagicMock()
        self.bot.user.id = 99
        self.guild = MagicMock(spec=discord.Guild, id=123)
        self.member = MagicMock(spec=discord.Member, id=99, guild=self.guild, bot=True)
        self.state = StateManager()
        self.handlers = VoiceLifecycleHandlers(
            self.bot, MagicMock(), self.state, MagicMock(), MagicMock()
        )

    def _channel(self, channel_id: int, *, occupancy: str) -> MagicMock:
        channel = MagicMock(spec=discord.VoiceChannel, id=channel_id, guild=self.guild)
        human = MagicMock(spec=discord.Member, bot=False)
        human.voice = MagicMock(
            spec=discord.VoiceState, self_deaf=occupancy == "deafened", deaf=False
        )
        channel.members = [] if occupancy == "empty" else [human]
        return channel

    async def _move(self, before: MagicMock, after: MagicMock) -> None:
        self.member.voice = MagicMock(spec=discord.VoiceState, channel=after)
        await self.handlers._on_voice_state_update(
            self.member,
            MagicMock(spec=discord.VoiceState, channel=before),
            self.member.voice,
        )

    async def test_move_from_active_to_effectively_empty_starts_timer(self) -> None:
        for occupancy, reason in (("empty", "empty"), ("deafened", "all_deafened")):
            with self.subTest(occupancy=occupancy):
                self.state.cancel_timer(self.guild.id)
                with patch.object(state_module, "monotonic", return_value=100):
                    await self._move(
                        self._channel(1, occupancy="active"),
                        self._channel(2, occupancy=occupancy),
                    )

                self.assertTrue(self.state.is_timer_active(self.guild.id))
                with patch.object(state_module, "monotonic", return_value=101):
                    expired = self.state.get_expired_timers(timeout_duration=0)
                self.assertEqual(
                    [(timer.guild_id, timer.reason) for timer in expired],
                    [(self.guild.id, reason)],
                )

    async def test_move_between_active_channels_keeps_timer_absent(self) -> None:
        await self._move(
            self._channel(1, occupancy="active"),
            self._channel(2, occupancy="active"),
        )

        self.assertFalse(self.state.is_timer_active(self.guild.id))

    async def test_move_from_empty_to_active_cancels_timer(self) -> None:
        self.state.start_timer(self.guild.id, "empty")

        await self._move(
            self._channel(1, occupancy="empty"),
            self._channel(2, occupancy="active"),
        )

        self.assertFalse(self.state.is_timer_active(self.guild.id))
