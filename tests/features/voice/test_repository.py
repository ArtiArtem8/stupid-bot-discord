"""SQLite voice facts preserve replay, nullable flags and batch idempotency."""

import asyncio
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import override

from sqlalchemy import select

from stupidbot.common.asyncio import run_in_thread
from stupidbot.features.voice.discord.collector_cog import normalize_voice_state
from stupidbot.features.voice.facts import (
    GapReason,
    ObservationGap,
    VoiceCheckpoint,
    VoiceLifecycle,
    VoiceObservation,
    VoiceSnapshot,
    VoiceStateSnapshot,
)
from stupidbot.features.voice.journal import Submission, VoiceJournal
from stupidbot.features.voice.repository import VoiceRepository
from stupidbot.features.voice.runtime import VoiceAnalytics
from stupidbot.features.voice.timeline import ObservationInterval, VoiceReplayState
from stupidbot.storage.database import Database, migrate, open_engine
from stupidbot.storage.schema import voice_batches
from tests.features.voice.fixtures import at, human, raw_records, record


class TestVoiceRepository(unittest.IsolatedAsyncioTestCase):
    @override
    async def asyncSetUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "voice.sqlite"
        await run_in_thread(lambda: migrate(self.path))
        self.database = Database(open_engine(self.path))
        self.addAsyncCleanup(self.database.close)
        self.store = VoiceRepository(self.database)
        self.analytics = VoiceAnalytics(self.store)
        self.addAsyncCleanup(self.analytics.close)
        await self.analytics.start()

    async def test_round_trip_and_equal_sequence_gap_preserve_timeline(self) -> None:
        state = VoiceStateSnapshot(
            1,
            10,
            is_bot=None,
            self_mute=True,
            self_deaf=False,
            server_mute=None,
            server_deaf=True,
            self_stream=True,
            self_video=False,
            suppress=False,
            requested_to_speak_at=at(1),
            session_id="s",
            afk=None,
        )
        facts = (
            record(0, VoiceLifecycle(), guild=None),
            record(1, VoiceSnapshot((state,))),
            record(2, VoiceObservation(human(2))),
            record(2, ObservationGap(at(2), None, GapReason.WRITER_OVERFLOW, 1)),
            record(3, VoiceCheckpoint(), guild=None),
            record(4, VoiceSnapshot(())),
            record(5, VoiceLifecycle(stopped=True), guild=None),
        )
        revision = await self.store.append("one", facts)
        snapshot = await self.store.history()
        restored = raw_records(snapshot)
        self.assertEqual(restored, facts)
        timeline = VoiceReplayState(snapshot.batches).snapshot()
        self.assertIn(
            ObservationGap(at(2), at(4), GapReason.WRITER_OVERFLOW, 1),
            timeline.gaps,
        )
        self.assertEqual(timeline.rooms[0].states, (state,))
        self.assertEqual(await self.store.append("one", facts), revision)
        self.assertEqual(await self.store.history(), snapshot)
        changed_state = replace(state, self_mute=False)
        changed_snapshot = replace(facts[1], fact=VoiceSnapshot((changed_state,)))
        for change, retry in (
            ("missing record", facts[:-1]),
            ("changed flag", (facts[0], changed_snapshot, *facts[2:])),
            ("reordered records", (*facts[:2], facts[3], facts[2], *facts[4:])),
        ):
            with self.subTest(change=change):
                with self.assertRaisesRegex(ValueError, "different content"):
                    await self.store.append("one", retry)
                self.assertEqual(await self.store.history(), snapshot)

    async def test_raised_hands_from_both_local_folds_survive_sqlite_and_replay(
        self,
    ) -> None:
        before, after = (
            normalize_voice_state(
                {"user_id": "1", "channel_id": "10", "request_to_speak_timestamp": iso}
            )
            for iso in (
                "2025-11-02T01:15:00.123456-04:00",
                "2025-11-02T01:15:00.123456-05:00",
            )
        )
        facts = (
            record(0, VoiceSnapshot((before,))),
            record(5, VoiceObservation(after)),
            record(10, VoiceCheckpoint()),
        )
        revision = await self.store.append("raised-hands", facts)
        history = await self.store.history()
        restored = raw_records(history)
        self.assertEqual(restored, facts)
        self.assertEqual(await self.store.append("raised-hands", restored), revision)
        self.assertEqual(await self.store.history(), history)
        timeline = VoiceReplayState(history.batches).snapshot(1)
        self.assertEqual(
            [
                (room.started_at, room.ended_at, room.states[0].requested_to_speak_at)
                for room in timeline.rooms
            ],
            [
                (at(0), at(5), datetime(2025, 11, 2, 5, 15, 0, 123456, tzinfo=UTC)),
                (at(5), at(10), datetime(2025, 11, 2, 6, 15, 0, 123456, tzinfo=UTC)),
            ],
        )

    async def test_equal_sequence_loss_masks_snapshot_even_if_committed_first(
        self,
    ) -> None:
        gap = ObservationGap(at(5), None, GapReason.WRITE_FAILURE, 1)
        facts = (
            record(0, VoiceSnapshot(())),
            record(5, gap),
            record(5, VoiceSnapshot(())),
            record(10, VoiceCheckpoint()),
            record(15, VoiceSnapshot(())),
            record(20, VoiceCheckpoint()),
        )
        await self.analytics.append("equal-sequence", facts)
        await self.analytics.start()
        history = await self.store.history()
        self.assertEqual(raw_records(history), facts)
        timeline = (await self.analytics.snapshot(1)).timeline
        self.assertEqual(
            timeline.coverage,
            (
                ObservationInterval(1, at(0), at(5)),
                ObservationInterval(1, at(15), at(20)),
            ),
        )

    async def test_shared_channel_rosters_replay_like_live_analytics(self) -> None:
        first = (human(7, 10), human(3, 20), human(5, 10))
        second = (human(5, 20), human(7, 10), human(3, 20))
        facts = (
            record(0, VoiceSnapshot(first)),
            record(5, VoiceSnapshot(second)),
            record(10, VoiceSnapshot(())),
        )
        await self.analytics.append("initial", facts[:1])
        await self.analytics.start()
        await self.analytics.append("changes", facts[1:])
        live = await self.analytics.snapshot(1)
        self.assertTrue(live.timeline.rooms)

        history = await self.store.history()
        self.assertEqual(raw_records(history), facts)
        self.assertEqual(VoiceReplayState(history.batches).snapshot(1), live.timeline)

    async def test_history_tail_preserves_batch_provenance_and_frontier(self) -> None:
        first = record(0, VoiceSnapshot((human(),)))
        second = record(5, VoiceCheckpoint(), guild=None)
        commit = await self.store.append_batch("import:fixture:0", (first, second))
        before_last = await self.store.history(
            after_record_id=commit.last_record_id - 1
        )
        self.assertEqual(before_last.cutoff, commit)
        self.assertEqual(raw_records(before_last), (second,))
        self.assertEqual(before_last.batches[0].batch_id, "import:fixture:0")
        self.assertEqual(before_last.batches[0].last_record_id, commit.last_record_id)

    async def test_failed_states_roll_back_envelopes_batch_and_revision(self) -> None:
        # First establish channel 10 in guild 1, then reject reuse by guild 2.
        await self.store.append("good", [record(0, VoiceSnapshot((human(),)))])
        before = await self.store.history()
        with self.assertRaises(ValueError):
            await self.store.append(
                "bad", [record(1, VoiceSnapshot((human(),)), guild=2)]
            )
        self.assertEqual(await self.store.read_all(2), ())
        self.assertEqual(await self.store.history(), before)
        async with self.database.transaction() as connection:
            self.assertIsNone(
                await connection.scalar(
                    select(voice_batches.c.batch_id).where(
                        voice_batches.c.batch_id == "bad"
                    )
                )
            )

    async def test_queue_close_drains_before_database_disposal(self) -> None:
        journal = VoiceJournal(self.analytics, batch_size=2)
        journal.start()
        facts = [
            record(0, VoiceSnapshot(())),
            record(10, VoiceCheckpoint(), guild=None),
        ]
        for fact in facts:
            self.assertEqual(journal.submit(fact), Submission.ACCEPTED)
        await journal.close()
        self.assertEqual(journal.counts.persisted, 2)
        self.assertEqual(journal.submit(facts[0]), Submission.CLOSED)
        snapshot = await self.store.history()
        self.assertEqual(raw_records(snapshot), tuple(facts))

    async def test_round_trip_preserves_member_order_and_asymmetric_flags(self) -> None:
        states = (
            VoiceStateSnapshot(
                7,
                10,
                is_bot=True,
                self_mute=False,
                self_deaf=None,
                server_mute=True,
                server_deaf=False,
                self_stream=None,
                self_video=True,
                suppress=None,
                afk=False,
                requested_to_speak_at=at(2),
                session_id="first",
            ),
            VoiceStateSnapshot(
                3,
                None,
                channel_known=False,
                is_bot=False,
                self_mute=None,
                self_deaf=True,
                server_mute=False,
                server_deaf=None,
                self_stream=True,
                self_video=False,
                suppress=True,
                afk=None,
            ),
        )
        fact = record(5, VoiceSnapshot(states, authoritative=False))
        await self.store.append("named", [fact])
        self.assertEqual(await self.store.read_all(1), (fact,))

    async def test_scope_and_day_filters_retain_order_duplicates_and_states(
        self,
    ) -> None:
        facts = (
            record(0, VoiceCheckpoint(), guild=None),
            record(1, VoiceObservation(human(1))),
            record(1, VoiceObservation(human(1))),
            record(2, VoiceSnapshot((human(2, 20),)), guild=2),
            record(86400, VoiceSnapshot((human(3),))),
            record(86401, VoiceCheckpoint(), guild=None),
        )
        await self.store.append("days", facts)
        self.assertEqual(await self.store.read_all(None), (facts[0], facts[5]))
        self.assertEqual(await self.store.read_all(1, at(0).date()), facts[1:3])
        self.assertEqual(
            await self.store.read_all(1, at(0).date() + timedelta(days=1)),
            (facts[4],),
        )
        self.assertEqual(await self.store.read_all(1), (facts[1], facts[2], facts[4]))
        self.assertEqual(raw_records(await self.store.history()), facts)
        self.assertEqual(await self.store.read_all(2), (facts[3],))
        self.assertEqual(await self.store.read_all(99), ())

    async def test_concurrent_batch_retries_publish_one_revision(self) -> None:
        facts = [record(0, VoiceSnapshot((human(),))), record(1, VoiceCheckpoint())]
        revisions = await asyncio.gather(
            *(self.store.append("same", facts) for _ in range(5))
        )
        self.assertEqual(len(set(revisions)), 1)
        self.assertEqual(await self.store.read_all(1), tuple(facts))

    async def test_cancelled_pool_reader_does_not_block_next_write(self) -> None:
        queued = asyncio.Event()

        async def read() -> None:
            queued.set()
            await self.store.history()

        async with self.database.transaction():
            task = asyncio.create_task(read())
            await queued.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        facts = [record(0, VoiceSnapshot(()))]
        await self.store.append("after-read", facts)
        self.assertEqual(await self.store.read_all(1), tuple(facts))
