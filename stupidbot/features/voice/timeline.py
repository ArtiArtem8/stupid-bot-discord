"""Pure journal replay into rooms, explicit gaps and short-reconnect estimates."""

from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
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

# Provisional bound, from the author, for a disconnect worth estimating.
_SHORT_GATEWAY_GAP = timedelta(minutes=10)


@dataclass(frozen=True, slots=True)
class RoomInterval:
    """Half-open constant room state with UTC bounds in replay output.

    Gaps prohibit crediting this interval. An inferred interval instead carries
    the source gap. Unknown bot identity is neither human nor bot.
    """

    guild_id: int
    channel_id: int
    started_at: datetime
    ended_at: datetime
    states: tuple[VoiceStateSnapshot, ...]
    gaps: tuple[ObservationGap, ...] = ()
    inferred_from: ObservationGap | None = None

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
    """Half-open UTC guild coverage, including time with no occupied room."""

    guild_id: int
    started_at: datetime
    ended_at: datetime


@dataclass(frozen=True, slots=True)
class VoiceTimeline:
    """Rebuildable history with observed coverage and inferred gaps kept distinct."""

    rooms: tuple[RoomInterval, ...]
    gaps: tuple[ObservationGap, ...]
    coverage: tuple[ObservationInterval, ...]
    inferred_coverage: tuple[ObservationGap, ...] = ()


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
        inferred: list[ObservationGap] = []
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
            reconstructed: set[ObservationGap] = set()
            for gap, inferred_rooms in detached.valid_inferences():
                reconstructed.add(gap)
                rooms.extend(inferred_rooms)
            inferred.extend(reconstructed)
            observed = _split_rooms(detached.rooms, detached.gaps)
            if reconstructed:
                observed = (
                    room for room in observed if reconstructed.isdisjoint(room.gaps)
                )
            rooms.extend(observed)
        return VoiceTimeline(
            tuple(
                sorted(rooms, key=lambda r: (r.started_at, r.guild_id, r.channel_id))
            ),
            tuple(sorted(gaps, key=lambda g: (g.started_at, g.guild_id or 0))),
            tuple(sorted(coverage, key=lambda c: (c.started_at, c.guild_id))),
            tuple(sorted(inferred, key=lambda g: (g.started_at, g.guild_id or 0))),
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
            wall = record.observed_at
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
    # Opening record of the only open gateway gap, kept only while no other fact
    # has changed the roster since. pending holds exactly that gap while set.
    disconnect: VoiceJournalRecord | None = None
    inferred: list[tuple[ObservationGap, tuple[RoomInterval, ...]]] = field(
        default_factory=list
    )

    def apply(self, record: VoiceJournalRecord) -> bool:
        wall = record.observed_at
        checkpoint = isinstance(record.fact, VoiceCheckpoint)
        previous = self.previous
        if (
            checkpoint
            and previous is not None
            and (record.boot_id, record.monotonic, wall)
            == (previous.boot_id, previous.monotonic, previous.observed_at)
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
        boundary = self._boundary_gap(record, wall)
        if boundary is not None:
            self.disconnect = None
            self.pending.append(boundary)
        if not checkpoint:
            self._apply_fact(record, wall, moment)
        self.previous = record
        self.cursor = moment
        return True

    def _boundary_gap(
        self, record: VoiceJournalRecord, wall: datetime
    ) -> ObservationGap | None:
        previous = self.previous
        if previous is None:
            self.boot_started_at = wall
            return ObservationGap(
                wall, None, GapReason.UNKNOWN, self.guild_id, known_bounds=False
            )
        previous_wall = previous.observed_at
        if record.boot_id != previous.boot_id:
            self.boot_started_at = wall
            return ObservationGap(
                min(previous_wall, wall),
                None,
                GapReason.PROCESS_RESTART,
                self.guild_id,
                False,
            )
        if _is_epoch_opening(record):
            # A second opening cannot confirm continuity under the same boot ID.
            return ObservationGap(
                min(previous_wall, wall), None, GapReason.UNKNOWN, self.guild_id, False
            )
        if _clock_changed(record.monotonic - previous.monotonic, wall, previous_wall):
            return ObservationGap(
                min(previous_wall, wall),
                None,
                GapReason.CLOCK_DISCONTINUITY,
                self.guild_id,
                False,
            )
        return None

    def _apply_fact(
        self, record: VoiceJournalRecord, wall: datetime, moment: datetime
    ) -> None:
        fact = record.fact
        if isinstance(fact, ObservationGap):
            self._apply_gap(record, fact, moment)
        elif isinstance(fact, VoiceSnapshot) and fact.authoritative:
            self._infer_disconnect(record, fact, moment)
            self.disconnect = None
            self._replace_snapshot(fact, moment)
            # A wall clock that moved backwards cannot confirm a future cursor.
            if wall == moment:
                self._close_gaps(moment)
        elif isinstance(fact, VoiceObservation):
            # A buffered update has no transition time; it also replaces the
            # roster the disconnect left behind.
            self.disconnect = None
            state = fact.state
            if state.channel_known and state.channel_id is None:
                self.states.pop(state.user_id, None)
            else:
                self.states[state.user_id] = state
        elif isinstance(fact, VoiceLifecycle) and fact.stopped:
            self.disconnect = None
            self.pending.append(
                ObservationGap(moment, None, GapReason.UNKNOWN, self.guild_id)
            )
            self.states.clear()

    def _replace_snapshot(self, snapshot: VoiceSnapshot, moment: datetime) -> None:
        actual = {
            state.user_id: state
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
        start = gap.started_at
        if not gap.known_bounds and start == wall and self.boot_started_at is not None:
            # Without a loss timestamp, a preceding heartbeat may follow the loss.
            # Use the start of the boot as the lower bound when available.
            start = min(start, self.boot_started_at)
        scoped = replace(gap, started_at=start, guild_id=self.guild_id)
        if scoped.ended_at is None:
            self.pending.append(scoped)
        else:
            self.gaps.append(scoped)
            # A bounded report establishes no coverage after its end either.
            self.pending.append(
                replace(scoped, started_at=scoped.ended_at, ended_at=None)
            )

    def _apply_gap(
        self, record: VoiceJournalRecord, gap: ObservationGap, moment: datetime
    ) -> None:
        self.disconnect = None
        if not self.pending and _is_disconnect_opening(record, gap, moment):
            self.disconnect = record
        self._add_gap(gap, record.observed_at)

    def _infer_disconnect(
        self,
        record: VoiceJournalRecord,
        snapshot: VoiceSnapshot,
        moment: datetime,
    ) -> None:
        """Estimate a short gateway gap from suitable rosters on both sides.

        The gap must be the only open one, within the short bound by wall and by
        monotonic time, and closed by an authoritative snapshot without a clock
        change. Any recorded voice fact since the disconnect clears the marker:
        its receipt time is no evidence of when that change happened.
        """
        opening = self.disconnect
        if (
            opening is None
            or record.boot_id != opening.boot_id
            or record.observed_at != moment
        ):
            return
        gap = replace(self.pending[0], ended_at=moment)
        limit = _SHORT_GATEWAY_GAP.total_seconds()
        elapsed = (moment - gap.started_at).total_seconds()
        monotonic = record.monotonic - opening.monotonic
        if not (0 < elapsed <= limit and 0 < monotonic <= limit):
            return
        if _clock_changed(monotonic, moment, gap.started_at):
            return
        after = {state.user_id: state for state in snapshot.states}
        if _known_rosters(self.states, after):
            rooms = _inferred_rooms(self.guild_id, gap, moment, self.states, after)
            self.inferred.append((gap, rooms))

    def valid_inferences(
        self,
    ) -> Iterable[tuple[ObservationGap, tuple[RoomInterval, ...]]]:
        if not self.inferred:
            return
        # A later loss or clock mask can cover part of an accepted gap. Its
        # endpoints then no longer describe the whole window.
        starts = sorted(g.started_at for g in self.gaps if g.ended_at != g.started_at)
        ends = sorted(
            g.ended_at for g in self.gaps if g.ended_at and g.ended_at > g.started_at
        )
        for gap, rooms in self.inferred:
            if gap.ended_at is not None and (
                bisect_left(starts, gap.ended_at) - bisect_right(ends, gap.started_at)
                == 1
            ):
                yield gap, rooms

    def _close_gaps(self, moment: datetime) -> None:
        for gap in self.pending:
            if gap.started_at < moment:
                self.gaps.append(replace(gap, ended_at=moment))
        self.pending.clear()

    def _emit(self, start: datetime, end: datetime) -> None:
        if end <= start:
            return
        for channel_id, ordered in _room_states(self.states):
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


def _is_disconnect_opening(
    record: VoiceJournalRecord, gap: ObservationGap, moment: datetime
) -> bool:
    return (
        record.guild_id is None
        and gap.reason is GapReason.GATEWAY_DISCONNECT
        and gap.known_bounds
        and gap.ended_at is None
        and gap.started_at == record.observed_at == moment
    )


def _known_rosters(
    before: dict[int, VoiceStateSnapshot], after: dict[int, VoiceStateSnapshot]
) -> bool:
    return all(
        state.channel_known
        and state.channel_id is not None
        and state.is_bot is not None
        for roster in (before, after)
        for state in roster.values()
    ) and all(
        _compatible_states(before[user], after[user])
        for user in before.keys() & after.keys()
    )


def _compatible_states(before: VoiceStateSnapshot, after: VoiceStateSnapshot) -> bool:
    if before.is_bot != after.is_bot:
        return False
    old_flags, new_flags = (
        (
            state.afk,
            state.self_mute,
            state.server_mute,
            state.self_deaf,
            state.server_deaf,
            state.suppress,
            state.self_stream,
            state.self_video,
        )
        for state in (before, after)
    )
    # Unknown and false flags have the same default rate. An active flag at
    # only one anchor needs a known value at the other to infer its change.
    return all(
        (old, new) not in ((None, True), (True, None))
        for old, new in zip(old_flags, new_flags, strict=True)
    )


def _room_states(
    roster: dict[int, VoiceStateSnapshot],
) -> Iterable[tuple[int, tuple[VoiceStateSnapshot, ...]]]:
    channels: dict[int, list[VoiceStateSnapshot]] = {}
    for state in roster.values():
        if state.channel_known and state.channel_id is not None:
            channels.setdefault(state.channel_id, []).append(state)
    for channel, states in channels.items():
        yield channel, tuple(sorted(states, key=lambda state: state.user_id))


def _inferred_rooms(
    guild_id: int,
    gap: ObservationGap,
    end: datetime,
    before: dict[int, VoiceStateSnapshot],
    after: dict[int, VoiceStateSnapshot],
) -> tuple[RoomInterval, ...]:
    start = gap.started_at
    midpoint = end if before == after else start + (end - start) // 2
    return tuple(
        RoomInterval(guild_id, channel, lower, upper, states, inferred_from=gap)
        for roster, lower, upper in ((before, start, midpoint), (after, midpoint, end))
        if lower < upper
        for channel, states in _room_states(roster)
    )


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
