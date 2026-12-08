import asyncio
import json
import unittest
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from typing import TYPE_CHECKING, override
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands
from discord.gateway import DiscordWebSocket

from stupidbot import settings as config
from stupidbot.app.bot import StupidBot
from stupidbot.app.cog_loader import CogLoader
from stupidbot.common.json import JsonObject
from stupidbot.features.voice.discord.collector_cog import (
    VoiceCollectorCog,
    _cached_state,
    normalize_voice_state,
)
from stupidbot.features.voice.facts import (
    GapReason,
    ObservationGap,
    VoiceCheckpoint,
    VoiceJournalRecord,
    VoiceLifecycle,
    VoiceObservation,
    VoiceSnapshot,
)
from stupidbot.features.voice.journal import VoiceJournal
from stupidbot.features.voice.metrics.presence import presence
from stupidbot.features.voice.metrics.xp import VoiceXpPolicy
from stupidbot.features.voice.repository import VoiceRepository
from stupidbot.features.voice.runtime import VoiceAnalytics
from stupidbot.features.voice.scope import TimeRange, VoiceScope, observation_ranges
from stupidbot.features.voice.timeline import VoiceReplayState
from tests.async_clock import simulated_time
from tests.features.voice.fixtures import START, at, raw_records
from tests.storage.fixtures import temporary_database

if TYPE_CHECKING:
    from discord.types.guild import Guild as GuildPayload


class Clock:
    seconds: float = 0

    def monotonic(self) -> float:
        return self.seconds

    def now(self) -> datetime:
        return at(self.seconds)


def gateway_user(user_id: str) -> JsonObject:
    return {
        "id": user_id,
        "username": "voice-fixture",
        "discriminator": "0",
        "avatar": None,
    }


def gateway_state(channel: str | None = "10", *, bot: bool = False) -> JsonObject:
    return {
        "guild_id": "1",
        "user_id": "123",
        "channel_id": channel,
        "member": {"user": {"id": "123", "bot": bot}},
        "self_mute": False,
        "self_deaf": False,
        "mute": False,
        "deaf": False,
        "self_stream": False,
        "self_video": False,
        "suppress": False,
        "request_to_speak_timestamp": at(0).isoformat(),
        "session_id": "voice-session",
    }


class TestGatewayReconnect(unittest.IsolatedAsyncioTestCase):
    async def test_identify_and_resume_reconstruct_short_disconnects(self) -> None:
        self.enterContext(patch.object(config, "VOICE_PROBE_ENABLED", True))
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        clock = Clock()
        bot = commands.Bot(
            command_prefix="!",
            intents=discord.Intents.default(),
            guild_ready_timeout=0,
            enable_debug_events=True,
        )
        async with bot:
            collector = VoiceCollectorCog(
                bot,
                journal=VoiceJournal(analytics),
                now=clock.now,
                monotonic=clock.monotonic,
            )
            await bot.add_cog(collector)
            first = await self._gateway(bot)
            await self._identify(bot, first, "first", "10")
            clock.seconds = 60
            bot.dispatch("disconnect")
            await self._dispatch_barrier()
            second = await self._gateway(bot)
            clock.seconds = 360
            await self._identify(bot, second, "second", "20")

            clock.seconds = 420
            bot.dispatch("disconnect")
            await self._dispatch_barrier()
            # A successful Resume sends no fresh roster. Its first cache
            # snapshot reproduces the roster the disconnect left behind, so both
            # short windows are reconstructed without any marker record.
            resumed = await self._gateway(bot, resume=True)
            clock.seconds = 480
            await resumed.received_message(self._frame("RESUMED", {}, 3))
            await self._dispatch_barrier()
            clock.seconds = 540
            await bot.remove_cog(collector.qualified_name)

        history = await store.history()
        self.assertFalse(
            [
                record.fact
                for record in raw_records(history)
                if isinstance(record.fact, ObservationGap)
                and record.fact.ended_at is not None
            ]
        )
        timeline = (await analytics.snapshot(1)).timeline
        self.assertEqual(timeline, VoiceReplayState(history.batches).snapshot(1))
        self.assertEqual(
            [(gap.started_at, gap.ended_at) for gap in timeline.inferred_coverage],
            [(at(60), at(360)), (at(420), at(480))],
        )
        self.assertEqual(
            observation_ranges(timeline, 1),
            (
                TimeRange(at(0), at(60)),
                TimeRange(at(360), at(420)),
                TimeRange(at(480), at(540)),
            ),
        )
        self.assertEqual(presence(timeline, 123, VoiceScope(1, 10)).total_seconds, 210)
        self.assertEqual(presence(timeline, 123, VoiceScope(1, 20)).total_seconds, 330)
        self.assertEqual(VoiceXpPolicy().calculate(timeline, 123), Fraction(45))

    async def test_replayed_update_before_resumed_leaves_gap_unknown(self) -> None:
        self.enterContext(patch.object(config, "VOICE_PROBE_ENABLED", True))
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        clock = Clock()
        bot = commands.Bot(
            command_prefix="!",
            intents=discord.Intents.default(),
            guild_ready_timeout=0,
            enable_debug_events=True,
        )
        async with bot:
            collector = VoiceCollectorCog(
                bot,
                journal=VoiceJournal(analytics),
                now=clock.now,
                monotonic=clock.monotonic,
            )
            await bot.add_cog(collector)
            gateway = await self._gateway(bot)
            await self._identify(bot, gateway, "first", "10", "20")
            clock.seconds = 60
            bot.dispatch("disconnect")
            await self._dispatch_barrier()
            resumed = await self._gateway(bot, resume=True)
            clock.seconds = 120
            await resumed.received_message(
                self._frame("VOICE_STATE_UPDATE", gateway_state("20"), 3)
            )
            await self._dispatch_barrier()
            clock.seconds = 180
            await resumed.received_message(self._frame("RESUMED", {}, 4))
            await self._dispatch_barrier()
            clock.seconds = 240
            await bot.remove_cog(collector.qualified_name)

        timeline = (await analytics.snapshot(1)).timeline
        self.assertEqual(timeline.inferred_coverage, ())
        self.assertEqual(
            observation_ranges(timeline, 1),
            (TimeRange(at(0), at(60)), TimeRange(at(180), at(240))),
        )
        self.assertEqual(presence(timeline, 123, VoiceScope(1, 10)).total_seconds, 60)
        self.assertEqual(presence(timeline, 123, VoiceScope(1, 20)).total_seconds, 60)
        self.assertEqual(VoiceXpPolicy().calculate(timeline, 123), Fraction(10))

    async def test_buffered_guild_create_before_resumed_keeps_gap_unknown(
        self,
    ) -> None:
        self.enterContext(patch.object(config, "VOICE_PROBE_ENABLED", True))
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        clock = Clock()
        bot = commands.Bot(
            command_prefix="!",
            intents=discord.Intents.default(),
            guild_ready_timeout=0,
            enable_debug_events=True,
        )
        async with bot:
            collector = VoiceCollectorCog(
                bot,
                journal=VoiceJournal(analytics),
                now=clock.now,
                monotonic=clock.monotonic,
            )
            await bot.add_cog(collector)
            gateway = await self._gateway(bot)
            await self._identify(bot, gateway, "first", "10", "20", "30")
            clock.seconds = 60
            bot.dispatch("disconnect")
            await self._dispatch_barrier()
            resumed = await self._gateway(bot, resume=True)
            # Discord replays a missed guild-availability event before RESUMED.
            # Its roster is the state when Discord produced the frame, not a
            # coherent observation at receipt, so it cannot close the outage.
            clock.seconds = 120
            await resumed.received_message(
                self._guild_create_frame("20", 3, "10", "30")
            )
            await self._dispatch_barrier()
            clock.seconds = 180
            await resumed.received_message(
                self._frame("VOICE_STATE_UPDATE", gateway_state("30"), 4)
            )
            await self._dispatch_barrier()
            clock.seconds = 240
            await resumed.received_message(self._frame("RESUMED", {}, 5))
            await self._dispatch_barrier()
            clock.seconds = 300
            await bot.remove_cog(collector.qualified_name)

        timeline = (await analytics.snapshot(1)).timeline
        self.assertEqual(timeline.inferred_coverage, ())
        self.assertEqual(
            observation_ranges(timeline, 1),
            (TimeRange(at(0), at(60)), TimeRange(at(240), at(300))),
        )
        self.assertEqual(presence(timeline, 123, VoiceScope(1, 10)).total_seconds, 60)
        self.assertEqual(presence(timeline, 123, VoiceScope(1, 30)).total_seconds, 60)

    async def test_rejected_resume_records_one_disconnect_and_estimates_outage(
        self,
    ) -> None:
        self.enterContext(patch.object(config, "VOICE_PROBE_ENABLED", True))
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        clock = Clock()
        bot = commands.Bot(
            command_prefix="!",
            intents=discord.Intents.default(),
            guild_ready_timeout=0,
            enable_debug_events=True,
        )
        async with bot:
            collector = VoiceCollectorCog(
                bot,
                journal=VoiceJournal(analytics),
                now=clock.now,
                monotonic=clock.monotonic,
            )
            await bot.add_cog(collector)
            gateway = await self._gateway(bot)
            await self._identify(bot, gateway, "first", "10")
            clock.seconds = 60
            bot.dispatch("disconnect")
            await self._dispatch_barrier()
            # INVALIDATE_SESSION(false) makes discord.py dispatch disconnect a
            # second time before identifying a new session.
            clock.seconds = 70
            bot.dispatch("disconnect")
            await self._dispatch_barrier()
            clock.seconds = 120
            second = await self._gateway(bot)
            await self._identify(bot, second, "second", "20")
            clock.seconds = 240
            await bot.remove_cog(collector.qualified_name)

        history = await store.history()
        disconnects = [
            record
            for record in raw_records(history)
            if isinstance(record.fact, ObservationGap)
            and record.fact.reason is GapReason.GATEWAY_DISCONNECT
        ]
        self.assertEqual([record.observed_at for record in disconnects], [at(60)])
        timeline = (await analytics.snapshot(1)).timeline
        self.assertEqual(
            [(gap.started_at, gap.ended_at) for gap in timeline.inferred_coverage],
            [(at(60), at(120))],
        )
        self.assertEqual(presence(timeline, 123, VoiceScope(1, 10)).total_seconds, 90)
        self.assertEqual(presence(timeline, 123, VoiceScope(1, 20)).total_seconds, 150)

    async def test_periodic_reconciliation_updates_cached_afk(self) -> None:
        self.enterContext(patch.object(config, "VOICE_PROBE_ENABLED", True))
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        clock = Clock()
        bot = commands.Bot(
            command_prefix="!",
            intents=discord.Intents.default(),
            guild_ready_timeout=0,
            enable_debug_events=True,
        )
        async with bot:
            collector = VoiceCollectorCog(
                bot,
                journal=VoiceJournal(analytics),
                now=clock.now,
                monotonic=clock.monotonic,
            )
            await bot.add_cog(collector)
            gateway = await self._gateway(bot)
            await self._identify(bot, gateway, "first", "10")
            # The administrator makes the only room the AFK room. Discord sends
            # no voice state update, so only the guild cache changes.
            clock.seconds = 60
            await gateway.received_message(
                self._frame("GUILD_UPDATE", {"id": "1", "afk_channel_id": "10"}, 3)
            )
            await self._dispatch_barrier()
            for second in range(120, 1201, 60):
                clock.seconds = second
                collector._heartbeat_once()
            await bot.remove_cog(collector.qualified_name)

        history = await store.history()
        periodic = [
            record.fact
            for record in raw_records(history)
            if isinstance(record.fact, VoiceSnapshot) and record.observed_at == at(900)
        ]
        self.assertEqual(len(periodic), 1)
        timeline = (await analytics.snapshot(1)).timeline
        self.assertEqual(timeline, VoiceReplayState(history.batches).snapshot(1))
        self.assertEqual(
            {
                state.afk
                for room in timeline.rooms
                if room.ended_at > at(900)
                for state in room.states
            },
            {True},
        )
        self.assertEqual(
            VoiceXpPolicy().calculate(
                timeline, 123, VoiceScope(1, time_range=TimeRange(at(900), at(1200)))
            ),
            0,
        )

    @staticmethod
    async def _gateway(bot: commands.Bot, *, resume: bool = False) -> DiscordWebSocket:
        with (
            patch.object(bot.http, "ws_connect", AsyncMock(return_value=MagicMock())),
            patch.object(DiscordWebSocket, "poll_event", AsyncMock()),
            patch.object(DiscordWebSocket, "identify", AsyncMock()),
            patch.object(DiscordWebSocket, "resume", AsyncMock()),
        ):
            return await DiscordWebSocket.from_client(bot, resume=resume)

    async def _identify(
        self,
        bot: commands.Bot,
        gateway: DiscordWebSocket,
        session: str,
        channel: str,
        *extra_channels: str,
    ) -> None:
        await gateway.received_message(
            self._frame(
                "READY",
                {
                    "session_id": session,
                    "resume_gateway_url": "wss://gateway.discord.gg",
                    "guilds": [{"id": "1", "unavailable": True}],
                    "user": gateway_user("99"),
                },
                1,
            )
        )
        await gateway.received_message(
            self._guild_create_frame(channel, 2, *extra_channels)
        )
        await bot.wait_for("ready", timeout=3)
        await self._dispatch_barrier()

    @staticmethod
    def _guild_create_frame(channel: str, sequence: int, *extra_channels: str) -> str:
        voice = gateway_state(channel)
        del voice[
            "member"
        ]  # GUILD_CREATE sends partial voice states and a member list.
        return TestGatewayReconnect._frame(
            "GUILD_CREATE",
            {
                "id": "1",
                "unavailable": False,
                "afk_channel_id": None,
                "voice_states": [voice],
                "channels": [
                    {
                        "id": known,
                        "type": 2,
                        "name": f"Room {known}",
                        "position": 0,
                        "bitrate": 64000,
                        "user_limit": 0,
                    }
                    for known in (channel, *extra_channels)
                ],
                "members": [{"user": gateway_user("123"), "roles": [], "flags": 0}],
            },
            sequence,
        )

    @staticmethod
    def _frame(event: str, data: JsonObject, sequence: int) -> str:
        return json.dumps({"op": 0, "s": sequence, "t": event, "d": data})

    @staticmethod
    async def _dispatch_barrier() -> None:
        loop = asyncio.get_running_loop()
        drained = loop.create_future()
        loop.call_soon(drained.set_result, None)
        await drained


class TestNormalization(unittest.TestCase):
    def test_unresolved_raw_ids_and_timestamp_survive_without_discord_objects(
        self,
    ) -> None:
        payload = gateway_state()
        payload.pop("member")
        state = normalize_voice_state(payload)
        self.assertEqual((state.user_id, state.channel_id), (123, 10))
        self.assertIsNone(state.is_bot)
        self.assertEqual(state.requested_to_speak_at, at(0))
        self.assertEqual(state.session_id, "voice-session")

    def test_human_and_bot_use_identical_flags_model(self) -> None:
        for is_bot in (False, True):
            state = normalize_voice_state(gateway_state(bot=is_bot))
            self.assertIs(state.is_bot, is_bot)
            self.assertIs(state.self_mute, False)
            self.assertIs(state.self_video, False)

    def test_raw_raised_hand_distinguishes_timestamp_null_and_absence(self) -> None:
        payload = gateway_state()
        self.assertIs(normalize_voice_state(payload).requested_to_speak, True)
        payload["request_to_speak_timestamp"] = None
        self.assertIs(normalize_voice_state(payload).requested_to_speak, False)
        payload.pop("request_to_speak_timestamp")
        state = normalize_voice_state(payload)
        self.assertIsNone(state.requested_to_speak)
        self.assertIsNone(state.requested_to_speak_at)

    def test_unknown_afk_channel_preserves_unknown_knowledge(self) -> None:
        self.assertIsNone(normalize_voice_state(gateway_state()).afk)

    def test_invalid_raised_hand_values_are_rejected(self) -> None:
        for value in (123, False, "not-a-timestamp", "2026-01-01T00:00:00"):
            with self.subTest(value=value):
                payload = gateway_state()
                payload["request_to_speak_timestamp"] = value
                with self.assertRaises(ValueError):
                    normalize_voice_state(payload)

    def test_cached_raised_hand_distinguishes_null_and_timestamp(self) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.get_member.return_value = None
        state = discord.VoiceState(
            data={
                "user_id": "123",
                "session_id": "session",
                "deaf": False,
                "mute": False,
                "self_deaf": False,
                "self_mute": False,
                "self_video": False,
                "suppress": False,
            }
        )
        instant = datetime(2026, 11, 1, 6, 15, tzinfo=UTC)
        for timestamp, expected in (
            (None, None),
            ("2026-11-01T01:15:00-05:00", instant),
        ):
            with self.subTest(timestamp=timestamp):
                state.requested_to_speak_at = discord.utils.parse_time(timestamp)
                observed = _cached_state(guild, 123, state)
                self.assertIs(observed.requested_to_speak, timestamp is not None)
                self.assertEqual(observed.requested_to_speak_at, expected)


class TestHeartbeatSchedule(unittest.IsolatedAsyncioTestCase):
    async def test_fold_is_continuous_but_wall_rollback_produces_a_gap(self) -> None:
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        journal = VoiceJournal(analytics)
        guild = MagicMock(spec=discord.Guild, id=1, unavailable=False)
        guild._voice_states = {}
        bot = MagicMock(spec=commands.Bot, guilds=[guild])
        bot.is_ready.return_value = True
        start = datetime(2026, 11, 1, 5, 59, 59, tzinfo=UTC)
        zone = ZoneInfo("America/New_York")
        with (
            simulated_time() as clock,
            patch.object(config, "VOICE_PROBE_ENABLED", True),
        ):

            def sample() -> datetime:
                # The first heartbeat crosses a zone transition. The one after
                # it sees a separate two-minute rollback of the wall clock.
                interval = config.VOICE_PROBE_HEARTBEAT_SECONDS
                rollback = 180 if clock.elapsed >= interval * 2 else 0
                return (start + timedelta(seconds=clock.elapsed - rollback)).astimezone(
                    zone
                )

            cog = VoiceCollectorCog(
                bot, journal=journal, now=sample, monotonic=lambda: clock.elapsed
            )
            await cog.cog_load()
            try:
                await clock.advance(0)
                await clock.advance(config.VOICE_PROBE_HEARTBEAT_SECONDS)
                await clock.advance(config.VOICE_PROBE_HEARTBEAT_SECONDS)
            finally:
                await cog.cog_unload()

        interval = config.VOICE_PROBE_HEARTBEAT_SECONDS
        self.assertEqual(
            [
                row.fact
                for row in await store.read_all(None)
                if isinstance(row.fact, ObservationGap)
            ],
            [
                ObservationGap(
                    start + timedelta(seconds=interval * 2 - 180),
                    None,
                    GapReason.CLOCK_DISCONTINUITY,
                    known_bounds=False,
                )
            ],
        )

    async def test_suspend_records_one_gap_and_resumes_at_normal_cadence(self) -> None:
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        journal = VoiceJournal(analytics)
        guild = MagicMock(spec=discord.Guild, id=1, unavailable=False)
        guild._voice_states = {}
        bot = MagicMock(spec=commands.Bot, guilds=[guild])
        bot.is_ready.return_value = True
        pause = 12 * 60 * 60 + 1
        interval = config.VOICE_PROBE_HEARTBEAT_SECONDS

        with (
            simulated_time() as clock,
            patch.object(config, "VOICE_PROBE_ENABLED", True),
        ):
            cog = VoiceCollectorCog(
                bot,
                journal=journal,
                now=lambda: at(clock.elapsed),
                monotonic=lambda: clock.elapsed,
            )
            await cog.cog_load()
            try:
                await clock.advance(0)
                await clock.advance(pause)
                await clock.advance(interval - 5)
                await clock.advance(10)
            finally:
                await cog.cog_unload()

        resumed = [
            (record.observed_at, record.fact)
            for record in raw_records(await store.history())
            if record.observed_at >= at(pause)
            and not isinstance(record.fact, VoiceLifecycle)
        ]
        self.assertEqual(
            resumed,
            [
                (
                    at(pause),
                    ObservationGap(
                        at(0), None, GapReason.CLOCK_DISCONTINUITY, known_bounds=False
                    ),
                ),
                (at(pause), VoiceCheckpoint()),
                (at(pause), VoiceSnapshot(())),
                (at(pause + interval + 5), VoiceCheckpoint()),
            ],
        )


class TestCollector(unittest.IsolatedAsyncioTestCase):
    async def test_unrelated_gateway_event_does_not_validate_payload(self) -> None:
        with patch(
            "stupidbot.features.voice.discord.collector_cog.is_json_object",
            side_effect=AssertionError("Unrelated payload traversal"),
        ):
            await self.cog.on_socket_raw_receive(
                json.dumps({"t": "MESSAGE_CREATE", "d": {"nested": [1, 2, 3]}})
            )

    @override
    async def asyncSetUp(self) -> None:
        self.enterContext(patch.object(config, "VOICE_PROBE_ENABLED", True))
        database_path, _ = await temporary_database(self)
        self.bot = StupidBot(database_path=database_path)
        await self.bot.__aenter__()
        self.store = VoiceRepository(self.bot._database)
        self.journal = VoiceJournal(self.bot.voice_analytics)
        self.clock = Clock()
        self.cog = VoiceCollectorCog(
            self.bot,
            journal=self.journal,
            now=self.clock.now,
            monotonic=self.clock.monotonic,
        )
        await self.cog.cog_load()

    @override
    async def asyncTearDown(self) -> None:
        await self.cog.cog_unload()
        await self.bot.close()

    async def records(self) -> tuple[VoiceJournalRecord, ...]:
        await self.cog.cog_unload()
        return (
            *await self.store.read_all(1, START.date()),
            *await self.store.read_all(None, START.date()),
        )

    async def send_state(self, payload: JsonObject) -> None:
        await self.cog.on_socket_raw_receive(
            json.dumps({"t": "VOICE_STATE_UPDATE", "d": payload})
        )

    async def test_unrepresentable_raw_instant_is_recorded_as_a_gap(self) -> None:
        payload = gateway_state()
        payload["request_to_speak_timestamp"] = "0001-01-01T00:00:00+01:00"
        with self.assertLogs("stupidbot.features.voice.discord.collector_cog"):
            await self.send_state(payload)
        records = await self.records()
        self.assertFalse(any(isinstance(row.fact, VoiceObservation) for row in records))
        self.assertEqual(
            [row.fact for row in records if isinstance(row.fact, ObservationGap)],
            [ObservationGap(at(0), None, GapReason.UNKNOWN)],
        )

    async def test_raw_roster_before_ready_is_journaled_without_coverage(self) -> None:
        await self.cog.on_socket_raw_receive(
            json.dumps(
                {
                    "t": "GUILD_CREATE",
                    "d": {"id": "1", "voice_states": [gateway_state()]},
                }
            )
        )
        self.clock.seconds = 60
        await self.cog.on_ready()
        records = await self.records()
        snapshots = [
            record.fact for record in records if isinstance(record.fact, VoiceSnapshot)
        ]
        self.assertEqual([snapshot.authoritative for snapshot in snapshots], [False])
        self.assertEqual(
            [(state.user_id, state.channel_id) for state in snapshots[0].states],
            [(123, 10)],
        )
        timeline = VoiceReplayState((await self.store.history()).batches).snapshot(1)
        self.assertEqual(presence(timeline, 123).total_seconds, 0)

    async def test_join_move_flags_leave_are_raw_observations(self) -> None:
        payload = gateway_state()
        await self.send_state(payload)
        self.clock.seconds = 10
        payload["channel_id"] = "20"
        await self.send_state(payload)
        self.clock.seconds = 20
        payload.update(
            self_mute=True, self_deaf=True, self_stream=True, self_video=True
        )
        await self.send_state(payload)
        self.clock.seconds = 30
        payload["channel_id"] = None
        await self.send_state(payload)
        observations = [
            r.fact.state
            for r in await self.records()
            if isinstance(r.fact, VoiceObservation)
        ]
        self.assertEqual([s.channel_id for s in observations], [10, 20, 20, None])
        self.assertTrue(observations[2].self_stream)
        self.assertTrue(observations[2].self_video)
        self.assertTrue(observations[2].self_deaf)
        self.assertTrue(observations[2].self_mute)
        self.assertEqual(observations[2].session_id, "voice-session")

    async def test_cache_snapshot_keeps_unknown_member_and_full_state(self) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 1
        guild.get_member.return_value = None
        guild.afk_channel = None
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id = 10
        state = MagicMock(spec=discord.VoiceState)
        state.channel = channel
        state.self_mute = state.self_deaf = state.self_stream = state.self_video = True
        state.mute = state.deaf = state.suppress = False
        state.requested_to_speak_at = at(5)
        state.session_id = "known-session"
        guild._voice_states = {123: state}
        self.cog._snapshot_guild(guild)
        snapshots = [
            r.fact for r in await self.records() if isinstance(r.fact, VoiceSnapshot)
        ]
        self.assertTrue(snapshots[0].authoritative)
        observed = snapshots[0].states[0]
        self.assertEqual(observed.user_id, 123)
        self.assertIsNone(observed.is_bot)
        self.assertEqual(observed.requested_to_speak_at, at(5))
        self.assertEqual(observed.session_id, "known-session")
        self.assertTrue(observed.self_mute)

    async def test_unresolved_cache_channel_is_explicitly_non_authoritative(
        self,
    ) -> None:
        # Exercise the installed discord.py cache, including its unresolved
        # channel/member behavior, rather than assigning a fabricated cache.
        payload: GuildPayload = {
            "id": "1",
            "name": "Voice contract",
            "icon": None,
            "splash": None,
            "discovery_splash": None,
            "emojis": [],
            "stickers": [],
            "features": [],
            "description": None,
            "incidents_data": None,
            "owner_id": "99",
            "region": "",
            "afk_channel_id": None,
            "afk_timeout": 300,
            "verification_level": 0,
            "default_message_notifications": 0,
            "explicit_content_filter": 0,
            "roles": [],
            "mfa_level": 0,
            "nsfw_level": 0,
            "application_id": None,
            "system_channel_id": None,
            "system_channel_flags": 0,
            "rules_channel_id": None,
            "vanity_url_code": None,
            "banner": None,
            "premium_tier": 0,
            "preferred_locale": "en-US",
            "public_updates_channel_id": None,
            "stage_instances": [],
            "guild_scheduled_events": [],
            "voice_states": [
                {
                    "user_id": "123",
                    "channel_id": "999",
                    "session_id": "session",
                    "deaf": False,
                    "mute": False,
                    "self_deaf": False,
                    "self_mute": False,
                    "self_video": False,
                    "suppress": False,
                }
            ],
        }
        guild = discord.Guild(data=payload, state=MagicMock())
        self.assertIsNone(guild.get_member(123))
        self.assertIsNone(guild.get_channel(999))
        self.cog._snapshot_guild(guild)
        snapshots = [
            r.fact for r in await self.records() if isinstance(r.fact, VoiceSnapshot)
        ]
        self.assertFalse(snapshots[0].authoritative)
        self.assertFalse(snapshots[0].states[0].channel_known)
        self.assertEqual(snapshots[0].states[0].user_id, 123)

    async def test_offline_heartbeat_does_not_snapshot_or_confirm_cache(self) -> None:
        await self.cog.on_ready()
        self.clock.seconds = 10
        await self.cog.on_disconnect()
        self.clock.seconds = 60
        self.cog._heartbeat_once()
        records = await self.records()
        self.assertTrue(
            any(
                isinstance(r.fact, ObservationGap)
                and r.fact.reason == GapReason.GATEWAY_DISCONNECT
                for r in records
            )
        )
        self.assertFalse(
            any(
                isinstance(r.fact, (VoiceSnapshot, VoiceCheckpoint))
                and r.observed_at > at(10)
                for r in records
            )
        )

    async def test_clock_jump_writes_explicit_gap(self) -> None:
        await self.cog.on_ready()
        self.clock.seconds = 600
        self.cog._heartbeat_once()
        gaps = [
            r.fact for r in await self.records() if isinstance(r.fact, ObservationGap)
        ]
        self.assertEqual(gaps[0].reason, GapReason.CLOCK_DISCONTINUITY)
        self.assertEqual(gaps[0].started_at, at(0))

    async def test_unrelated_gateway_data_is_never_journaled(self) -> None:
        before = self.journal.counts.received
        await self.cog.on_socket_raw_receive(
            json.dumps({"t": "MESSAGE_CREATE", "d": {"content": "private"}})
        )
        self.assertEqual(self.journal.counts.received, before)

    async def test_normal_loader_discovers_voice_alongside_other_extensions(
        self,
    ) -> None:
        with patch.object(self.bot, "load_extension") as load:
            await CogLoader(self.bot).load_cogs()
        extensions = [call.args[0] for call in load.call_args_list]
        self.assertEqual(
            extensions.count("stupidbot.features.voice.discord.collector_cog"), 1
        )
        self.assertIn("stupidbot.features.music.discord.music_cog", extensions)

    async def test_extension_unload_drains_the_registered_collectors_journal(
        self,
    ) -> None:
        await self.bot.load_extension("stupidbot.features.voice.discord.collector_cog")
        collector = self.bot.get_cog("VoiceCollectorCog")
        if collector is None:
            self.fail("Voice collector was not registered")
        listeners = self.bot.extra_events["on_socket_raw_receive"]
        self.assertEqual(len(listeners), 1)
        await listeners[0](
            json.dumps({"t": "VOICE_STATE_UPDATE", "d": gateway_state()})
        )
        await self.bot.unload_extension(
            "stupidbot.features.voice.discord.collector_cog"
        )
        self.assertIsNone(self.bot.get_cog("VoiceCollectorCog"))
        day = datetime.now(UTC).date()
        observations = await self.store.read_all(1, day)
        self.assertEqual(len(observations), 1)
        self.assertEqual(
            observations[0].fact,
            VoiceObservation(normalize_voice_state(gateway_state())),
        )
        lifecycle = await self.store.read_all(None, day)
        self.assertEqual(
            [record.fact for record in lifecycle],
            [VoiceLifecycle(), VoiceLifecycle(stopped=True)],
        )

    async def test_disabled_collector_does_not_collect(self) -> None:
        await self.cog.cog_unload()
        journal = VoiceJournal(self.bot.voice_analytics)
        disabled = VoiceCollectorCog(self.bot, journal=journal)
        with patch.object(config, "VOICE_PROBE_ENABLED", False):
            await disabled.cog_load()
            await disabled.cog_unload()
        self.assertEqual(journal.counts.received, 0)

    async def test_normal_afk_normal_transition_uses_raw_channel_id(self) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.afk_channel.id = 20
        guild.get_member.return_value = None
        with patch.object(self.bot, "get_guild", return_value=guild):
            for seconds, channel_id in enumerate(("10", "20", "10")):
                self.clock.seconds = seconds
                await self.send_state(gateway_state(channel_id))
        states = [
            item.fact.state
            for item in await self.records()
            if isinstance(item.fact, VoiceObservation)
        ]
        self.assertEqual([state.afk for state in states], [False, True, False])
        self.assertEqual([state.channel_id for state in states], [10, 20, 10])

    async def test_guild_create_uses_raw_afk_context_without_resolved_channel(
        self,
    ) -> None:
        await self.cog.on_socket_raw_receive(
            json.dumps(
                {
                    "t": "GUILD_CREATE",
                    "d": {
                        "id": "1",
                        "afk_channel_id": "20",
                        "voice_states": [gateway_state("20")],
                    },
                }
            )
        )
        snapshots = [
            item.fact
            for item in await self.records()
            if isinstance(item.fact, VoiceSnapshot)
        ]
        self.assertTrue(snapshots[0].states[0].afk)
        self.assertEqual(snapshots[0].states[0].channel_id, 20)

    async def test_bot_construction_passes_public_raw_event_option(self) -> None:
        original = commands.Bot.__init__
        for enabled in (True, False):
            with (
                self.subTest(enabled=enabled),
                patch.object(config, "VOICE_PROBE_ENABLED", enabled),
                patch.object(
                    commands.Bot,
                    "__init__",
                    autospec=True,
                    side_effect=original,
                ) as construct,
            ):
                async with StupidBot():
                    self.assertIs(
                        construct.call_args.kwargs["enable_debug_events"], enabled
                    )
