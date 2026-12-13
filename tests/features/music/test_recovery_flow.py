"""Recovery and leave through the composed music graph with offline transports."""

import asyncio
import copy
import secrets
import unittest
from collections.abc import Mapping
from time import monotonic
from typing import Literal, override
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import discord
import mafic
from discord.ext import commands
from discord.utils import MISSING
from mafic.errors import RequestNotSent
from mafic.typings import JSONValue, TrackWithInfo
from mafic.typings import Player as PlayerPayload
from mafic.typings.incoming import TrackEndEvent as TrackEndPayload

from stupidbot import settings
from stupidbot.features.music.composition import create_music_components
from stupidbot.features.music.discord import music_cog
from stupidbot.features.music.playback.models import (
    PLAYBACK_USER_DATA_KEY,
    PlaybackAttempt,
    RepeatMode,
)
from stupidbot.features.music.playback.player import MusicPlayer
from stupidbot.features.music.repository import VolumeData, VolumeRepository
from stupidbot.features.music.results import (
    MusicErrorCode,
    MusicResultReason,
    VoiceCheckResult,
)
from stupidbot.features.music.runtime import recovery as recovery_module
from stupidbot.features.music.runtime import state as state_module
from stupidbot.features.music.runtime.session import MusicRun, MusicSession
from tests.features.music.fixtures import make_playlist, make_track
from tests.storage.fixtures import temporary_database


def track_payload(
    track: mafic.Track, metadata: Mapping[str, JSONValue]
) -> TrackWithInfo:
    return {
        "encoded": track.id,
        "info": {
            "identifier": track.identifier,
            "isSeekable": track.seekable,
            "author": track.author,
            "length": track.length,
            "isStream": track.stream,
            "position": 0,
            "title": track.title,
            "uri": track.uri,
            "sourceName": track.source,
        },
        "userData": dict(metadata),
        "pluginInfo": {},
    }


class TestComposedSessionRecovery(unittest.IsolatedAsyncioTestCase):
    @override
    async def asyncSetUp(self) -> None:
        _, database = await temporary_database(self)
        self.volumes = VolumeRepository(database)
        await self.volumes.save(VolumeData(1, 37))
        self.bot = MagicMock(spec=commands.Bot)
        self.bot.is_closed.return_value = False
        self.guild = MagicMock(spec=discord.Guild, id=1, voice_client=None)
        self.guild.change_voice_state = AsyncMock()
        self.channel = MagicMock(spec=discord.VoiceChannel, id=10, guild=self.guild)
        self.channel._get_voice_client_key.return_value = (1, "guild_id")
        self.channel.connect = AsyncMock(side_effect=self._connect_voice)
        self.guild.get_channel.return_value = self.channel
        self.member = MagicMock(
            spec=discord.Member, voice=MagicMock(channel=self.channel)
        )
        self.guild.get_member.return_value = self.member
        self.bot.get_guild.return_value = self.guild
        self.bot.guilds = [self.guild]
        self.bot._connection = MagicMock(
            _remove_voice_client=MagicMock(side_effect=self._remove_voice_client)
        )
        self.text_channel = MagicMock(spec=discord.TextChannel, id=20)
        message = MagicMock(spec=discord.Message, id=30, channel=self.text_channel)
        self.text_channel.send = AsyncMock(return_value=message)
        self.text_channel.get_partial_message.return_value.delete = AsyncMock()
        self.bot.get_channel.return_value = self.text_channel
        self.node = mafic.Node[discord.Client](
            host="localhost",
            port=2333,
            label="recovery",
            password=self.id(),
            client=self.bot,
        )
        self.node._version = 4
        self.node._session_id = "initial"
        self.node._available = True
        self.destroy = self.enterContext(
            patch.object(mafic.Node, "destroy", new=AsyncMock())
        )
        self.enterContext(
            patch.object(mafic.Node, "fetch_player", side_effect=self._fetch_player)
        )

        self.launches: list[tuple[str, int | None, bool | None]] = []
        self.launch_error: Exception | None = None
        self.control_errors: dict[tuple[int | None, bool | None], Exception] = {}
        self.playback_requested = asyncio.Event()
        self.playback_cancelled = asyncio.Event()
        self.release_playback = asyncio.Event()
        self.release_playback.set()
        self.enterContext(
            patch.object(
                mafic.Node, "update", new=AsyncMock(side_effect=self._update_player)
            )
        )
        tracks = [
            make_track(name, length=60_000) for name in ("current", "next", "last")
        ]
        self.enterContext(
            patch.object(
                mafic.Node,
                "fetch_tracks",
                new=AsyncMock(return_value=make_playlist("queue", tracks)),
            )
        )
        self.components = create_music_components(self.bot, self.volumes)
        # Delay values are asserted by their own tests; the rest of the graph
        # should not spend real recovery time on them.
        self.enterContext(
            patch.object(recovery_module, "REBUILD_JOIN_SETTLE_SECONDS", 0.0)
        )
        self.enterContext(
            patch.object(recovery_module, "WARM_START_DELAY_SECONDS", 0.0)
        )
        with patch.object(mafic.Node, "connect", new=AsyncMock()):
            await self.components.connection.pool.add_node(self.node)
        self.addAsyncCleanup(self.components.controllers.cleanup)
        self.addAsyncCleanup(self.components.service.cleanup)
        result = await self.components.service.play(
            self.guild, self.channel, "queue", 42, 20
        )
        self.assertTrue(result.is_success)
        self.original = self._current_player()
        self.session = self._session()
        await self.components.playback_events._on_track_start(
            MagicMock(player=self.original, track=self.original.current)
        )
        self.assertIn(1, self.components.controllers.controllers)

    def _remove_voice_client(self, _guild_id: int) -> None:
        self.guild.voice_client = None

    async def _connect_voice(self, **_kwargs: object) -> MusicPlayer:
        self.remote: PlayerPayload = {
            "guildId": "1",
            "track": None,
            "paused": False,
            "volume": 100,
            "filters": {},
            "state": {"time": 1000, "position": 0, "connected": True, "ping": 1},
            "voice": {
                "sessionId": "session",
                "token": secrets.token_hex(16),
                "endpoint": "voice.example.com",
                "channelId": "10",
            },
        }
        player = MusicPlayer(self.bot, self.channel)
        player._node = self.node
        player.set_state(copy.deepcopy(self.remote))
        self.node.add_player(1, player)
        self.guild.voice_client = player
        return player

    async def _update_player(
        self,
        *,
        track: object = MISSING,
        user_data: Mapping[str, JSONValue] | None = None,
        volume: int | None = None,
        position: int | None = None,
        pause: bool | None = None,
        **_kwargs: object,
    ) -> PlayerPayload:
        if isinstance(track, mafic.Track):
            await self._receive_launch(track, user_data, position, pause)
        elif (error := self.control_errors.get((position, pause))) is not None:
            raise error
        elif track is None:
            self.remote["track"] = None
        if volume is not None:
            self.remote["volume"] = volume
        if position is not None:
            self.remote["state"]["position"] = position
        if pause is not None:
            self.remote["paused"] = pause
        return copy.deepcopy(self.remote)

    async def _receive_launch(
        self,
        track: mafic.Track,
        user_data: Mapping[str, JSONValue] | None,
        position: int | None,
        pause: bool | None,
    ) -> None:
        self.launches.append((track.identifier, position, pause))
        self.playback_requested.set()
        try:
            await self.release_playback.wait()
        except asyncio.CancelledError:
            self.playback_cancelled.set()
            await self.release_playback.wait()
            raise
        if self.launch_error is not None:
            raise self.launch_error
        self.remote["track"] = track_payload(track, user_data or {})

    def _current_player(self) -> MusicPlayer:
        player = self.components.connection.get_player(1)
        if player is None:
            self.fail("Expected a usable voice player")
        return player

    async def _fetch_player(self, _guild_id: int) -> PlayerPayload:
        return copy.deepcopy(self.remote)

    def _session(self) -> MusicSession:
        session = self.components.state.get_session(1)
        if session is None:
            self.fail("Expected a guild music session")
        return session

    def _attempt(self, player: MusicPlayer) -> PlaybackAttempt:
        attempt = player.current_attempt
        if attempt is None:
            self.fail("Expected a launched attempt")
        return attempt

    def _end_event(
        self,
        player: MusicPlayer,
        attempt: PlaybackAttempt,
        reason: Literal["finished", "loadFailed"] = "finished",
    ) -> mafic.TrackEndEvent[MusicPlayer]:
        track = copy.copy(attempt.entry.track)
        track.user_data = {PLAYBACK_USER_DATA_KEY: attempt.event_token}
        payload: TrackEndPayload = {
            "op": "event",
            "type": "TrackEndEvent",
            "guildId": "1",
            "track": track_payload(track, track.user_data),
            "reason": reason,
        }
        if player.assigned_node is not None:
            player.dispatch_event(payload)
        return mafic.TrackEndEvent(player=player, track=track, payload=payload)

    async def _outage(self) -> None:
        self.node._available = False
        await self.components.voice_lifecycle.on_node_unavailable(self.node)

    async def _ready(self, *, new_session: bool = False) -> None:
        if new_session:
            self.node._session_id = "replacement"
        self.node._available = True
        await self.components.voice_lifecycle.on_node_ready(self.node)

    async def test_pause_and_resume_report_the_state_applied_to_playback(self) -> None:
        service = self.components.service

        paused = await service.pause(1)
        self.assertTrue(paused.is_success)
        self.assertIs(paused.reason, MusicResultReason.PAUSED)
        self.assertTrue(self.remote["paused"])

        resumed = await service.resume(1)
        self.assertTrue(resumed.is_success)
        self.assertIs(resumed.reason, MusicResultReason.RESUMED)
        self.assertFalse(self.remote["paused"])

    async def test_reconnect_replaces_healthy_player_after_pending_pause(self) -> None:
        service = self.components.service
        run = self.session.current
        waiting = self.session.snapshot().queue
        attempt = self._attempt(self.original)
        started = asyncio.Event()

        async def reconnect() -> bool:
            started.set()
            return await service.reconnect(1)

        async with self.original.operations:
            task = asyncio.create_task(reconnect())
            await asyncio.wait_for(started.wait(), 2)
            self.assertFalse(await service.reconnect(1))
            self.assertFalse(await self.components.voice_lifecycle.heal(1))
            await self.original.pause()
            self.original.update_state(
                {"time": 1001, "position": 12500, "connected": True, "ping": 1}
            )

        with self.assertNoLogs(
            "stupidbot.features.music.runtime.connection", "WARNING"
        ):
            self.assertTrue(await asyncio.wait_for(task, 2))
        player = self._current_player()
        self.assertIsNot(player, self.original)
        self.assertTrue(self.original.disconnect_started)
        self.assertIs(self._attempt(player).entry, attempt.entry)
        self.assertEqual(self.remote["state"]["position"], 12500)
        self.assertTrue(self.remote["paused"])
        self.assertEqual(self.remote["volume"], 37)
        await self.components.playback_events._on_track_end(
            self._end_event(self.original, attempt)
        )
        self.assertIs(self.session.current, run)
        self.assertEqual(self.session.snapshot().queue, waiting)
        self.assertIsNone(self.session.recovery_deadline)

    async def test_leave_cancels_reconnect_and_blocks_competing_join(self) -> None:
        service = self.components.service
        entered = asyncio.Event()

        async def connect(**_kwargs: object) -> None:
            entered.set()
            await asyncio.Future()

        with patch.object(self.channel, "connect", side_effect=connect):
            task = asyncio.create_task(service.reconnect(1))
            await asyncio.wait_for(entered.wait(), 2)
            result, _ = await service.join(self.guild, self.channel)
            self.assertIs(result, VoiceCheckResult.RECOVERING)
            self.assertTrue((await service.leave(self.guild)).is_success)
            self.assertTrue(task.cancelled())
        self.assertIsNone(self.components.state.get_session(1))
        self.assertIsNone(self.guild.voice_client)

    async def test_resumed_player_keeps_current_waiting_controller_and_pause(
        self,
    ) -> None:
        attempt = self._attempt(self.original)
        snapshot = self.session.snapshot()
        controller = self.components.controllers.controllers[1]
        await self.original.pause()
        await self._outage()
        await self._ready()

        self.assertIs(self.session.player, self.original)
        self.assertIs(self.original.current_attempt, attempt)
        self.assertIs(self.components.controllers.controllers[1], controller)
        self.assertEqual(self.session.snapshot(), snapshot)
        self.assertTrue(self.original.paused)
        self.assertEqual(len(self.launches), 1)
        self.channel.connect.assert_awaited_once()
        self.destroy.assert_not_awaited()
        self.assertIsNone(self.session.recovery_deadline)

    async def test_new_remote_session_preserves_run_history_pause_position_and_volume(
        self,
    ) -> None:
        old_attempt = self._attempt(self.original)
        waiting = self.session.snapshot().queue
        run = self.session.current
        self.session.set_repeat(RepeatMode.QUEUE)
        await self.original.pause()
        self.original.update_state(
            {"time": 1001, "position": 12500, "connected": True, "ping": 1}
        )
        await self._outage()
        await self.original.disconnect(force=True)
        await self._ready(new_session=True)

        player = self._current_player()
        self.assertIsNot(player, self.original)
        self.assertIs(self.session.current, run)
        self.assertIs(self._attempt(player).entry, old_attempt.entry)
        self.assertNotEqual(self._attempt(player).event_token, old_attempt.event_token)
        self.assertEqual(self.session.snapshot().queue, waiting)
        self.assertEqual(self.session.snapshot().repeat_mode, RepeatMode.QUEUE)
        self.assertEqual(self.launches[-1], ("current", 12500, True))
        self.assertEqual(self.remote["volume"], 37)
        await self.components.playback_events._on_track_end(
            self._end_event(self.original, old_attempt)
        )
        self.assertIs(self.session.current, run)
        await self.components.playback_events._on_track_end(
            self._end_event(player, self._attempt(player))
        )
        self.assertEqual([x.title for x in self.session.tracks], ["Track current"])
        self.assertEqual(
            self.session.snapshot().queue, (waiting[-1], old_attempt.entry)
        )

    async def test_same_remote_session_missing_player_restarts_unknown_position(
        self,
    ) -> None:
        run = self.session.current
        if (track := self.original.current) is not None:
            track.user_data.clear()
        await self._outage()
        await self.original.disconnect(force=True)
        await self._ready()

        self.assertIsNot(self._current_player(), self.original)
        self.assertIs(self.session.current, run)
        self.assertEqual(self.launches[-1], ("current", 0, False))
        self.assertIsNone(self.session.recovery_deadline)

    async def test_rebuild_waits_for_voice_leave_before_join(self) -> None:
        await self._outage()
        await self.original.disconnect(force=True)
        order: list[tuple[str, int]] = []
        real_sleep = asyncio.sleep

        async def sleep(seconds: float) -> None:
            order.append(("sleep", int(seconds * 1000)))
            # Yield so the controller loop and test harness keep running.
            await real_sleep(0)

        async def connect(**_kwargs: object) -> MusicPlayer:
            order.append(("connect", 0))
            return await self._connect_voice(**_kwargs)

        with (
            patch.object(recovery_module, "REBUILD_JOIN_SETTLE_SECONDS", 2.0),
            patch.object(asyncio, "sleep", sleep),
            patch.object(self.channel, "connect", new=AsyncMock(side_effect=connect)),
        ):
            await self._ready(new_session=True)
        self.assertIn(("sleep", 2000), order)
        self.assertLess(order.index(("sleep", 2000)), order.index(("connect", 0)))
        self.assertIsNone(self.session.recovery_deadline)

    async def test_ready_with_disconnected_voice_keeps_deadline_until_monitor_retry(
        self,
    ) -> None:
        await self._outage()
        deadline = self.session.recovery_deadline
        self.remote["state"]["connected"] = False
        self.channel.connect.side_effect = TimeoutError
        await self._ready()
        self.assertEqual(self.session.recovery_deadline, deadline)
        self.assertEqual(len(self.launches), 1)

        self.channel.connect.side_effect = self._connect_voice
        await self.components.service.check_auto_leave()
        self.assertIsNone(self.session.recovery_deadline)
        self.assertIsNotNone(self._current_player())
        self.assertEqual(len(self.launches), 2)

    async def test_idle_rebuild_does_not_start_playback(self) -> None:
        service = self.components.service
        await service.stop(1)
        await self._outage()
        await self.original.disconnect(force=True)
        await self._ready(new_session=True)
        self.assertEqual(len(self.launches), 1)
        self.assertIsNone(self.session.current)
        self.assertIsNone(self.session.recovery_deadline)

    async def test_recovery_keeps_queue_read_remove_and_leave_until_expiry(
        self,
    ) -> None:
        await self._outage()
        first_deadline = self.session.recovery_deadline
        if first_deadline is None:
            self.fail("Expected a recovery deadline")
        await self._outage()
        self.assertEqual(self.session.recovery_deadline, first_deadline)
        service = self.components.service
        denied = await service.play(self.guild, self.channel, "lookup", 42, 20)
        self.assertEqual(denied.data, (VoiceCheckResult.RECOVERING, None))
        queued = await service.get_queue(1)
        self.assertEqual(queued.data, self.session.snapshot())
        last = self.session.snapshot().queue[-1]
        self.assertFalse(
            (await service.remove_queued_entries(1, (last,), 7)).is_success
        )
        self.assertTrue(
            (await service.remove_queued_entries(1, (last,), 42)).is_success
        )
        self.session.recovery_deadline = monotonic() - 1
        await service.check_auto_leave()
        self.assertIsNone(self.components.state.get_session(1))
        self.assertEqual([x.title for x in self.session.tracks], ["Track current"])
        self.bot.dispatch.assert_any_call("music_session_end", 1, self.session, 20)
        await service.check_auto_leave()
        self.assertEqual(
            len(
                [
                    x
                    for x in self.bot.dispatch.call_args_list
                    if x.args[0] == "music_session_end"
                ]
            ),
            1,
        )

    async def test_finished_settles_once_when_successor_launch_times_out(self) -> None:
        attempt = self._attempt(self.original)
        waiting = self.session.snapshot().queue
        self.launch_error = TimeoutError()
        event = self._end_event(self.original, attempt)
        await self.components.playback_events._on_track_end(event)
        await self.components.playback_events._on_track_end(event)
        self.assertEqual([x.title for x in self.session.tracks], ["Track current"])
        self.assertFalse(self.session.tracks[0].skipped)
        self.assertIs(self.session.snapshot().current, waiting[0])
        self.assertEqual(self.session.snapshot().queue, waiting[1:])
        self.assertIs(self._attempt(self.original).entry, waiting[0])
        self.assertIsNotNone(self.session.recovery_deadline)
        self.assertEqual(len(self.launches), 2)

    async def test_refused_successor_retires_token_and_retries_same_request(
        self,
    ) -> None:
        first = self._attempt(self.original)
        next_entry, last = self.session.snapshot().queue
        self.launch_error = mafic.HTTPBadRequest("launch rejected")
        self.playback_requested.clear()
        self.release_playback.clear()
        end = self.components.playback_events._on_track_end
        finishing = asyncio.create_task(end(self._end_event(self.original, first)))
        try:
            await asyncio.wait_for(self.playback_requested.wait(), 2)
            rejected = self._attempt(self.original)
        finally:
            self.release_playback.set()
            await finishing

        self.assertIsNone(self.original.current_attempt)
        self.assertIs(self.session.snapshot().current, next_entry)
        self.assertEqual(self.session.snapshot().queue, (last,))
        self.assertEqual([x.title for x in self.session.tracks], ["Track current"])
        # A stale GET can still contain the already settled predecessor.
        self.launch_error = None
        await self.components.service.check_auto_leave()
        current = self._attempt(self.original)
        self.assertIs(current.entry, next_entry)
        self.assertNotEqual(current.event_token, rejected.event_token)
        self.assertIsNone(self.session.recovery_deadline)
        await end(self._end_event(self.original, rejected))
        self.assertIs(self.original.current_attempt, current)
        self.assertEqual([x.title for x in self.session.tracks], ["Track current"])

    async def test_unsent_launch_preserves_acceptance_and_retries_on_idle_binding(
        self,
    ) -> None:
        service = self.components.service
        self.assertTrue((await service.stop(1)).is_success)
        self.launch_error = RequestNotSent("HTTP session closed before send")
        result = await service.play(self.guild, self.channel, "lookup", 42, 20)
        self.assertTrue(result.is_success)
        data = result.data
        if data is None or isinstance(data, tuple):
            self.fail("Expected acceptance details")
        self.assertTrue(data.get("launch_interrupted"))
        self.assertIsNone(self.original.current_attempt)
        accepted = self.session.snapshot()
        self.assertIsNotNone(accepted.current)
        self.assertEqual(len(accepted.queue), 2)
        self.assertEqual(self.session.channel_usage, {20: 2})

        self.launch_error = None
        await service.check_auto_leave()
        self.assertEqual(self.session.snapshot(), accepted)
        self.assertIs(self._attempt(self.original).entry, accepted.current)
        self.assertIsNone(self.session.recovery_deadline)

    async def test_failed_stop_retires_controls_and_recovery_stops_old_audio(
        self,
    ) -> None:
        service = self.components.service
        attempt = self._attempt(self.original)
        self.control_errors[None, None] = TimeoutError()
        self.assertFalse((await service.stop(1)).is_success)

        self.assertNotIn(1, self.components.controllers.controllers)
        self.assertIsNone(self.session.snapshot().current)
        self.assertEqual(self.session.snapshot().queue, ())
        self.assertFalse(await self.original.seek_attempt(attempt, 1000))
        self.assertIsNotNone(self.remote["track"])

        self.control_errors.clear()
        await service.check_auto_leave()
        self.assertIsNone(self.remote["track"])
        self.assertIsNone(self.session.recovery_deadline)
        self.assertEqual(len(self.launches), 1)

    async def test_successor_controls_open_while_old_message_deletion_waits(
        self,
    ) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        controllers = self.components.controllers

        async def delete(_channel_id: int, _message_id: int) -> None:
            entered.set()
            await release.wait()

        with patch.object(controllers, "_safe_delete_message", side_effect=delete):
            skipping = asyncio.create_task(self.components.service.skip(1))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                successor = self._attempt(self.original)
                await asyncio.wait_for(
                    self.components.playback_events._on_track_start(
                        MagicMock(player=self.original, track=self.original.current)
                    ),
                    2,
                )
                self.assertIs(controllers.controllers[1].attempt, successor)
            finally:
                release.set()
                result = await skipping
        self.assertTrue(result.is_success)
        self.assertIs(controllers.controllers[1].attempt, successor)

    async def test_skip_refusal_retires_old_controls_and_retries_current(self) -> None:
        service = self.components.service
        attempt = self._attempt(self.original)
        next_entry, last = self.session.snapshot().queue
        self.launch_error = mafic.HTTPBadRequest("launch rejected")
        self.assertFalse((await service.skip(1, expected=attempt)).is_success)

        self.assertNotIn(1, self.components.controllers.controllers)
        self.assertIsNone(self.remote["track"])
        self.assertIs(self.session.snapshot().current, next_entry)
        self.assertEqual(self.session.snapshot().queue, (last,))
        self.assertEqual([item.skipped for item in self.session.tracks], [True])

        self.launch_error = None
        await service.check_auto_leave()
        self.assertIs(self._attempt(self.original).entry, next_entry)
        self.assertIsNone(self.session.recovery_deadline)

    async def test_rotate_timeout_rebuilds_without_undoing_rotation(self) -> None:
        service = self.components.service
        old = self._attempt(self.original)
        next_entry, last = self.session.snapshot().queue
        self.launch_error = TimeoutError()
        self.assertFalse((await service.rotate(1)).is_success)
        self.assertNotIn(1, self.components.controllers.controllers)
        snapshot = self.session.snapshot()
        self.assertIs(snapshot.current, next_entry)
        self.assertEqual(snapshot.queue, (last, old.entry))

        self.launch_error = None
        await service.check_auto_leave()
        player = self._current_player()
        self.assertIsNot(player, self.original)
        self.assertIs(self._attempt(player).entry, next_entry)
        self.assertEqual(self.session.snapshot(), snapshot)
        self.assertIsNone(self.session.recovery_deadline)

    async def test_repeated_launch_refusal_starts_next_track(self) -> None:
        service = self.components.service
        self.launch_error = mafic.HTTPBadRequest("invalid launch")
        self.assertFalse((await service.skip(1)).is_success)
        refused = self.session.snapshot().current
        await service.check_auto_leave()
        self.assertIs(self.session.snapshot().current, refused)
        self.assertIsNotNone(self.session.recovery_deadline)

        self.launch_error = None
        await service.check_auto_leave()
        last = self.session.snapshot().current
        self.assertIsNotNone(last)
        self.assertIsNot(last, refused)
        self.assertEqual(self.session.snapshot().queue, ())
        self.assertIsNone(self.session.recovery_deadline)
        self.assertEqual(self._attempt(self.original).entry, last)
        self.assertEqual(
            [(track.title, track.skipped) for track in self.session.tracks],
            [("Track current", True)],
        )

    async def test_authorization_refusal_keeps_current_and_waiting_queue(
        self,
    ) -> None:
        service = self.components.service
        next_entry, last = self.session.snapshot().queue
        self.launch_error = mafic.HTTPUnauthorized("invalid credentials")
        self.assertFalse((await service.skip(1)).is_success)
        self.assertIs(self.session.snapshot().current, next_entry)

        await service.check_auto_leave()
        await service.check_auto_leave()

        self.assertIs(self.session.snapshot().current, next_entry)
        self.assertEqual(self.session.snapshot().queue, (last,))
        self.assertIsNotNone(self.session.recovery_deadline)

        self.launch_error = None
        await service.check_auto_leave()
        self.assertIs(self._attempt(self.original).entry, next_entry)
        self.assertEqual(self.session.snapshot().queue, (last,))
        self.assertIsNone(self.session.recovery_deadline)

    def _music_cog(self) -> music_cog.MusicCog:
        with patch.object(
            music_cog, "create_music_components", return_value=self.components
        ):
            return music_cog.MusicCog(self.bot, self.volumes)

    async def test_leave_keeps_monitor_and_other_guild_recovery_running(self) -> None:
        monitor = self._music_cog().auto_leave_monitor
        monitor.change_interval(seconds=0)
        self.session.suspend()
        other = self.components.state.get_or_create_session(2)
        other.suspend()
        started, other_started = asyncio.Event(), asyncio.Event()
        release, retried = asyncio.Event(), asyncio.Event()
        completed: list[int] = []

        async def recover(session: MusicSession, *_args: object, **_kw: object) -> bool:
            if session is self.session:
                started.set()
                await asyncio.Future()
            if other_started.is_set():
                retried.set()
                await asyncio.Future()
            other_started.set()
            await release.wait()
            completed.append(session.guild_id)
            return False

        with patch.object(self.components.playback, "recover", side_effect=recover):
            task = monitor.start()
            try:
                async with asyncio.timeout(3):
                    await started.wait()
                    await other_started.wait()
                    result = await self.components.service.leave(self.guild)
                    self.assertTrue(result.is_success)
                    release.set()
                    await retried.wait()
                    self.assertEqual(completed, [other.guild_id])
                    self.assertTrue(monitor.is_running())
            finally:
                monitor.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_monitor_shutdown_cancels_pending_recovery(self) -> None:
        monitor = self._music_cog().auto_leave_monitor
        self.session.suspend()
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def recover(*_args: object, **_kw: object) -> None:
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        with patch.object(self.components.playback, "recover", side_effect=recover):
            task = monitor.start()
            try:
                await asyncio.wait_for(started.wait(), 3)
            finally:
                monitor.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.assertTrue(task.cancelled())
            self.assertTrue(cancelled.is_set())

    async def test_failed_expiry_allows_other_expiry_and_recovery(self) -> None:
        service = self.components.service
        state = self.components.state
        failed = state.get_or_create_session(2)
        expired = state.get_or_create_session(3)
        for session in (failed, expired):
            session.recovery_deadline = monotonic() - 1
        await self._outage()
        self.node._available = True
        self.bot.get_guild.side_effect = {1: self.guild}.get

        original_end = service.end_session

        async def end(guild_id: int) -> None:
            if guild_id == 2:
                raise RuntimeError("One guild's cleanup failed")
            await original_end(guild_id)

        with patch.object(service, "end_session", side_effect=end):
            await service.check_auto_leave()

        self.assertIs(state.get_session(2), failed)
        self.assertIsNone(state.get_session(3))
        self.assertIsNone(self.session.recovery_deadline)
        self.assertIs(self._current_player(), self.original)

    async def test_auto_leave_preserves_restarted_timer_after_another_leave_fails(
        self,
    ) -> None:
        service = self.components.service
        state = self.components.state
        guilds = {
            guild_id: MagicMock(spec=discord.Guild, id=guild_id, voice_client=None)
            for guild_id in (2, 3)
        }
        self.bot.get_guild.side_effect = {1: self.guild, **guilds}.get
        expired_at = monotonic() - settings.MUSIC_AUTO_LEAVE_TIMEOUT - 1
        for guild_id in guilds:
            session = state.get_or_create_session(guild_id)
            session.channel = MagicMock(spec=discord.VoiceChannel, members=[])
            with patch.object(state_module, "monotonic", return_value=expired_at):
                state.start_timer(guild_id, "empty")

        leaving, release = asyncio.Event(), asyncio.Event()
        original_leave = service.leave

        async def leave(guild: discord.Guild) -> None:
            if guild.id == 2:
                leaving.set()
                await release.wait()
                raise RuntimeError("One guild's leave failed")
            await original_leave(guild)

        with (
            patch.object(service, "leave", side_effect=leave) as leave_call,
            self.assertLogs("stupidbot.features.music.service", level="ERROR"),
        ):
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                tasks.create_task(service.check_auto_leave())
                await leaving.wait()
                state.cancel_timer(3)
                state.start_timer(3, "empty")
                release.set()

        leave_call.assert_awaited_once_with(guilds[2])
        self.assertTrue(state.is_timer_active(3))
        self.assertIsNotNone(state.get_session(3))

    async def _prepare_warm_outage(self) -> tuple[MusicRun, mafic.Track]:
        run = self.session.current
        if run is None:
            self.fail("Expected a current run")
        track = copy.copy(run.entry.track)
        track.source = "youtube"
        self.original.update_state(
            {"time": 1001, "position": 12500, "connected": True, "ping": 1}
        )
        await self._outage()
        await self.original.disconnect(force=True)
        return run, track

    async def test_recovery_rechecks_position_against_shorter_source(self) -> None:
        run, track = await self._prepare_warm_outage()
        self.assertEqual(run.position, 12500)
        track.length = 12500

        with patch.object(mafic.Node, "fetch_tracks", return_value=[track]):
            await self._ready(new_session=True)

        self.assertEqual(self.launches[-1], ("current", 0, False))
        self.assertEqual(self.remote["state"]["position"], 0)
        self.assertIs(self.session.current, run)

    async def test_warm_recovery_delays_seek_after_paused_launch(self) -> None:
        run, track = await self._prepare_warm_outage()
        order: list[tuple[str, int]] = []
        entered = asyncio.Event()
        real_sleep = asyncio.sleep

        async def sleep(seconds: float) -> None:
            order.append(("sleep", int(seconds * 1000)))
            if seconds:
                entered.set()
            # Yield so the controller loop and test harness keep running.
            await real_sleep(0)

        seek = MusicPlayer.seek

        async def observed_seek(player: MusicPlayer, position: int) -> None:
            self.assertTrue(entered.is_set())
            order.append(("seek", position))
            await seek(player, position)

        with (
            patch.object(recovery_module, "WARM_START_DELAY_SECONDS", 1.5),
            patch.object(asyncio, "sleep", sleep),
            patch.object(MusicPlayer, "seek", observed_seek),
            patch.object(mafic.Node, "fetch_tracks", return_value=[track]),
        ):
            await self._ready(new_session=True)
        self.assertIn(("sleep", 1500), order)
        self.assertLess(order.index(("sleep", 1500)), order.index(("seek", 12500)))
        self.assertEqual(self.launches[-1], ("current", 0, True))
        self.assertEqual(self.remote["state"]["position"], 12500)
        self.assertFalse(self.remote["paused"])
        self.assertEqual(self.remote["volume"], 37)
        self.assertIs(self.session.current, run)
        self.assertIsNone(self.session.recovery_deadline)

    async def test_warm_recovery_seek_failure_continues_from_start(self) -> None:
        run, track = await self._prepare_warm_outage()
        self.control_errors[12500, None] = mafic.HTTPBadRequest("seek rejected")
        with patch.object(mafic.Node, "fetch_tracks", return_value=[track]):
            await self._ready(new_session=True)
        replacement = self._current_player()
        self.assertEqual(self.launches[-1], ("current", 0, True))
        self.assertEqual(self.remote["state"]["position"], 0)
        self.assertFalse(self.remote["paused"])
        self.assertEqual(self.remote["volume"], 37)
        self.assertIs(self.session.current, run)
        self.assertIs(replacement.current_attempt, self._attempt(replacement))
        self.assertIsNone(self.session.recovery_deadline)

    async def test_warm_recovery_paused_seek_failure_stays_paused(self) -> None:
        service = self.components.service
        self.assertTrue((await service.pause(1)).is_success)
        run, track = await self._prepare_warm_outage()
        self.control_errors[12500, None] = mafic.HTTPBadRequest("seek rejected")
        with patch.object(mafic.Node, "fetch_tracks", return_value=[track]):
            await self._ready(new_session=True)
        self.assertEqual(self.launches[-1], ("current", 0, True))
        self.assertEqual(self.remote["state"]["position"], 0)
        self.assertTrue(self.remote["paused"])
        self.assertIs(self.session.current, run)
        self.assertIsNone(self.session.recovery_deadline)

    async def test_warm_recovery_unpause_failure_keeps_recovery_open(self) -> None:
        run, track = await self._prepare_warm_outage()
        self.control_errors[None, False] = mafic.HTTPBadRequest("unpause rejected")
        with patch.object(mafic.Node, "fetch_tracks", return_value=[track]):
            await self._ready(new_session=True)
        replacement = self._current_player()
        attempt = self._attempt(replacement)
        self.assertEqual(self.launches[-1], ("current", 0, True))
        self.assertTrue(self.remote["paused"])
        self.assertEqual(self.remote["state"]["position"], 12500)
        self.assertIs(self.session.current, run)
        self.assertIsNotNone(self.session.recovery_deadline)

        self.control_errors.clear()
        seek = MusicPlayer.seek
        observed: list[int] = []

        async def observed_seek(player: MusicPlayer, position: int) -> None:
            observed.append(position)
            await seek(player, position)

        with patch.object(MusicPlayer, "seek", observed_seek):
            await self.components.service.check_auto_leave()
        self.assertEqual(observed, [])
        self.assertIs(replacement.current_attempt, attempt)
        self.assertEqual(len(self.launches), 2)
        self.assertFalse(self.remote["paused"])
        self.assertIsNone(self.session.recovery_deadline)

    async def test_finish_can_settle_before_ack_and_preserves_successor(self) -> None:
        first = self._attempt(self.original)
        self.playback_requested.clear()
        self.release_playback.clear()
        end = self.components.playback_events._on_track_end
        starting = asyncio.create_task(end(self._end_event(self.original, first)))
        finishing: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(self.playback_requested.wait(), 2)
            second = self._attempt(self.original)
            done = asyncio.Event()

            async def finish() -> None:
                done.set()
                await end(self._end_event(self.original, second))

            finishing = asyncio.create_task(finish())
            await done.wait()
            self.assertEqual(
                [x.title for x in self.session.tracks], ["Track current", "Track next"]
            )
            self.assertIsNone(self.original.current_attempt)
        finally:
            self.release_playback.set()
            await starting
            if finishing is not None:
                await finishing
        self.assertEqual(self._attempt(self.original).entry.track.identifier, "last")
        self.assertEqual(len(self.launches), 3)

    async def test_load_failed_skips_source_even_in_repeat_track(self) -> None:
        first = self._attempt(self.original)
        self.session.set_repeat(RepeatMode.TRACK)
        event = self._end_event(self.original, first, "loadFailed")
        await self.components.playback_events._on_track_end(event)
        self.assertEqual(self._attempt(self.original).entry.track.identifier, "next")
        self.assertTrue(self.session.tracks[0].skipped)
        self.bot.dispatch.assert_any_call("music_track_exception", ANY)

    async def test_repeat_and_rotate_open_new_attempts_for_same_request(self) -> None:
        self.session.set_repeat(RepeatMode.TRACK)
        first = self._attempt(self.original)
        await self.components.playback_events._on_track_end(
            self._end_event(self.original, first)
        )
        second = self._attempt(self.original)
        self.assertIs(first.entry, second.entry)
        self.assertNotEqual(first.event_token, second.event_token)
        track = self.original.current
        if track is None:
            self.fail("Expected track to start")
        await self.components.playback_events._on_track_start(
            mafic.TrackStartEvent(player=self.original, track=track)
        )
        await self.components.service.rotate(1)
        self.assertEqual(self._attempt(self.original).entry.track.identifier, "next")
        self.assertIs(self.session.snapshot().queue[-1], first.entry)
        self.assertEqual([x.skipped for x in self.session.tracks], [False, True])

    async def test_stale_skip_does_not_touch_successor(self) -> None:
        first = self._attempt(self.original)
        await self.components.playback_events._on_track_end(
            self._end_event(self.original, first)
        )
        second = self._attempt(self.original)
        result = await self.components.service.skip(1, expected=first)
        self.assertTrue(result.is_success)
        self.assertIs(self.original.current_attempt, second)

    async def test_first_join_cannot_outlive_leave(self) -> None:
        service = self.components.service
        await service.leave(self.guild)
        entered, release = asyncio.Event(), asyncio.Event()

        async def connect(**kwargs: object) -> MusicPlayer:
            entered.set()
            await release.wait()
            return await self._connect_voice(**kwargs)

        with patch.object(self.channel, "connect", side_effect=connect):
            play = asyncio.create_task(
                service.play(self.guild, self.channel, "lookup", 42, 20)
            )
            await asyncio.wait_for(entered.wait(), 2)
            leave = asyncio.create_task(service.leave(self.guild))
            try:
                await asyncio.sleep(0)
                self.assertIsNone(self.components.state.get_session(1))
                self.assertFalse(leave.done())
            finally:
                release.set()
                await asyncio.gather(play, leave)
        self.assertFalse(play.result().is_success)
        self.assertTrue(leave.result().is_success)
        self.assertIsNone(self.guild.voice_client)

    async def test_delayed_search_cannot_enqueue_in_replacement_session(self) -> None:
        await self._assert_delayed_search_rejected("replacement")

    async def test_delayed_search_cannot_enqueue_on_detached_player(self) -> None:
        await self._assert_delayed_search_rejected("detached")

    async def test_leave_closes_admission_before_controller_cleanup(self) -> None:
        await self._assert_delayed_search_rejected("leave_pending")

    async def test_play_rechecks_voice_access_at_insertion(self) -> None:
        await self._assert_delayed_search_rejected("moved")

    async def _assert_delayed_search_rejected(self, change: str) -> None:
        service = self.components.service
        entered, release = asyncio.Event(), asyncio.Event()
        destroying, destroyed = asyncio.Event(), asyncio.Event()
        close: asyncio.Task[object] | None = None

        async def lookup(_query: str) -> list[mafic.Track]:
            entered.set()
            await release.wait()
            return [make_track("late")]

        async def destroy(*_args: object, **_kwargs: object) -> None:
            destroying.set()
            await destroyed.wait()

        with patch.object(self.original, "fetch_tracks", side_effect=lookup):
            task = asyncio.create_task(
                service.play(self.guild, self.channel, "lookup", 42, 20)
            )
            await asyncio.wait_for(entered.wait(), 2)
            try:
                if change == "replacement":
                    await service.leave(self.guild)
                    self.assertTrue(
                        (await service.join(self.guild, self.channel))[0].status.value
                        == "SUCCESS"
                    )
                    self.assertIsNot(self._session(), self.session)
                elif change == "detached":
                    await self.original.disconnect(force=True)
                elif change == "moved":
                    self.member.voice.channel = MagicMock(id=99)
                else:
                    with patch.object(
                        self.components.controllers,
                        "destroy_for_guild",
                        side_effect=destroy,
                    ):
                        close = asyncio.create_task(service.leave(self.guild))
                        await asyncio.wait_for(destroying.wait(), 2)
                        release.set()
                        await task
                release.set()
                result = await task
                self.assertEqual(result.reason, MusicResultReason.PLAYER_CHANGED)
                self.assertEqual(self.session.channel_usage, {20: 1})
                self.assertEqual(len(self.launches), 1)
            finally:
                release.set()
                destroyed.set()
                await task
                if close is not None:
                    await close

    async def test_failed_search_does_not_mutate_current_player_or_session(
        self,
    ) -> None:
        snapshot = self.session.snapshot()
        with patch.object(self.original, "fetch_tracks", side_effect=TimeoutError):
            result = await self.components.service.play(
                self.guild, self.channel, "lookup", 42, 20
            )
        self.assertEqual(result.reason, MusicErrorCode.MUSIC_NODE_UNAVAILABLE)
        self.assertEqual(self.session.snapshot(), snapshot)
        self.assertEqual(self.session.channel_usage, {20: 1})
        self.assertIs(self._current_player(), self.original)
        self.assertIsNone(self.session.recovery_deadline)

    async def test_launch_error_returns_acceptance_and_retains_requests(self) -> None:
        service = self.components.service
        await service.stop(1)
        self.launch_error = TimeoutError()
        result = await service.play(
            self.guild, self.channel, "playlist", 42, 20, placement="next"
        )
        self.assertTrue(result.is_success)
        data = result.data
        if data is None or isinstance(data, tuple):
            self.fail("expected acceptance details")
        self.assertTrue(data.get("launch_interrupted"))
        self.assertEqual(data["placement"], "next")
        self.assertEqual(data["undo_entries"], self.session.snapshot().queue)
        self.assertEqual(self.session.channel_usage, {20: 2})
        self.assertIsNotNone(self.session.current)

    async def test_playlist_next_keeps_its_order_and_does_not_replace_current(
        self,
    ) -> None:
        service = self.components.service
        attempt = self._attempt(self.original)
        old_waiting = self.session.snapshot().queue
        tracks = [make_track("front"), make_track("second")]
        with patch.object(
            self.original, "fetch_tracks", return_value=make_playlist("front", tracks)
        ):
            result = await service.play(
                self.guild, self.channel, "lookup", 42, 20, placement="next"
            )
        self.assertTrue(result.is_success)
        data = result.data
        if data is None or isinstance(data, tuple):
            self.fail("Expected playlist acceptance")
        waiting = self.session.snapshot().queue
        self.assertEqual(waiting[:2], data["undo_entries"])
        self.assertEqual([entry.track for entry in waiting[:2]], tracks)
        self.assertEqual(waiting[2:], old_waiting)
        self.assertIs(self.original.current_attempt, attempt)

    async def test_cancellation_after_admission_keeps_current_and_waiting(self) -> None:
        service = self.components.service
        await service.stop(1)
        self.playback_requested.clear()
        self.release_playback.clear()
        task = asyncio.create_task(
            service.play(self.guild, self.channel, "lookup", 42, 20)
        )
        try:
            await asyncio.wait_for(self.playback_requested.wait(), 2)
            task.cancel()
            await asyncio.wait_for(self.playback_cancelled.wait(), 2)
        finally:
            self.release_playback.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        snapshot = self.session.snapshot()
        self.assertIsNotNone(snapshot.current)
        self.assertEqual(len(snapshot.queue), 2)
        self.assertEqual(self.session.channel_usage, {20: 2})
        self.assertIsNotNone(self.session.recovery_deadline)

    async def test_history_does_not_change_after_terminal_leave(self) -> None:
        first = self._attempt(self.original)
        await self.components.service.leave(self.guild)
        await self.components.playback_events._on_track_end(
            self._end_event(self.original, first)
        )
        self.assertEqual(
            [(t.title, t.skipped) for t in self.session.tracks],
            [("Track current", True)],
        )
        self.bot.dispatch.assert_any_call("music_session_end", 1, self.session, 20)

    async def test_exception_and_correlated_load_failure_notify_only_once(self) -> None:
        first = self._attempt(self.original)
        end = self._end_event(self.original, first, "loadFailed")
        exception = MagicMock(
            player=self.original,
            track=end.track,
            exception={"message": "source refused", "severity": "common"},
        )
        handler = self.components.playback_events
        await handler._on_track_exception(exception)
        await handler._on_track_exception(exception)
        await handler._on_track_end(end)
        notifications = [
            call
            for call in self.bot.dispatch.call_args_list
            if call.args[0] == "music_track_exception"
        ]
        self.assertEqual(len(notifications), 1)
        self.assertEqual(self._attempt(self.original).entry.track.identifier, "next")

    async def test_leave_drains_recovery_join_and_prevents_reopening(self) -> None:
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        await self._outage()
        await self.original.disconnect(force=True)

        async def connect(**_kwargs: object) -> None:
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        with patch.object(self.channel, "connect", side_effect=connect):
            recovering = asyncio.create_task(self._ready(new_session=True))
            await asyncio.wait_for(entered.wait(), 2)
            try:
                self.assertTrue(
                    (await self.components.service.leave(self.guild)).is_success
                )
                self.assertTrue(cancelled.is_set())
            finally:
                await asyncio.gather(recovering, return_exceptions=True)
        self.assertIsNone(self.components.state.get_session(1))
        self.assertIsNone(self.guild.voice_client)

    async def test_ready_rebuilds_mismatched_run_and_ignores_late_end(self) -> None:
        attempt = self._attempt(self.original)
        snapshot = self.session.snapshot()
        await self._outage()
        self.remote["track"] = None
        await self._ready()

        player = self._current_player()
        self.assertIsNot(player, self.original)
        self.assertIsNone(self.session.recovery_deadline)
        self.assertEqual(self.session.snapshot(), snapshot)
        replacement = self._attempt(player)
        self.assertNotEqual(replacement.event_token, attempt.event_token)

        await self.components.playback_events._on_track_end(
            self._end_event(self.original, attempt)
        )
        self.assertIs(player.current_attempt, replacement)
        self.assertEqual(self.session.snapshot(), snapshot)
        self.assertEqual(self.session.tracks, [])
        self.assertEqual(self.channel.connect.await_count, 2)

    async def test_voice_close_4006_recovers_missing_player(self) -> None:
        snapshot = self.session.snapshot()
        with patch.object(
            mafic.Node, "fetch_player", side_effect=mafic.HTTPNotFound("missing")
        ):
            await self.components.voice_lifecycle._on_websocket_closed(
                mafic.WebSocketClosedEvent(
                    player=self.original,
                    payload={
                        "op": "event",
                        "type": "WebSocketClosedEvent",
                        "guildId": "1",
                        "code": 4006,
                        "reason": "Session no longer valid",
                        "byRemote": True,
                    },
                )
            )
        self.assertIsNot(self._current_player(), self.original)
        self.assertEqual(self.session.snapshot(), snapshot)
        self.assertIsNone(self.session.recovery_deadline)

    async def test_gateway_kick_during_node_outage_ends_session(self) -> None:
        await self._outage()
        self.original.gateway_disconnected = True
        await self.components.voice_lifecycle._cleanup_after_disconnect(
            1, player=self.original
        )
        self.assertIsNone(self.components.state.get_session(1))
        self.bot.dispatch.assert_any_call("music_session_end", 1, self.session, 20)
