"""Incremental partitions preserve canonical history and exact analytics."""

import unittest
from dataclasses import replace
from fractions import Fraction

from stupidbot.features.voice.facts import (
    GapReason,
    ObservationGap,
    VoiceCheckpoint,
    VoiceLifecycle,
    VoiceObservation,
    VoiceSnapshot,
)
from stupidbot.features.voice.metrics.companions import companions
from stupidbot.features.voice.metrics.presence import presence
from stupidbot.features.voice.metrics.xp import VoiceXpPolicy
from stupidbot.features.voice.timeline import (
    ObservationInterval,
    RoomInterval,
    VoiceReplayState,
    _split_at_gaps,
    _split_rooms,
)
from tests.features.voice.fixtures import (
    at,
    build_timeline,
    human,
    native_batch,
    record,
)


class TestReplayState(unittest.TestCase):
    def test_partitions_preserve_snapshots_and_exact_metrics(self) -> None:
        facts = [record(0, VoiceSnapshot((human(),)))]
        for second in range(1, 70):
            state = replace(human(2), self_mute=None if second % 3 else True)
            fact = VoiceObservation(state) if second % 4 == 0 else VoiceCheckpoint()
            facts.append(record(second, fact))
        facts.extend(
            [
                record(70, VoiceSnapshot(())),
                record(71, ObservationGap(at(5), at(30), GapReason.WRITE_FAILURE, 1)),
                record(71, VoiceCheckpoint()),
                record(72, VoiceSnapshot((human(), human(2)))),
                record(73, VoiceLifecycle(stopped=True), guild=None),
                record(74, VoiceSnapshot((human(),)), boot="two", sequence=0),
                record(75, VoiceCheckpoint(), boot="two", sequence=1),
                record(74.5, VoiceCheckpoint(), boot="two", sequence=2),
                record(76, VoiceSnapshot((human(),)), boot="two", sequence=3),
            ]
        )
        policy = VoiceXpPolicy()
        for seed in range(12):
            replay = VoiceReplayState(())
            offset = 0
            while offset < len(facts):
                end = min(len(facts), offset + 1 + (seed * 7 + offset * 3) % 11)
                old = replay.snapshot()
                frozen = repr(old)
                if replay.apply_many(native_batch(facts[offset:end])) is None:
                    replay = VoiceReplayState(native_batch(facts[:end]))
                actual = replay.snapshot()
                expected = build_timeline(facts[:end])
                self.assertEqual(actual, expected)
                self.assertEqual(repr(old), frozen)
                self.assertEqual(presence(actual, 1), presence(expected, 1))
                self.assertEqual(companions(actual, 1), companions(expected, 1))
                self.assertEqual(policy.explain(actual, 1), policy.explain(expected, 1))
                offset = end

    def test_snapshot_does_not_finalize_live_checkpoint_tail(self) -> None:
        state = VoiceReplayState(native_batch([record(0, VoiceSnapshot((human(),)))]))
        self.assertEqual(
            state.apply_many(native_batch([record(10, VoiceCheckpoint())])), {1}
        )
        old = state.snapshot()
        self.assertEqual(presence(old, 1).total_seconds, 10)
        self.assertEqual(
            state.apply_many(native_batch([record(20, VoiceCheckpoint())])), {1}
        )
        new = state.snapshot()
        self.assertEqual(presence(old, 1).total_seconds, 10)
        self.assertEqual(presence(new, 1).total_seconds, 20)
        self.assertEqual(len(new.rooms), 1)

    def test_exact_xp_uses_only_observed_intervals_with_or_without_checkpoints(
        self,
    ) -> None:
        opening = record(0, VoiceSnapshot((human(),)))
        gap = record(7, ObservationGap(at(2), None, GapReason.WRITE_FAILURE, 1))
        recovered = record(8, VoiceSnapshot((human(),)))
        end = record(11, VoiceCheckpoint())
        expected = (
            ObservationInterval(1, at(0), at(2)),
            ObservationInterval(1, at(8), at(11)),
        )
        unsplit = build_timeline([opening, gap, recovered, end])
        split = VoiceReplayState(native_batch([opening]))
        for fact in (
            record(1, VoiceCheckpoint()),
            gap,
            recovered,
            record(10, VoiceCheckpoint()),
            end,
        ):
            self.assertEqual(split.apply_many(native_batch([fact])), {1})
        for timeline in (unsplit, split.snapshot()):
            self.assertEqual(timeline.coverage, expected)
            self.assertEqual(VoiceXpPolicy().calculate(timeline, 1), Fraction(5, 12))

    def test_unsafe_batch_is_rejected_before_any_mutation(self) -> None:
        initial = [record(0, VoiceSnapshot((human(),)))]
        state = VoiceReplayState(native_batch(initial))
        before = state.snapshot()
        self.assertIsNone(
            state.apply_many(
                native_batch(
                    [
                        record(5, VoiceObservation(human(2))),
                        record(4, VoiceCheckpoint()),
                    ]
                )
            )
        )
        self.assertEqual(state.snapshot(), before)

    def test_gap_splitting_preserves_exact_bounds_and_overlapping_metadata(
        self,
    ) -> None:
        room = RoomInterval(1, 10, at(10), at(30), (human(),))
        bounded = ObservationGap(at(15), at(25), GapReason.WRITE_FAILURE, 1)
        open_gap = ObservationGap(at(20), None, GapReason.UNKNOWN, 1)
        gaps = [
            ObservationGap(at(0), at(10), GapReason.UNKNOWN, 1),
            bounded,
            open_gap,
            ObservationGap(at(30), at(40), GapReason.UNKNOWN, 1),
        ]

        parts = _split_at_gaps(room, gaps)

        self.assertEqual(
            [(part.started_at, part.ended_at, part.gaps) for part in parts],
            [
                (at(10), at(15), ()),
                (at(15), at(20), (bounded,)),
                (at(20), at(25), (bounded, open_gap)),
                (at(25), at(30), (open_gap,)),
            ],
        )
        self.assertTrue(all(part.states == room.states for part in parts))

    def test_gap_candidates_preserve_open_overlapping_and_zero_metadata(self) -> None:
        rooms = [
            RoomInterval(1, 10, at(n), at(n + 10), (human(),))
            for n in range(0, 100, 10)
        ]
        for trial in range(100):
            gaps: list[ObservationGap] = []
            for index in range(20):
                start = (trial * 37 + index * 17) % 120 - 10
                end = (
                    None
                    if trial % 3 == 0
                    else at(start + (trial * 13 + index * 7) % 50)
                )
                gaps.append(ObservationGap(at(start), end, GapReason.UNKNOWN, 1))
            gaps.reverse()
            expected = [part for room in rooms for part in _split_at_gaps(room, gaps)]
            self.assertEqual(list(_split_rooms(rooms, gaps)), expected)
