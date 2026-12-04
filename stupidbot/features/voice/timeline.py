"""Pure journal replay into room intervals and explicit observation gaps."""

from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import pairwise

from stupidbot.features.voice.facts import (
    CommittedVoiceBatch,
    GapReason,
    ObservationGap,
    VoiceCheckpoint,
    VoiceJournalRecord,
    VoiceLifecycle,
    VoiceObservation,
    VoiceSnapshot,
    VoiceStateSnapshot,
)


@dataclass(frozen=True, slots=True)
class RoomInterval:
    """Half-open constant room state; gaps prohibit crediting this interval.

    Unknown bot identity is neither human nor bot. States preserve the observed
    flags used by metrics.
    """

    guild_id: int
    channel_id: int
    started_at: datetime
    ended_at: datetime
    states: tuple[VoiceStateSnapshot, ...]
    gaps: tuple[ObservationGap, ...] = ()

    @property
    def humans(self) -> tuple[int, ...]:
        """Return positively identified humans in stable user-ID order."""
        return tuple(state.user_id for state in self.states if state.is_bot is False)

    @property
    def bots(self) -> tuple[int, ...]:
        """Return positively identified bots."""
        return tuple(state.user_id for state in self.states if state.is_bot is True)

    @property
    def seconds(self) -> float:
        """Return interval duration in seconds."""
        return (self.ended_at - self.started_at).total_seconds()


@dataclass(frozen=True, slots=True)
class ObservationInterval:
    """Half-open confirmed guild coverage, including time with no occupied room."""

    guild_id: int
    started_at: datetime
    ended_at: datetime


@dataclass(frozen=True, slots=True)
class VoiceTimeline:
    """Rebuildable analytical history with gaps retained even for empty rooms."""

    rooms: tuple[RoomInterval, ...]
    gaps: tuple[ObservationGap, ...]
    coverage: tuple[ObservationInterval, ...]


def affected_scopes(
    batches: Sequence[CommittedVoiceBatch], *, after_record_id: int
) -> set[int | None]:
    """Find scopes that may change on replay of a newly committed suffix.

    The frontier must be a batch boundary. Legacy imports can reorder epochs
    and global observations can change every guild. Other records can only
    change their own guild's inputs, even when they require a full replay.
    """
    scopes: set[int | None] = set()
    for batch in reversed(batches):
        if batch.last_record_id <= after_record_id:
            break
        if _is_legacy_import(batch):
            return {None}
        for record in batch.records:
            if record.guild_id is None:
                return {None}
            scopes.add(record.guild_id)
    return scopes


class VoiceReplayState:
    """Retain replay state, without raw history or persistence concerns.

    The owner serializes mutation and snapshots. Unsupported append ordering
    returns None without mutation; recover by constructing from full history.
    Snapshots finalize detached copies without changing the live replay state.
    """

    def __init__(self, batches: Sequence[CommittedVoiceBatch]) -> None:
        """Replay the complete durable history, in batch and row order."""
        ordered = _ordered_records(batches)
        guilds = sorted({r.guild_id for r in ordered if r.guild_id is not None})
        self._guilds = {guild: _GuildReplay(guild) for guild in guilds}
        for record in ordered:
            self._apply(record)
        self._last = ordered[-1] if ordered else None

    def apply_many(
        self, batches: Sequence[CommittedVoiceBatch]
    ) -> set[int | None] | None:
        """Apply a canonical suffix and return scopes to invalidate."""
        last = self._last
        for batch in batches:
            if _is_legacy_import(batch):
                return None
            for record in batch.records:
                if not self._safe_after(last, record):
                    return None
                last = record
        scopes: set[int | None] = set()
        for batch in batches:
            for record in batch.records:
                if self._apply(record):
                    scopes.add(record.guild_id)
        self._last = last
        return scopes

    def _safe_after(
        self, previous: VoiceJournalRecord | None, record: VoiceJournalRecord
    ) -> bool:
        return (
            previous is not None
            and record.boot_id == previous.boot_id
            and record.sequence > previous.sequence
            and (record.guild_id is None or record.guild_id in self._guilds)
        )

    def _apply(self, record: VoiceJournalRecord) -> bool:
        if record.guild_id is not None:
            return self._guilds[record.guild_id].apply(record)
        changed = False
        for replay in self._guilds.values():
            if replay.apply(record):
                changed = True
        return changed

    def snapshot(self, guild_id: int | None = None) -> VoiceTimeline:
        """Return immutable intervals at the recorded horizon, optionally scoped."""
        rooms: list[RoomInterval] = []
        gaps: list[ObservationGap] = []
        coverage: list[ObservationInterval] = []
        for guild, replay in self._guilds.items():
            if guild_id is not None and guild != guild_id:
                continue
            detached = replace(
                replay,
                rooms=replay.rooms.copy(),
                gaps=replay.gaps.copy(),
                pending=replay.pending.copy(),
                last_room=replay.last_room.copy(),
            )
            detached.finish()
            gaps.extend(detached.gaps)
            coverage.extend(detached.observed_coverage())
            rooms.extend(_split_rooms(detached.rooms, detached.gaps))
        return VoiceTimeline(
            tuple(
                sorted(rooms, key=lambda r: (r.started_at, r.guild_id, r.channel_id))
            ),
            tuple(sorted(gaps, key=lambda g: (g.started_at, g.guild_id or 0))),
            tuple(sorted(coverage, key=lambda c: (c.started_at, c.guild_id))),
        )


def _split_rooms(
    rooms: list[RoomInterval], gaps: list[ObservationGap]
) -> Iterable[RoomInterval]:
    ordered = sorted(enumerate(gaps), key=lambda item: item[1].started_at)
    starts = [gap.started_at for _, gap in ordered]
    max_ends: list[datetime] = []
    end = datetime.min.replace(tzinfo=UTC)
    for _, gap in ordered:
        end = max(end, gap.ended_at or datetime.max.replace(tzinfo=UTC))
        max_ends.append(end)
    for room in rooms:
        first = bisect_right(max_ends, room.started_at)
        last = bisect_left(starts, room.ended_at)
        # Restore source order: gap metadata ordering is observable to readers.
        candidates = [gap for _, gap in sorted(ordered[first:last])]
        yield from _split_at_gaps(room, candidates)


@dataclass(slots=True)
class _Epoch:
    first_position: int
    records: list[VoiceJournalRecord] = field(default_factory=list)
    opening_position: int | None = None
    imported_start: datetime | None = None

    def add(self, record: VoiceJournalRecord, position: int, *, imported: bool) -> None:
        # A late local fact can never move an existing epoch. An opening that
        # follows the first durable fact in source sequence is not its anchor.
        if (
            self.opening_position is None
            and _is_epoch_opening(record)
            and (not self.records or record.sequence <= self.records[0].sequence)
        ):
            self.opening_position = position
        if imported:
            wall = record.observed_at.astimezone(UTC)
            if self.imported_start is None or wall < self.imported_start:
                self.imported_start = wall
        self.records.append(record)

    def order_key(self) -> tuple[bool, datetime | None, int]:
        if self.imported_start is not None:
            return False, self.imported_start, self.first_position
        position = self.opening_position
        return True, None, self.first_position if position is None else position


def _ordered_records(
    batches: Sequence[CommittedVoiceBatch],
) -> list[VoiceJournalRecord]:
    epochs: dict[str, _Epoch] = {}
    position = 0
    for batch in batches:
        imported = _is_legacy_import(batch)
        for record in batch.records:
            epoch = epochs.get(record.boot_id)
            if epoch is None:
                epoch = epochs[record.boot_id] = _Epoch(position)
            epoch.add(record, position, imported=imported)
            position += 1
    ordered: list[VoiceJournalRecord] = []
    for epoch in sorted(epochs.values(), key=_Epoch.order_key):
        # Loss can reuse a failed sequence. Apply it after facts with that
        # sequence, preserving durable order among ties of each kind.
        epoch.records.sort(
            key=lambda r: (r.sequence, isinstance(r.fact, ObservationGap))
        )
        ordered.extend(epoch.records)
    return ordered


def _is_legacy_import(batch: CommittedVoiceBatch) -> bool:
    # The retired importer traversed files by scope. Only its tagged rows
    # supply wall times for the compatibility order of the imported prefix.
    return batch.batch_id.startswith("import:")


def _is_epoch_opening(record: VoiceJournalRecord) -> bool:
    return (
        record.guild_id is None
        and isinstance(record.fact, VoiceLifecycle)
        and not record.fact.stopped
    )


def _projected_member(state: VoiceStateSnapshot) -> VoiceStateSnapshot:
    requested = state.requested_to_speak_at
    if requested is None or requested.tzinfo is UTC:
        return state
    return replace(state, requested_to_speak_at=requested.astimezone(UTC))


@dataclass(slots=True)
class _GuildReplay:
    guild_id: int
    states: dict[int, VoiceStateSnapshot] = field(default_factory=dict)
    rooms: list[RoomInterval] = field(default_factory=list)
    gaps: list[ObservationGap] = field(default_factory=list)
    pending: list[ObservationGap] = field(default_factory=list)
    previous: VoiceJournalRecord | None = None
    cursor: datetime | None = None
    emitted_through: datetime | None = None
    last_room: dict[int, int] = field(default_factory=dict)
    history_started_at: datetime | None = None
    last_snapshot_at: datetime | None = None
    boot_started_at: datetime | None = None

    def apply(self, record: VoiceJournalRecord) -> bool:
        wall = record.observed_at.astimezone(UTC)
        checkpoint = isinstance(record.fact, VoiceCheckpoint)
        previous = self.previous
        if (
            checkpoint
            and previous is not None
            and record.boot_id == previous.boot_id
            and record.monotonic == previous.monotonic
            and wall == previous.observed_at.astimezone(UTC)
        ):
            # Identical clock evidence advances source sequence only.
            return False
        moment = wall
        if self.history_started_at is None:
            self.history_started_at = moment
        if self.cursor is not None:
            moment = max(moment, self.cursor)
        if self.emitted_through is None:
            self.emitted_through = moment
        elif not checkpoint:
            # Checkpoints advance clock/gap detection but cannot change occupants.
            self._emit(self.emitted_through, moment)
            self.emitted_through = moment
        self._boundaries(record, wall)
        if not checkpoint:
            self._apply_fact(record, wall, moment)
        self.previous = record
        self.cursor = moment
        return True

    def _boundaries(self, record: VoiceJournalRecord, wall: datetime) -> None:
        previous = self.previous
        if previous is None:
            self.boot_started_at = wall
            self.pending.append(
                ObservationGap(
                    wall,
                    None,
                    GapReason.UNKNOWN,
                    self.guild_id,
                    known_bounds=False,
                )
            )
            return
        previous_wall = previous.observed_at.astimezone(UTC)
        if record.boot_id != previous.boot_id:
            self.boot_started_at = wall
            self.pending.append(
                ObservationGap(
                    min(previous_wall, wall),
                    None,
                    GapReason.PROCESS_RESTART,
                    self.guild_id,
                    False,
                )
            )
        elif _is_epoch_opening(record):
            # A second opening cannot confirm continuity under the same boot ID.
            self.pending.append(
                ObservationGap(
                    min(previous_wall, wall),
                    None,
                    GapReason.UNKNOWN,
                    self.guild_id,
                    False,
                )
            )
        elif _clock_changed(record.monotonic - previous.monotonic, wall, previous_wall):
            self.pending.append(
                ObservationGap(
                    min(previous_wall, wall),
                    None,
                    GapReason.CLOCK_DISCONTINUITY,
                    self.guild_id,
                    False,
                )
            )

    def _apply_fact(
        self, record: VoiceJournalRecord, wall: datetime, moment: datetime
    ) -> None:
        fact = record.fact
        if isinstance(fact, ObservationGap):
            self._add_gap(fact, wall)
        elif isinstance(fact, VoiceSnapshot) and fact.authoritative:
            self._replace_snapshot(fact, moment)
            # A wall clock that moved backwards cannot confirm a future cursor.
            if wall == moment:
                self._close_gaps(moment)
        elif isinstance(fact, VoiceObservation):
            state = fact.state
            if state.channel_known and state.channel_id is None:
                self.states.pop(state.user_id, None)
            else:
                self.states[state.user_id] = _projected_member(state)
        elif isinstance(fact, VoiceLifecycle) and fact.stopped:
            self.pending.append(
                ObservationGap(moment, None, GapReason.UNKNOWN, self.guild_id)
            )
            self.states.clear()

    def _replace_snapshot(self, snapshot: VoiceSnapshot, moment: datetime) -> None:
        actual = {
            state.user_id: _projected_member(state)
            for state in snapshot.states
            if state.channel_id is not None
        }
        if (
            not self.pending
            and self.last_snapshot_at is not None
            and _snapshot_disagrees(self.states, actual)
        ):
            # A missing change could have happened anywhere since the preceding
            # authoritative snapshot, not necessarily at this snapshot's time.
            self.gaps.append(
                ObservationGap(
                    self.last_snapshot_at,
                    moment,
                    GapReason.UNKNOWN,
                    self.guild_id,
                    known_bounds=False,
                )
            )
        self.states = actual
        self.last_snapshot_at = moment

    def _add_gap(self, gap: ObservationGap, wall: datetime) -> None:
        start = gap.started_at.astimezone(UTC)
        if not gap.known_bounds and start == wall and self.boot_started_at is not None:
            # Without a loss timestamp, a preceding heartbeat may follow the loss.
            # Use the start of the boot as the lower bound when available.
            start = min(start, self.boot_started_at)
        end = gap.ended_at.astimezone(UTC) if gap.ended_at is not None else None
        scoped = ObservationGap(start, end, gap.reason, self.guild_id, gap.known_bounds)
        if scoped.ended_at is None:
            self.pending.append(scoped)
        else:
            self.gaps.append(scoped)
            # A bounded report establishes no coverage after its end either.
            self.pending.append(
                replace(scoped, started_at=scoped.ended_at, ended_at=None)
            )

    def _close_gaps(self, moment: datetime) -> None:
        for gap in self.pending:
            if gap.started_at < moment:
                self.gaps.append(replace(gap, ended_at=moment))
        self.pending.clear()

    def _emit(self, start: datetime, end: datetime) -> None:
        if end <= start:
            return
        channels: dict[int, list[VoiceStateSnapshot]] = {}
        for state in self.states.values():
            if state.channel_known and state.channel_id is not None:
                channels.setdefault(state.channel_id, []).append(state)
        for channel_id, states in channels.items():
            ordered = tuple(sorted(states, key=lambda s: s.user_id))
            previous_index = self.last_room.get(channel_id)
            if previous_index is not None:
                previous = self.rooms[previous_index]
                if previous.ended_at == start and previous.states == ordered:
                    self.rooms[previous_index] = replace(previous, ended_at=end)
                    continue
            self.last_room[channel_id] = len(self.rooms)
            self.rooms.append(
                RoomInterval(self.guild_id, channel_id, start, end, ordered)
            )

    def finish(self) -> None:
        if self.emitted_through is not None and self.cursor is not None:
            self._emit(self.emitted_through, self.cursor)
        self.gaps.extend(self.pending)

    def observed_coverage(self) -> list[ObservationInterval]:
        # Subtract finalized gaps, including retrospective invalidation, from
        # the recorded horizon. Room occupancy does not establish coverage.
        cursor, end = self.history_started_at, self.cursor
        if cursor is None or end is None:
            return []
        result: list[ObservationInterval] = []
        for gap in sorted(self.gaps, key=lambda gap: gap.started_at):
            stop = min(gap.started_at, end)
            if cursor < stop:
                result.append(ObservationInterval(self.guild_id, cursor, stop))
            cursor = max(cursor, gap.ended_at or end)
        if cursor < end:
            result.append(ObservationInterval(self.guild_id, cursor, end))
        return result


def _clock_changed(elapsed: float, wall: datetime, previous_wall: datetime) -> bool:
    wall_elapsed = (wall - previous_wall).total_seconds()
    return elapsed < 0 or wall_elapsed < 0 or abs(wall_elapsed - elapsed) > 5.0


def _split_at_gaps(
    room: RoomInterval, gaps: list[ObservationGap]
) -> list[RoomInterval]:
    relevant = [
        gap for gap in gaps if _gap_overlaps(gap, room.started_at, room.ended_at)
    ]
    if not relevant:
        return [room]
    boundaries = {room.started_at, room.ended_at}
    for gap in relevant:
        boundaries.add(max(room.started_at, gap.started_at))
        boundaries.add(min(room.ended_at, gap.ended_at or room.ended_at))
    ordered = sorted(boundaries)
    return [
        replace(
            room,
            started_at=start,
            ended_at=end,
            gaps=tuple(g for g in relevant if _gap_overlaps(g, start, end)),
        )
        for start, end in pairwise(ordered)
    ]


def _gap_overlaps(gap: ObservationGap, start: datetime, end: datetime) -> bool:
    return gap.started_at < end and (gap.ended_at is None or gap.ended_at > start)


def _snapshot_disagrees(
    expected: dict[int, VoiceStateSnapshot], actual: dict[int, VoiceStateSnapshot]
) -> bool:
    if expected.keys() != actual.keys():
        return True
    return any(
        _known_state_changed(expected[user], state) for user, state in actual.items()
    )


def _known_state_changed(before: VoiceStateSnapshot, after: VoiceStateSnapshot) -> bool:
    if before.channel_known and before.channel_id != after.channel_id:
        return True
    # discord.py can retain an old transport session_id in its voice cache.
    # That diagnostic field cannot prove a missed presence or flag change.
    previous = (
        before.self_mute,
        before.self_deaf,
        before.server_mute,
        before.server_deaf,
        before.self_stream,
        before.self_video,
        before.suppress,
        before.requested_to_speak,
        before.requested_to_speak_at,
    )
    current = (
        after.self_mute,
        after.self_deaf,
        after.server_mute,
        after.server_deaf,
        after.self_stream,
        after.self_video,
        after.suppress,
        after.requested_to_speak,
        after.requested_to_speak_at,
    )
    return any(
        old != new
        for old, new in zip(previous, current, strict=True)
        if old is not None and new is not None
    )
