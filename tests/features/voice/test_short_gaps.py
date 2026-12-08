import unittest
from dataclasses import replace
from fractions import Fraction

from stupidbot.features.voice.facts import (
    CommittedVoiceBatch,
    GapReason,
    ObservationGap,
    VoiceCheckpoint,
    VoiceLifecycle,
    VoiceObservation,
    VoiceSnapshot,
)
from stupidbot.features.voice.metrics.presence import presence
from stupidbot.features.voice.metrics.xp import VoiceXpPolicy
from stupidbot.features.voice.repository import VoiceRepository
from stupidbot.features.voice.runtime import VoiceAnalytics
from stupidbot.features.voice.scope import (
    TimeRange,
    VoiceScope,
    credited_rooms,
    observation_ranges,
)
from stupidbot.features.voice.timeline import VoiceReplayState
from tests.features.voice.fixtures import (
    at,
    build_timeline,
    human,
    reconnect_records,
    record,
)
from tests.storage.fixtures import temporary_database


class TestShortGaps(unittest.TestCase):
    def test_joint_midpoint_odd_microsecond_and_exact_cross_guild_rate(self) -> None:
        move = replace(human(1, 20), self_mute=True)
        start, end = 0.000002, 0.000009
        opening, anchor = reconnect_records(start, end, (move, human(2)), sequence=42)
        records = (
            record(
                0,
                VoiceSnapshot((replace(human(), self_mute=False), human(2))),
                sequence=10,
            ),
            record(0, VoiceSnapshot((human(1, 30),)), guild=2, sequence=20),
            replace(opening, sequence=30),
            # Guild 2 is alone in its own room from before the midpoint, so its
            # whole solo rate wins the muted right half of guild 1 globally.
            record(0.000004, VoiceSnapshot((human(1, 30),)), guild=2, sequence=41),
            anchor,
            record(end + 0.000002, VoiceCheckpoint(), guild=None, sequence=45),
        )
        timeline = build_timeline(records)
        gap_scope = VoiceScope(1, time_range=TimeRange(at(start), at(end)))
        rooms = credited_rooms(timeline, gap_scope)
        self.assertEqual(
            [(r.channel_id, r.started_at, r.ended_at, r.humans) for r in rooms],
            [
                (10, at(start), at(0.000005), (1, 2)),
                (10, at(0.000005), at(end), (2,)),
                (20, at(0.000005), at(end), (1,)),
            ],
        )
        self.assertEqual(
            {r.inferred_from for r in rooms},
            {timeline.inferred_coverage[0]},
        )
        self.assertEqual(
            observation_ranges(timeline, 1),
            (TimeRange(at(0), at(start)), TimeRange(at(end), at(end + 0.000002))),
        )
        policy = VoiceXpPolicy()
        award = policy.explain(timeline, 1, gap_scope)
        # Independent exact oracle for 3 us at 1200/h, then 4 us at 255/h.
        self.assertEqual(award.total, Fraction(3 * 1200 + 4 * 255, 3_600_000_000))
        self.assertEqual(award.mute_reduction, Fraction(4 * 45, 3_600_000_000))
        global_gap = VoiceScope(time_range=gap_scope.time_range)
        whole = policy.explain(timeline, 1, global_gap)
        self.assertEqual(whole.total, Fraction(3 * 1200 + 4 * 300, 3_600_000_000))
        self.assertEqual(whole.mute_reduction, 0)
        self.assertEqual(whole.solo_base, Fraction(1200, 3_600_000_000))
        for split in range(3, 9):
            with self.subTest(split=split):
                middle = at(split / 1_000_000)
                halves = (TimeRange(at(start), middle), TimeRange(middle, at(end)))
                totals = [
                    policy.calculate(timeline, 1, VoiceScope(time_range=part))
                    for part in halves
                ]
                self.assertEqual(sum(totals), whole.total)

        for split in range(2, len(records)):
            with self.subTest(batch_boundary=split):
                replay = VoiceReplayState(
                    (CommittedVoiceBatch("prefix", records[:split], split),)
                )
                self.assertIsNotNone(
                    replay.apply_many(
                        (CommittedVoiceBatch("suffix", records[split:], len(records)),)
                    )
                )
                self.assertEqual(replay.snapshot(), timeline)

    def test_incomplete_or_conflicting_evidence_does_not_fill_a_gap(self) -> None:
        initial = record(0, VoiceSnapshot((human(),)), sequence=1)
        opening, anchor = reconnect_records(60, 120, (human(),), sequence=10)
        writer_loss = record(
            120,
            ObservationGap(at(80), None, GapReason.WRITE_FAILURE),
            guild=None,
            sequence=12,
        )
        cases = {
            "no closing snapshot": (opening,),
            "unknown bot identity": (
                opening,
                replace(anchor, fact=VoiceSnapshot((replace(human(), is_bot=None),))),
            ),
            "contradictory bot identity": (
                opening,
                replace(anchor, fact=VoiceSnapshot((replace(human(), is_bot=True),))),
            ),
            "unknown flag opposite an active one": (
                opening,
                replace(
                    anchor, fact=VoiceSnapshot((replace(human(), self_deaf=True),))
                ),
            ),
            "restart": (
                opening,
                record(90, VoiceLifecycle(), guild=None, boot="two", sequence=1),
                replace(anchor, boot_id="two"),
            ),
            "restart without an opening record": (
                opening,
                replace(anchor, boot_id="two"),
            ),
            "known writer loss": (opening, writer_loss, replace(anchor, sequence=13)),
            "replayed update": (
                opening,
                record(90, VoiceObservation(human(1, 20)), sequence=11),
                replace(anchor, sequence=12),
            ),
            "inconsistent clocks": (opening, replace(anchor, monotonic=80)),
            "long": reconnect_records(60, 660.000001, (human(),), sequence=10),
        }
        for label, suffix in cases.items():
            with self.subTest(label=label):
                timeline = build_timeline((initial, *suffix))
                self.assertFalse(timeline.inferred_coverage)
                self.assertEqual(presence(timeline, 1).total_seconds, 60)

    def test_reconstructed_gap_continues_the_visit(self) -> None:
        timeline = build_timeline(
            (
                record(0, VoiceSnapshot((human(),)), sequence=1),
                *reconnect_records(60, 120, (human(),), sequence=10),
                record(180, VoiceCheckpoint(), sequence=20),
            )
        )
        result = presence(timeline, 1)
        self.assertEqual(result.session_count, 1)
        self.assertEqual(result.total_seconds, 180)

    def test_same_roster_fills_threshold_and_empty_roster_keeps_provenance(
        self,
    ) -> None:
        for states in ((human(),), ()):
            with self.subTest(states=states):
                timeline = build_timeline(
                    (
                        record(0, VoiceSnapshot(states), sequence=1),
                        *reconnect_records(60, 660, states, sequence=10),
                    )
                )
                self.assertEqual(len(timeline.inferred_coverage), 1)
                self.assertEqual(
                    len([r for r in timeline.rooms if r.inferred_from]), len(states)
                )
                self.assertEqual(presence(timeline, 1).total_seconds, 660 * len(states))


class TestShortGapPublication(unittest.IsolatedAsyncioTestCase):
    async def test_sqlite_late_observation_replaces_inferred_left_state_by_scope(
        self,
    ) -> None:
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        await store.append(
            "initial",
            (
                record(0, VoiceSnapshot((human(), human(2))), sequence=10),
                record(0, VoiceSnapshot(()), guild=2, sequence=20),
            ),
        )
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        opening, anchor = reconnect_records(
            60, 120, (human(1, 20), human(2)), sequence=40
        )
        for index, fact in enumerate((opening, anchor)):
            await analytics.append(f"gateway-{index}", (fact,))
        pinned = await analytics.snapshot(1)
        unrelated = await analytics.snapshot(2)
        self.assertEqual(
            pinned.timeline,
            VoiceReplayState((await store.history()).batches).snapshot(1),
        )
        scope = VoiceScope(1, time_range=TimeRange(at(60), at(120)))
        policy = VoiceXpPolicy()
        self.assertEqual(policy.calculate(pinned.timeline, 1, scope), Fraction(25, 2))

        # The authoritative source sequence places this observation before the
        # disconnect. Its late SQLite admission forces actual canonical replay.
        await analytics.append(
            "late-move", (record(30, VoiceObservation(human(1, 20)), sequence=30),)
        )
        await analytics.start()
        current = await analytics.snapshot(1)
        self.assertEqual(
            current.timeline,
            VoiceReplayState((await store.history()).batches).snapshot(1),
        )
        self.assertNotEqual(current.version, pinned.version)
        self.assertIs(await analytics.snapshot(2), unrelated)
        self.assertEqual(policy.calculate(current.timeline, 1, scope), Fraction(5))
        self.assertEqual(policy.calculate(pinned.timeline, 1, scope), Fraction(25, 2))
        self.assertEqual(presence(current.timeline, 1, scope).total_seconds, 60)

        # A later retrospective writer-loss fact can withdraw an inference
        # whose claimed trusted endpoints are no longer supported.
        await analytics.append(
            "loss",
            (
                record(
                    120,
                    ObservationGap(at(70), None, GapReason.WRITE_FAILURE),
                    guild=None,
                    sequence=43,
                ),
            ),
        )
        masked = await analytics.snapshot(1)
        self.assertFalse(masked.timeline.inferred_coverage)
        self.assertEqual(policy.calculate(masked.timeline, 1, scope), 0)
