"""Discord observations and lifecycle; analytics live in the voice feature.

The raw gateway listener preserves IDs/session fields that discord.py discards
when it cannot resolve a member or channel. Only voice and guild-create fields
are normalized; no gateway payload, token or member profile is logged or stored.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypeGuard, override

import discord
from discord.ext import commands, tasks
from discord.utils import utcnow

from stupidbot import settings as config
from stupidbot.app.health import ComponentHealth, TaskHealth
from stupidbot.common.json import JsonObject, JsonValue, is_json_object
from stupidbot.features.voice.facts import (
    GapReason,
    ObservationGap,
    VoiceCheckpoint,
    VoiceFact,
    VoiceJournalRecord,
    VoiceLifecycle,
    VoiceObservation,
    VoiceSnapshot,
    VoiceStateSnapshot,
    require_aware,
)
from stupidbot.features.voice.journal import Submission, VoiceJournal

if TYPE_CHECKING:
    from stupidbot.app.bot import StupidBot

logger = logging.getLogger(__name__)


class VoiceCollectorCog(commands.Cog):
    """Own collection lifecycle and one journal; never replay or aggregate facts."""

    def __init__(
        self,
        bot: commands.Bot,
        *,
        journal: VoiceJournal,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.bot = bot
        self.journal = journal
        self._monotonic = monotonic
        self._clock = now
        self._boot_id = uuid.uuid4().hex
        self._sequence = 0
        self._online = False
        self._running = False
        self._last_tick: tuple[datetime, float] | None = None
        self._last_snapshot = 0.0

    @property
    def runtime_health(self) -> ComponentHealth:
        """Report heartbeat liveness without treating disabled collection as failure."""
        if not config.VOICE_PROBE_ENABLED:
            return ComponentHealth(True)
        return ComponentHealth(
            self._running and self.journal.writer_running,
            (
                TaskHealth(
                    "voice_heartbeat",
                    self._heartbeat.is_running(),
                    self._heartbeat.failed(),
                ),
            ),
        )

    @override
    async def cog_load(self) -> None:
        if not config.VOICE_PROBE_ENABLED:
            return
        self.journal.start()
        self._running = True
        self._record(VoiceLifecycle())
        self._heartbeat.start()
        if self.bot.is_ready():
            self._resume()

    @override
    async def cog_unload(self) -> None:
        if not self._running:
            await self.journal.close()
            return
        self._online = False
        task = self._heartbeat.get_task()
        if task is not None:
            self._heartbeat.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._running:
            self._record(VoiceLifecycle(stopped=True))
            self._running = False

        await self.journal.close()

    @commands.Cog.listener()
    async def on_socket_raw_receive(self, message: str) -> None:
        if not self._running:
            return
        try:
            # Validate the library/JSON boundary before accessing fields.
            value: object = json.loads(message)  # pyright: ignore[reportAny]
            if not _is_gateway_envelope(value):
                return
            event: object = value.get("t")
            if not isinstance(event, str) or event not in (
                "VOICE_STATE_UPDATE",
                "GUILD_CREATE",
            ):
                return
            payload: object = value.get("d")
            if not is_json_object(payload):
                raise ValueError("Missing gateway data")
            self._gateway_fact(event, payload)
        except (ValueError, TypeError):
            self._record(ObservationGap(self._now(), None, GapReason.UNKNOWN))
            logger.warning("Voice collector rejected an invalid gateway observation")
            logger.debug("Voice normalization traceback", exc_info=True)

    def _gateway_fact(self, event: str, payload: JsonObject) -> None:
        if event == "VOICE_STATE_UPDATE":
            guild_id = _id(payload.get("guild_id"))
            if guild_id is not None:
                state = self._raw_state(payload, guild_id)
                self._record(VoiceObservation(state), guild_id)
        else:
            self._raw_guild_snapshot(payload)

    def _raw_guild_snapshot(self, payload: JsonObject) -> None:
        guild_id = _id(payload.get("id"))
        states = payload.get("voice_states")
        if guild_id is None:
            return
        if payload.get("unavailable") is True or not isinstance(states, list):
            return
        normalized: list[VoiceStateSnapshot] = []
        for state in states:
            if not is_json_object(state):
                raise ValueError("Invalid guild voice state")
            normalized.append(self._raw_state(state, guild_id, guild_data=payload))
        # A frame received before READY/RESUMED can be a replayed event: its
        # roster describes the instant Discord produced it, and more buffered
        # events may follow. Journal it raw without letting it establish
        # coverage; only a live snapshot can close a recorded gap.
        snapshot = VoiceSnapshot(tuple(normalized), authoritative=self._online)
        if any(state.channel_id is None for state in snapshot.states):
            raise ValueError("Guild voice roster contains a user outside voice")
        self._record(snapshot, guild_id)

    def _raw_state(
        self,
        payload: JsonObject,
        guild_id: int,
        *,
        guild_data: JsonObject | None = None,
    ) -> VoiceStateSnapshot:
        user_id = _id(payload.get("user_id"))
        if user_id is None:
            raise ValueError("Missing voice user ID")
        guild = self.bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild is not None else None
        user = member or self.bot.get_user(user_id)
        afk_channel = guild.afk_channel if guild is not None else None
        afk_channel_id = afk_channel.id if afk_channel is not None else None
        if guild_data is not None and "afk_channel_id" in guild_data:
            afk_channel_id = _id(guild_data["afk_channel_id"])
        return normalize_voice_state(
            payload,
            is_bot=user.bot if user is not None else None,
            afk_channel_id=afk_channel_id,
        )

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._running:
            self._resume()

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        if self._running:
            self._resume()

    def _resume(self) -> None:
        self._online = True
        self._record(VoiceCheckpoint())
        self._snapshot_guilds()
        self._last_tick = (self._now(), self._monotonic())

    @commands.Cog.listener()
    async def on_disconnect(self) -> None:
        if not (self._running and self._online):
            return
        self._online = False
        sample = self._now(), self._monotonic()
        self._record(
            ObservationGap(sample[0], None, GapReason.GATEWAY_DISCONNECT),
            sample=sample,
        )

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild) -> None:
        if self._running and self._online:
            self._snapshot_guild(guild)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        if self._running and self._online:
            self._snapshot_guild(guild)

    @commands.Cog.listener()
    async def on_guild_unavailable(self, guild: discord.Guild) -> None:
        if self._running:
            self._record(
                ObservationGap(
                    self._now(), None, GapReason.GATEWAY_DISCONNECT, guild.id
                ),
                guild.id,
            )

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        if self._running:
            self._record(VoiceLifecycle(stopped=True), guild.id)

    @tasks.loop(count=1)
    async def _heartbeat(self) -> None:
        # A checkpoint describes the current observation, with no backlog to replay.
        while True:
            self._heartbeat_once()
            await asyncio.sleep(config.VOICE_PROBE_HEARTBEAT_SECONDS)

    def _heartbeat_once(self) -> None:
        moment, monotonic = self._now(), self._monotonic()
        if self._last_tick is not None:
            previous_at, previous_monotonic = self._last_tick
            elapsed = monotonic - previous_monotonic
            wall = (moment - previous_at).total_seconds()
            if (
                elapsed
                > max(
                    config.VOICE_PROBE_MONOTONIC_JUMP_SECONDS,
                    config.VOICE_PROBE_HEARTBEAT_SECONDS * 2,
                )
                or elapsed < 0
                or wall < 0
                or abs(wall - elapsed) > 5
            ):
                self._record(
                    ObservationGap(
                        min(previous_at, moment),
                        None,
                        GapReason.CLOCK_DISCONTINUITY,
                        known_bounds=False,
                    )
                )
                self._last_snapshot = monotonic - config.VOICE_PROBE_FULL_ANCHOR_SECONDS
        self._last_tick = moment, monotonic
        if not self._online:
            return
        self._record(VoiceCheckpoint())
        if monotonic - self._last_snapshot >= config.VOICE_PROBE_FULL_ANCHOR_SECONDS:
            self._snapshot_guilds()

    def _snapshot_guilds(self) -> None:
        for guild in self.bot.guilds:
            if not guild.unavailable:
                self._snapshot_guild(guild)
        self._last_snapshot = self._monotonic()

    def _snapshot_guild(self, guild: discord.Guild) -> None:
        # Discord does not resend every property as a voice update, so the
        # periodic cache snapshot is the only path that refreshes e.g. an
        # AFK-room change. An unresolved channel keeps its user ID in the guild
        # cache but makes the snapshot local rather than authoritative.
        cached = guild._voice_states  # pyright: ignore[reportPrivateUsage]
        states = tuple(
            _cached_state(guild, user_id, state) for user_id, state in cached.items()
        )
        self._record(
            VoiceSnapshot(states, authoritative=all(s.channel_known for s in states)),
            guild.id,
        )

    @_heartbeat.before_loop
    async def _before_loops(self) -> None:
        await self.bot.wait_until_ready()

    def _now(self) -> datetime:
        return _as_utc(self._clock())

    def _record(
        self,
        fact: VoiceFact,
        guild_id: int | None = None,
        *,
        sample: tuple[datetime, float] | None = None,
    ) -> Submission:
        moment, monotonic = (
            sample if sample is not None else (self._now(), self._monotonic())
        )
        self._sequence += 1
        return self.journal.submit(
            VoiceJournalRecord(
                self._sequence,
                self._boot_id,
                moment,
                monotonic,
                fact,
                guild_id,
            )
        )


def normalize_voice_state(
    payload: JsonObject,
    *,
    is_bot: bool | None = None,
    afk_channel_id: int | None = None,
) -> VoiceStateSnapshot:
    """Normalize a raw Discord state without requiring resolved Discord objects."""
    user_id = _id(payload.get("user_id"))
    if user_id is None or "channel_id" not in payload:
        raise ValueError("Missing voice identity")
    member = payload.get("member")
    if is_json_object(member):
        user = member.get("user")
        if is_json_object(user) and isinstance(user.get("bot"), bool):
            is_bot = _flag(user["bot"])
    session_id = payload.get("session_id")
    channel_id = _id(payload.get("channel_id"))
    requested_to_speak, requested_at = _requested_to_speak(payload)
    return VoiceStateSnapshot(
        user_id,
        channel_id,
        is_bot,
        self_mute=_flag(payload.get("self_mute")),
        self_deaf=_flag(payload.get("self_deaf")),
        server_mute=_flag(payload.get("mute")),
        server_deaf=_flag(payload.get("deaf")),
        self_stream=_flag(payload.get("self_stream")),
        self_video=_flag(payload.get("self_video")),
        suppress=_flag(payload.get("suppress")),
        requested_to_speak=requested_to_speak,
        requested_to_speak_at=requested_at,
        session_id=session_id if isinstance(session_id, str) else None,
        afk=channel_id == afk_channel_id if afk_channel_id is not None else None,
    )


def _requested_to_speak(payload: JsonObject) -> tuple[bool | None, datetime | None]:
    if "request_to_speak_timestamp" not in payload:
        return None, None
    requested = payload["request_to_speak_timestamp"]
    if requested is None:
        return False, None
    if not isinstance(requested, str):
        raise ValueError("Invalid requested-to-speak timestamp")
    return True, _as_utc(datetime.fromisoformat(requested))


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is UTC:
        return moment
    require_aware(moment)
    try:
        return moment.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("Voice timestamp is outside the UTC datetime range") from exc


def _cached_state(
    guild: discord.Guild, user_id: int, state: discord.VoiceState
) -> VoiceStateSnapshot:
    member = guild.get_member(user_id)
    channel = state.channel
    requested = state.requested_to_speak_at
    return VoiceStateSnapshot(
        user_id,
        channel.id if channel is not None else None,
        member.bot if member is not None else None,
        self_mute=state.self_mute,
        self_deaf=state.self_deaf,
        server_mute=state.mute,
        server_deaf=state.deaf,
        self_stream=state.self_stream,
        self_video=state.self_video,
        suppress=state.suppress,
        requested_to_speak=requested is not None,
        requested_to_speak_at=_as_utc(requested) if requested is not None else None,
        session_id=state.session_id,
        channel_known=channel is not None,
        afk=channel == guild.afk_channel
        if channel is not None and guild.afk_channel is not None
        else None,
    )


def _id(value: JsonValue) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("Invalid Discord ID")
    return int(value)


def _is_gateway_envelope(value: object) -> TypeGuard[dict[str, object]]:
    # json.loads guarantees string keys; inspect only the envelope before
    # traversing the selected voice payload, not unrelated gateway data.
    return isinstance(value, dict)


def _flag(value: JsonValue) -> bool | None:
    return value if isinstance(value, bool) else None


async def setup(bot: StupidBot) -> None:
    """Use the bot's shared analytics owner for the collector's journal."""
    await bot.add_cog(VoiceCollectorCog(bot, journal=bot.create_voice_journal()))
