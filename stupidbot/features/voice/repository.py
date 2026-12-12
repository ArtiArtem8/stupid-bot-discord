"""Transactional normalized voice facts, batch identity and commit frontier."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from itertools import groupby
from typing import NamedTuple, TypedDict

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from stupidbot.common.asyncio import run_in_thread
from stupidbot.features.voice.facts import (
    CommittedVoiceBatch,
    GapReason,
    ObservationGap,
    VoiceCheckpoint,
    VoiceFact,
    VoiceJournalRecord,
    VoiceLifecycle,
    VoiceObservation,
    VoiceSnapshot,
    VoiceStateSnapshot,
)
from stupidbot.storage.database import Database
from stupidbot.storage.identity import (
    discord_id,
    ensure_channel,
    ensure_members,
    from_microseconds,
    utc_microseconds,
)
from stupidbot.storage.schema import (
    voice_batches,
    voice_record_states,
    voice_records,
    voice_shared_revision,
)


class RecordValues(TypedDict):
    boot_id: str
    sequence: int
    observed_us: int
    monotonic: float
    kind: str
    guild_id: int | None
    authoritative: bool | None
    stopped: bool | None
    gap_start_us: int | None
    gap_end_us: int | None
    gap_reason: str | None
    known_bounds: bool | None


class StateValues(TypedDict):
    user_id: int
    channel_id: int | None
    channel_known: bool
    is_bot: bool | None
    self_mute: bool | None
    self_deaf: bool | None
    server_mute: bool | None
    server_deaf: bool | None
    self_stream: bool | None
    self_video: bool | None
    suppress: bool | None
    afk: bool | None
    requested_to_speak: bool | None
    requested_us: int | None
    session_id: str | None


class _StoredRecord(NamedTuple):
    """Typed detached event fields in durable row order."""

    record_id: int
    batch_id: str
    boot_id: str
    sequence: int
    observed_us: int
    monotonic: float
    kind: str
    guild_id: int | None
    authoritative: bool | None
    stopped: bool | None
    gap_start_us: int | None
    gap_end_us: int | None
    gap_reason: str | None
    known_bounds: bool | None


class _StoredState(NamedTuple):
    """Detached member state belonging to one ordered event."""

    record_id: int
    user_id: int
    channel_id: int | None
    channel_known: bool
    is_bot: bool | None
    self_mute: bool | None
    self_deaf: bool | None
    server_mute: bool | None
    server_deaf: bool | None
    self_stream: bool | None
    self_video: bool | None
    suppress: bool | None
    afk: bool | None
    requested_to_speak: bool | None
    requested_us: int | None
    session_id: str | None


_RECORD_FIELDS = select(
    voice_records.c.record_id,
    voice_records.c.batch_id,
    voice_records.c.boot_id,
    voice_records.c.sequence,
    voice_records.c.observed_us,
    voice_records.c.monotonic,
    voice_records.c.kind,
    voice_records.c.guild_id,
    voice_records.c.authoritative,
    voice_records.c.stopped,
    voice_records.c.gap_start_us,
    voice_records.c.gap_end_us,
    voice_records.c.gap_reason,
    voice_records.c.known_bounds,
)
_STATE_FIELDS = select(
    voice_record_states.c.record_id,
    voice_record_states.c.user_id,
    voice_record_states.c.channel_id,
    voice_record_states.c.channel_known,
    voice_record_states.c.is_bot,
    voice_record_states.c.self_mute,
    voice_record_states.c.self_deaf,
    voice_record_states.c.server_mute,
    voice_record_states.c.server_deaf,
    voice_record_states.c.self_stream,
    voice_record_states.c.self_video,
    voice_record_states.c.suppress,
    voice_record_states.c.afk,
    voice_record_states.c.requested_to_speak,
    voice_record_states.c.requested_us,
    voice_record_states.c.session_id,
)


@dataclass(frozen=True, slots=True)
class VoiceCommit:
    """Durable batch revision and final record ID, also used as a history cutoff."""

    revision: int
    last_record_id: int


@dataclass(frozen=True, slots=True)
class VoiceHistory:
    """Detached full history or tail with metadata from the same SQL snapshot."""

    batches: tuple[CommittedVoiceBatch, ...]
    cutoff: VoiceCommit


def _state_values(state: VoiceStateSnapshot) -> StateValues:
    return StateValues(
        user_id=discord_id(state.user_id),
        channel_id=discord_id(state.channel_id)
        if state.channel_id is not None
        else None,
        channel_known=state.channel_known,
        is_bot=state.is_bot,
        self_mute=state.self_mute,
        self_deaf=state.self_deaf,
        server_mute=state.server_mute,
        server_deaf=state.server_deaf,
        self_stream=state.self_stream,
        self_video=state.self_video,
        suppress=state.suppress,
        afk=state.afk,
        requested_to_speak=state.requested_to_speak,
        requested_us=utc_microseconds(state.requested_to_speak_at)
        if state.requested_to_speak_at is not None
        else None,
        session_id=state.session_id,
    )


def _record_values(
    record: VoiceJournalRecord,
) -> tuple[RecordValues, list[StateValues]]:
    values = RecordValues(
        boot_id=record.boot_id,
        sequence=record.sequence,
        observed_us=utc_microseconds(record.observed_at),
        monotonic=float(record.monotonic),
        guild_id=discord_id(record.guild_id) if record.guild_id is not None else None,
        kind="",
        authoritative=None,
        stopped=None,
        gap_start_us=None,
        gap_end_us=None,
        gap_reason=None,
        known_bounds=None,
    )
    states: list[StateValues] = []
    match record.fact:
        case VoiceObservation(state):
            values["kind"] = "observation"
            states.append(_state_values(state))
        case VoiceSnapshot(members, authoritative):
            values["kind"] = "snapshot"
            values["authoritative"] = authoritative
            states = [_state_values(state) for state in members]
        case ObservationGap(start, end, reason, _, known_bounds):
            values["kind"] = "gap"
            values["gap_start_us"] = utc_microseconds(start)
            values["gap_end_us"] = utc_microseconds(end) if end is not None else None
            values["gap_reason"] = reason.value
            values["known_bounds"] = known_bounds
        case VoiceCheckpoint():
            values["kind"] = "checkpoint"
        case VoiceLifecycle(stopped):
            values["kind"] = "lifecycle"
            values["stopped"] = stopped
    return values, states


def _batch_values(
    records: Sequence[VoiceJournalRecord],
) -> tuple[list[tuple[RecordValues, list[StateValues]]], str]:
    values = [_record_values(record) for record in records]
    encoded = json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return values, sha256(encoded.encode("utf-8")).hexdigest()


class VoiceRepository:
    """Own atomic batches and consistent history, releasing SQL before replay.

    A caller chooses a stable batch ID before attempting persistence. Repeating
    its exact ordered content resolves an ambiguous commit; differing reuse fails.
    Equal boot/sequence facts are distinct records, including loss markers.
    Facts use datetime.UTC on both sides of the SQLite codec.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    async def append(self, batch_id: str, records: Sequence[VoiceJournalRecord]) -> int:
        """Append offline facts, returning their idempotent batch revision."""
        return (await self.append_batch(batch_id, records)).revision

    async def append_batch(
        self, batch_id: str, records: Sequence[VoiceJournalRecord]
    ) -> VoiceCommit:
        """Commit a batch and return its actual final record ID and revision."""
        if not batch_id or not records:
            raise ValueError("A voice batch requires identity and content")
        values, fingerprint = await run_in_thread(lambda: _batch_values(records))
        async with self._database.transaction() as connection:
            existing = (
                await connection.execute(
                    select(voice_batches.c.fingerprint, voice_batches.c.revision).where(
                        voice_batches.c.batch_id == batch_id
                    )
                )
            ).one_or_none()
            if existing is not None:
                if existing[0] != fingerprint:
                    raise ValueError("Voice batch ID reused with different content")
                last_id = await connection.scalar(
                    select(func.max(voice_records.c.record_id)).where(
                        voice_records.c.batch_id == batch_id
                    )
                )
                if last_id is None:
                    raise RuntimeError("Persisted voice batch has no records")
                return VoiceCommit(existing[1], last_id)
            revision = (
                await connection.execute(
                    voice_shared_revision.update()
                    .where(voice_shared_revision.c.singleton == 1)
                    .values(global_revision=voice_shared_revision.c.global_revision + 1)
                    .returning(voice_shared_revision.c.global_revision)
                )
            ).scalar_one()
            await connection.execute(
                insert(voice_batches).values(
                    batch_id=batch_id,
                    fingerprint=fingerprint,
                    record_count=len(values),
                    revision=revision,
                )
            )
            last_id = 0
            for ordinal, (envelope, states) in enumerate(values):
                last_id = await _insert_record(
                    connection, batch_id, ordinal, envelope, states
                )
            return VoiceCommit(revision, last_id)

    async def history(self, *, after_record_id: int = 0) -> VoiceHistory:
        """Read all scopes after a real ID, with a transaction-consistent cutoff.

        Batch IDs preserve provenance. Decoding runs after releasing the SQL
        connection.
        """
        async with self._database.transaction() as connection:
            revision = (
                await connection.execute(
                    select(voice_shared_revision.c.global_revision).where(
                        voice_shared_revision.c.singleton == 1
                    )
                )
            ).scalar_one()
            last_id = (
                await connection.scalar(select(func.max(voice_records.c.record_id)))
                or 0
            )
            rows = await connection.execute(
                _RECORD_FIELDS.where(
                    voice_records.c.record_id > after_record_id,
                    voice_records.c.record_id <= last_id,
                ).order_by(voice_records.c.record_id)
            )
            records = [_StoredRecord(*row) for row in rows]
            states = await connection.execute(
                _STATE_FIELDS.where(
                    voice_record_states.c.record_id > after_record_id,
                    voice_record_states.c.record_id <= last_id,
                ).order_by(
                    voice_record_states.c.record_id, voice_record_states.c.position
                )
            )
            raw = records, [_StoredState(*row) for row in states]
        batches = await run_in_thread(lambda: _decode_batches(raw))
        return VoiceHistory(batches, VoiceCommit(revision, last_id))

    async def read_all(
        self, guild_id: int | None, day: date | None = None
    ) -> tuple[VoiceJournalRecord, ...]:
        """Inspect raw records for one scope, optionally on a UTC date."""
        async with self._database.transaction() as connection:
            raw = await _read_records(connection, guild_id, day=day)
        return await run_in_thread(lambda: _decode_records(raw))


async def _insert_record(
    connection: AsyncConnection,
    batch_id: str,
    ordinal: int,
    envelope: RecordValues,
    states: list[StateValues],
) -> int:
    guild_id = envelope["guild_id"]
    if states and guild_id is None:
        raise ValueError("Voice states require a guild context")
    if guild_id is not None:
        user_ids = (state["user_id"] for state in states)
        await ensure_members(connection, guild_id, user_ids)
        for channel_id in dict.fromkeys(state["channel_id"] for state in states):
            if channel_id is not None:
                await ensure_channel(connection, channel_id, guild_id)

    record_id = (
        await connection.execute(
            insert(voice_records)
            .values(batch_id=batch_id, ordinal=ordinal, **envelope)
            .returning(voice_records.c.record_id)
        )
    ).scalar_one()
    if not states:
        return record_id
    await connection.execute(
        insert(voice_record_states).values(record_id=record_id, guild_id=guild_id),
        [{"position": position, **state} for position, state in enumerate(states)],
    )
    return record_id


async def _read_records(
    connection: AsyncConnection,
    guild_id: int | None,
    *,
    day: date | None = None,
) -> tuple[list[_StoredRecord], list[_StoredState]]:
    events = _RECORD_FIELDS
    if day is not None:
        start = utc_microseconds(datetime.combine(day, time(), UTC))
        end = utc_microseconds(datetime.combine(day + timedelta(days=1), time(), UTC))
        events = events.where(
            voice_records.c.observed_us >= start, voice_records.c.observed_us < end
        )
    scoped = events.where(voice_records.c.guild_id == guild_id)
    query = scoped.order_by(voice_records.c.record_id)
    rows = await connection.execute(query)
    records = [_StoredRecord(*row) for row in rows]
    if guild_id is None:
        return records, []
    states = _STATE_FIELDS.where(voice_record_states.c.guild_id == guild_id)
    if day is not None:
        states = states.where(
            voice_record_states.c.record_id.in_(
                scoped.with_only_columns(voice_records.c.record_id)
            )
        )
    # Composite foreign keys already guarantee the state/event guild agrees.
    state_rows = await connection.execute(
        states.order_by(voice_record_states.c.record_id, voice_record_states.c.position)
    )
    return records, [_StoredState(*row) for row in state_rows]


def _decode_state(state: _StoredState) -> VoiceStateSnapshot:
    requested = state.requested_us
    return VoiceStateSnapshot(
        user_id=state.user_id,
        channel_id=state.channel_id,
        channel_known=state.channel_known,
        is_bot=state.is_bot,
        self_mute=state.self_mute,
        self_deaf=state.self_deaf,
        server_mute=state.server_mute,
        server_deaf=state.server_deaf,
        self_stream=state.self_stream,
        self_video=state.self_video,
        suppress=state.suppress,
        afk=state.afk,
        requested_to_speak=state.requested_to_speak,
        requested_to_speak_at=from_microseconds(requested)
        if requested is not None
        else None,
        session_id=state.session_id,
    )


def _decode_snapshot(
    value: _StoredRecord, states: list[VoiceStateSnapshot]
) -> VoiceSnapshot:
    authoritative = value.authoritative
    if authoritative is None:
        raise ValueError("Snapshot lacks authority")
    return VoiceSnapshot(tuple(states), authoritative)


def _decode_fact(value: _StoredRecord, states: list[VoiceStateSnapshot]) -> VoiceFact:
    match value.kind:
        case "observation":
            if len(states) != 1:
                raise ValueError("Voice observation needs exactly one state")
            return VoiceObservation(states[0])
        case "snapshot":
            return _decode_snapshot(value, states)
        case "checkpoint":
            return VoiceCheckpoint()
        case "lifecycle":
            stopped = value.stopped
            if stopped is None:
                raise ValueError("Lifecycle lacks boundary type")
            return VoiceLifecycle(stopped)
        case "gap":
            return _decode_gap(value)
        case _:
            raise ValueError("Unknown voice fact kind")


def _decode_states(
    state_rows: list[_StoredState],
) -> dict[int, list[VoiceStateSnapshot]]:
    states: dict[int, list[VoiceStateSnapshot]] = {}
    for state in state_rows:
        states.setdefault(state.record_id, []).append(_decode_state(state))
    return states


def _decode_record(
    value: _StoredRecord, states: list[VoiceStateSnapshot]
) -> VoiceJournalRecord:
    return VoiceJournalRecord(
        value.sequence,
        value.boot_id,
        from_microseconds(value.observed_us),
        value.monotonic,
        _decode_fact(value, states),
        value.guild_id,
    )


def _decode_records(
    raw: tuple[list[_StoredRecord], list[_StoredState]],
) -> tuple[VoiceJournalRecord, ...]:
    records, state_rows = raw
    states = _decode_states(state_rows)
    return tuple(_decode_record(row, states.get(row.record_id, [])) for row in records)


def _decode_batches(
    raw: tuple[list[_StoredRecord], list[_StoredState]],
) -> tuple[CommittedVoiceBatch, ...]:
    records, state_rows = raw
    states = _decode_states(state_rows)
    batches: list[CommittedVoiceBatch] = []
    for batch_id, group in groupby(records, key=lambda row: row.batch_id):
        rows = list(group)
        facts = tuple(
            _decode_record(row, states.get(row.record_id, [])) for row in rows
        )
        batches.append(CommittedVoiceBatch(batch_id, facts, rows[-1].record_id))
    return tuple(batches)


def _decode_gap(value: _StoredRecord) -> ObservationGap:
    start, end, reason, bounds = (
        value.gap_start_us,
        value.gap_end_us,
        value.gap_reason,
        value.known_bounds,
    )
    if start is None or reason is None or bounds is None:
        raise ValueError("Incomplete gap metadata")
    return ObservationGap(
        from_microseconds(start),
        from_microseconds(end) if end is not None else None,
        GapReason(reason),
        value.guild_id,
        bounds,
    )
