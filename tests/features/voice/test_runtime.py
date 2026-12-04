"""Commit/publication interleavings against a disposable real SQLite database."""

import asyncio
import unittest
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import override
from unittest.mock import patch
from zoneinfo import ZoneInfo

from sqlalchemy import event, text

from stupidbot.common.asyncio import run_in_thread
from stupidbot.features.voice import runtime
from stupidbot.features.voice.facts import (
    CommittedVoiceBatch,
    GapReason,
    ObservationGap,
    VoiceCheckpoint,
    VoiceJournalRecord,
    VoiceLifecycle,
    VoiceSnapshot,
)
from stupidbot.features.voice.journal import VoiceJournal
from stupidbot.features.voice.repository import (
    VoiceCommit,
    VoiceHistory,
    VoiceRepository,
)
from stupidbot.features.voice.runtime import AnalyticsUnavailableError, VoiceAnalytics
from stupidbot.features.voice.timeline import (
    ObservationInterval,
    VoiceReplayState,
)
from tests.features.voice.fixtures import at, human, raw_records, record
from tests.storage.fixtures import temporary_database


class TestVoiceAnalytics(unittest.IsolatedAsyncioTestCase):
    @override
    async def asyncSetUp(self) -> None:
        _, self.database = await temporary_database(self)
        self.store = VoiceRepository(self.database)
        self.initial = record(0, VoiceSnapshot((human(),)))
        await self.store.append("initial", [self.initial])
        self.analytics = VoiceAnalytics(self.store)
        self.addAsyncCleanup(self.analytics.close)
        await self.analytics.start()

    async def test_unrelated_wall_inversion_keeps_scoped_coverage(self) -> None:
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        for boot, wall in (("a", 100), ("b", 200)):
            await store.append(
                boot,
                [
                    record(wall, VoiceLifecycle(), boot=boot, guild=None, sequence=1),
                    record(wall, VoiceSnapshot(()), boot=boot, sequence=2),
                    record(wall + 10, VoiceCheckpoint(), boot=boot, sequence=3),
                ],
            )
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        expected = (
            ObservationInterval(1, at(100), at(110)),
            ObservationInterval(1, at(200), at(210)),
        )
        before = await analytics.snapshot(1)
        self.assertEqual(before.timeline.coverage, expected)

        late = record(50, VoiceSnapshot(()), boot="b", guild=2, sequence=4)
        await analytics.append("inversion", [replace(late, monotonic=220)])
        await analytics.start()
        after = await analytics.snapshot(1)
        self.assertEqual(after.timeline.coverage, expected)
        self.assertEqual(after.version, before.version)
        rebuilt = VoiceAnalytics(store)
        self.addAsyncCleanup(rebuilt.close)
        await rebuilt.start()
        self.assertEqual((await rebuilt.snapshot(1)).timeline, after.timeline)

    async def test_imported_tail_can_change_the_order_for_other_guilds(self) -> None:
        await self.analytics.append("a-end", [record(10, VoiceCheckpoint())])
        await self.analytics.append(
            "b",
            [
                record(20, VoiceLifecycle(), boot="b", guild=None),
                record(20, VoiceSnapshot(()), boot="b", sequence=201),
                record(30, VoiceCheckpoint(), boot="b"),
            ],
        )
        await self.analytics.start()
        before = await self.analytics.snapshot(1)
        self.assertEqual(
            before.timeline.coverage,
            (
                ObservationInterval(1, at(0), at(10)),
                ObservationInterval(1, at(20), at(30)),
            ),
        )

        # A tagged row changes the shared epoch order even though its guild is 2.
        await self.analytics.append(
            "import:fixture:0", [record(40, VoiceSnapshot(()), boot="b", guild=2)]
        )
        await self.analytics.start()
        after = await self.analytics.snapshot(1)
        self.assertGreater(after.version, before.version)
        self.assertEqual(after.timeline.coverage, ())
        self.assertIn(
            ObservationGap(at(0), None, GapReason.PROCESS_RESTART, 1, False),
            after.timeline.gaps,
        )

    async def test_incremental_replay_uses_utc_across_a_clock_fold(self) -> None:
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        zone = ZoneInfo("America/New_York")
        first = datetime(2026, 11, 1, 1, 45, tzinfo=zone)
        second = datetime(2026, 11, 1, 1, 15, tzinfo=zone, fold=1)
        await store.append(
            "first", [replace(record(0, VoiceSnapshot(())), observed_at=first)]
        )
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        checkpoint = replace(record(1800, VoiceCheckpoint()), observed_at=second)
        with patch.object(store, "history", side_effect=AssertionError("Full read")):
            await analytics.append("second", [checkpoint])
            tail = await analytics.snapshot(1)
        self.assertEqual(checkpoint.observed_at.isoformat(), second.isoformat())
        self.assertEqual(
            tail.timeline.coverage,
            (
                ObservationInterval(
                    1,
                    datetime(2026, 11, 1, 5, 45, tzinfo=UTC),
                    datetime(2026, 11, 1, 6, 15, tzinfo=UTC),
                ),
            ),
        )
        replay = VoiceAnalytics(store)
        self.addAsyncCleanup(replay.close)
        await replay.start()
        self.assertEqual((await replay.snapshot(1)).timeline, tail.timeline)

    async def test_fast_append_retry_and_snapshot_do_not_read_history(self) -> None:
        before = await self.analytics.snapshot(1)
        other = await self.analytics.snapshot(2)
        fact = record(10, VoiceCheckpoint())
        with patch.object(
            self.store, "history", side_effect=AssertionError("Full read")
        ):
            revision = await self.analytics.append("next", [fact])
            self.assertEqual(await self.analytics.append("next", [fact]), revision)
            after = await self.analytics.snapshot(1)
            self.assertEqual(
                after.timeline.coverage, (ObservationInterval(1, at(0), at(10)),)
            )
            self.assertGreater(after.version, before.version)
            self.assertEqual(before.timeline.rooms, ())
            self.assertEqual(await self.analytics.snapshot(2), other)
        self.assertEqual(len(raw_records(await self.store.history())), 2)

    async def test_identical_checkpoint_clocks_advance_only_the_commit(self) -> None:
        original = record(10, VoiceCheckpoint())
        first = await self.analytics.append("checkpoint", [original])
        before = await self.analytics.snapshot(1)
        second = await self.analytics.append(
            "repeated-clocks", [replace(original, sequence=original.sequence + 1)]
        )
        self.assertGreater(second, first)
        self.assertEqual((await self.store.history()).cutoff.revision, second)
        self.assertIs(await self.analytics.snapshot(1), before)

    async def test_old_local_sequence_cannot_move_a_confirmed_opening(self) -> None:
        await self.analytics.append(
            "start-b",
            [
                record(300, VoiceSnapshot(()), boot="b", guild=2, sequence=20),
                record(10, VoiceCheckpoint()),
            ],
        )
        await self.analytics.start()
        await self.analytics.append(
            "start-c",
            [
                record(200, VoiceLifecycle(), boot="c", guild=None),
                record(200, VoiceSnapshot(()), boot="c", sequence=2001),
                record(210, VoiceCheckpoint(), boot="c"),
                record(300, VoiceLifecycle(), boot="b", guild=None, sequence=10),
                record(310, VoiceSnapshot(()), boot="b", sequence=30),
                record(320, VoiceCheckpoint(), boot="b", sequence=40),
            ],
        )
        await self.analytics.start()
        before = await self.analytics.snapshot(1)
        self.assertEqual(
            before.timeline.coverage,
            (
                ObservationInterval(1, at(0), at(10)),
                ObservationInterval(1, at(200), at(210)),
                ObservationInterval(1, at(310), at(320)),
            ),
        )
        await self.analytics.append(
            "older-local",
            [record(290, VoiceSnapshot(()), boot="b", guild=2, sequence=5)],
        )
        await self.analytics.start()
        self.assertIs(await self.analytics.snapshot(1), before)
        self.assertEqual(
            VoiceReplayState((await self.store.history()).batches).snapshot(1),
            before.timeline,
        )

    async def test_committed_apply_reports_updating_until_publication(self) -> None:
        applying, release = asyncio.Event(), asyncio.Event()
        fact = record(10, VoiceCheckpoint())

        async def pause[T](operation: Callable[[], T]) -> T:
            applying.set()
            await release.wait()
            return await run_in_thread(operation)

        with patch.object(runtime, "run_in_thread", side_effect=pause):
            writing = asyncio.create_task(self.analytics.append("next", [fact]))
            try:
                await applying.wait()
                self.assertEqual(self.analytics.status, "updating")
            finally:
                release.set()
                await writing

        self.assertEqual(self.analytics.status, "ready")
        snapshot = await self.analytics.snapshot()
        self.assertEqual(
            snapshot.timeline.coverage, (ObservationInterval(1, at(0), at(10)),)
        )

    async def test_failed_recovery_stays_unavailable_during_next_sql_append(
        self,
    ) -> None:
        fact = record(10, VoiceCheckpoint())
        with patch.object(self.store, "append_batch", side_effect=OSError("unknown")):
            with self.assertRaises(OSError):
                await self.analytics.append("failed", [fact])
        with (
            patch.object(self.store, "history", side_effect=OSError("unavailable")),
            self.assertLogs(runtime.logger, level="WARNING"),
        ):
            with self.assertRaises(OSError):
                await self.analytics.start()
        self.assertEqual(self.analytics.status, "unavailable")

        committing, release = asyncio.Event(), asyncio.Event()
        append_batch = self.store.append_batch

        async def pause(
            token: str, records: Sequence[VoiceJournalRecord]
        ) -> VoiceCommit:
            committing.set()
            await release.wait()
            return await append_batch(token, records)

        with patch.object(self.store, "append_batch", side_effect=pause):
            writing = asyncio.create_task(self.analytics.append("next", [fact]))
            try:
                await committing.wait()
                self.assertEqual(self.analytics.status, "unavailable")
            finally:
                release.set()
                await writing

        await self.analytics.start()
        self.assertEqual(self.analytics.status, "ready")

    async def test_ready_snapshot_executes_no_sql(self) -> None:
        statements: list[str] = []

        def traced(
            _c: object, _cu: object, sql: str, _p: object, _ctx: object, _many: object
        ) -> None:
            statements.append(sql)

        event.listen(self.database.engine.sync_engine, "before_cursor_execute", traced)
        try:
            await self.analytics.snapshot(1)
            await self.analytics.snapshot()
        finally:
            event.remove(
                self.database.engine.sync_engine, "before_cursor_execute", traced
            )
        self.assertEqual(statements, [])

    async def test_snapshot_cache_keeps_only_recent_scopes(self) -> None:
        first = await self.analytics.snapshot(1)
        self.assertIs(await self.analytics.snapshot(1), first)
        for guild in range(2, 10):
            await self.analytics.snapshot(guild)
        rebuilt = await self.analytics.snapshot(1)
        self.assertEqual(rebuilt, first)
        self.assertIsNot(rebuilt, first)

    async def test_scoped_and_global_late_gaps_invalidate_affected_snapshots(
        self,
    ) -> None:
        await self.analytics.append(
            "establish-other", [record(0, VoiceSnapshot(()), guild=2, sequence=1)]
        )
        await self.analytics.start()
        await self.analytics.append(
            "horizon", [record(10, VoiceCheckpoint(), guild=None)]
        )
        first = await self.analytics.snapshot(1)
        second = await self.analytics.snapshot(2)

        await self.analytics.append(
            "scoped-loss",
            [record(12, ObservationGap(at(5), at(7), GapReason.WRITE_FAILURE, 1))],
        )
        scoped = await self.analytics.snapshot(1)
        self.assertGreater(scoped.version, first.version)
        self.assertEqual(
            scoped.timeline.coverage, (ObservationInterval(1, at(0), at(5)),)
        )
        self.assertEqual(await self.analytics.snapshot(2), second)

        await self.analytics.append(
            "shared-loss",
            [
                record(
                    16,
                    ObservationGap(at(2), at(4), GapReason.WRITE_FAILURE),
                    guild=None,
                )
            ],
        )
        rebuilt = VoiceAnalytics(self.store)
        self.addAsyncCleanup(rebuilt.close)
        await rebuilt.start()
        for guild, previous in ((1, scoped), (2, second)):
            fresh = await self.analytics.snapshot(guild)
            self.assertGreater(fresh.version, previous.version)
            self.assertEqual(
                fresh.timeline.coverage, (ObservationInterval(guild, at(0), at(2)),)
            )
            self.assertEqual(
                fresh.timeline,
                (await rebuilt.snapshot(guild)).timeline,
            )
        self.assertEqual(
            first.timeline.coverage, (ObservationInterval(1, at(0), at(10)),)
        )

    async def test_mixed_history_ignores_import_row_order_and_live_backdating(
        self,
    ) -> None:
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        # Import traversed files by scope. B's first SQL ID is older than A's.
        await store.append(
            "import:fixture:0",
            [
                record(wall + delta, fact, boot=boot)
                for boot, wall in (("b", 200), ("a", 100))
                for delta, fact in ((0, VoiceSnapshot(())), (10, VoiceCheckpoint()))
            ],
        )
        await store.append(
            "native",
            [
                record(300, VoiceLifecycle(), boot="c", guild=None),
                record(300, VoiceSnapshot(()), boot="c", sequence=3001),
                record(310, VoiceCheckpoint(), boot="c"),
            ],
        )
        analytics = VoiceAnalytics(store)
        self.addAsyncCleanup(analytics.close)
        await analytics.start()
        expected = tuple(
            ObservationInterval(1, at(wall), at(wall + 10)) for wall in (100, 200, 300)
        )
        before = await analytics.snapshot(1)
        self.assertEqual(before.timeline.coverage, expected)

        backdated = record(50, VoiceSnapshot(()), guild=2, boot="b", sequence=2200)
        await analytics.append("native-tail", [replace(backdated, monotonic=220)])
        await analytics.start()
        self.assertEqual(await analytics.snapshot(1), before)

    async def test_recovery_and_new_owner_cannot_reuse_old_snapshot(self) -> None:
        first = await self.analytics.snapshot(1)
        append = self.store.append_batch

        async def unknown_after_commit(
            token: str, records: Sequence[VoiceJournalRecord]
        ) -> VoiceCommit:
            await append(token, records)
            raise OSError("unknown")

        with patch.object(self.store, "append_batch", side_effect=unknown_after_commit):
            with self.assertRaises(OSError):
                await self.analytics.append("unknown", [record(10, VoiceCheckpoint())])
        with self.assertRaises(AnalyticsUnavailableError):
            await self.analytics.snapshot(1)
        await self.analytics.start()
        recovered = await self.analytics.snapshot(1)
        self.assertGreater(recovered.version, first.version)
        self.assertEqual(
            recovered.timeline.coverage, (ObservationInterval(1, at(0), at(10)),)
        )
        await self.analytics.close()
        with self.assertRaises(AnalyticsUnavailableError):
            await self.analytics.snapshot(1)
        replacement = VoiceAnalytics(self.store)
        self.addAsyncCleanup(replacement.close)
        await replacement.start()
        self.assertEqual((await replacement.snapshot(1)).timeline, recovered.timeline)

    async def test_apply_failure_preserves_journal_success_and_recovery(self) -> None:
        original = VoiceReplayState.apply_many

        before_other = await self.analytics.snapshot(2)

        def fail_nonempty(
            state: VoiceReplayState, batches: Sequence[CommittedVoiceBatch]
        ) -> set[int | None] | None:
            scopes = original(state, batches)
            if batches:
                raise ValueError("derived state failure")
            return scopes

        journal = VoiceJournal(self.analytics)
        with patch.object(VoiceReplayState, "apply_many", new=fail_nonempty):
            with self.assertLogs("stupidbot.features.voice.runtime", level="WARNING"):
                journal.start()
                journal.submit(record(10, VoiceCheckpoint()))
                await journal.close()
        self.assertEqual(journal.counts.persisted, 1)
        self.assertEqual(journal.counts.failed, 0)
        await self.analytics.start()
        self.assertEqual(
            (await self.analytics.snapshot()).timeline.coverage,
            (ObservationInterval(1, at(0), at(10)),),
        )
        self.assertIs(await self.analytics.snapshot(2), before_other)

    async def test_commit_during_rebuild_is_caught_up_before_publication(self) -> None:
        await self._commit_during_rebuild(record(20, VoiceCheckpoint()))

    async def test_unsafe_commit_during_rebuild_uses_final_full_cutoff(self) -> None:
        await self._commit_during_rebuild(record(20, VoiceSnapshot(()), boot="new"))

    async def _commit_during_rebuild(self, late_fact: VoiceJournalRecord) -> None:
        await self.analytics.close()
        self.assertEqual(self.analytics.status, "closed")
        analytics = VoiceAnalytics(self.store)
        self.assertEqual(analytics.status, "unavailable")
        self.addAsyncCleanup(analytics.close)
        self.analytics = analytics
        loaded, release = asyncio.Event(), asyncio.Event()
        history = self.store.history
        calls = 0

        async def pause(*, after_record_id: int = 0) -> VoiceHistory:
            nonlocal calls
            result = await history(after_record_id=after_record_id)
            calls += 1
            if calls == 1:
                loaded.set()
                await release.wait()
            return result

        with patch.object(self.store, "history", side_effect=pause):
            starting = asyncio.create_task(analytics.start())
            await loaded.wait()
            self.assertEqual(analytics.status, "recovering")
            with self.assertRaises(AnalyticsUnavailableError):
                await analytics.snapshot(1)
            await analytics.append(f"late-{late_fact.boot_id}", [late_fact])
            release.set()
            await starting
        self.assertEqual(analytics.status, "ready")
        expected = await history()
        result = await analytics.snapshot()
        self.assertEqual(result.timeline, VoiceReplayState(expected.batches).snapshot())

    async def test_cancellation_after_sql_commit_invalidates_then_recovers(
        self,
    ) -> None:
        committed, release = asyncio.Event(), asyncio.Event()
        append = self.store.append_batch

        async def interrupted(
            token: str, records: Sequence[VoiceJournalRecord]
        ) -> VoiceCommit:
            receipt = await append(token, records)
            committed.set()
            await release.wait()
            return receipt

        with patch.object(self.store, "append_batch", side_effect=interrupted):
            writing = asyncio.create_task(
                self.analytics.append("ambiguous", [record(10, VoiceCheckpoint())])
            )
            await committed.wait()
            writing.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await writing
        with self.assertRaises(AnalyticsUnavailableError):
            await self.analytics.snapshot(1)
        await self.analytics.start()
        restored = await self.analytics.snapshot(1)
        await self.analytics.append("ambiguous", [record(10, VoiceCheckpoint())])
        self.assertEqual(await self.analytics.snapshot(1), restored)
        self.assertEqual(
            restored.timeline.coverage, (ObservationInterval(1, at(0), at(10)),)
        )
        self.assertEqual(len(raw_records(await self.store.history())), 2)

    async def test_noncontiguous_record_ids_and_restart(self) -> None:
        _, database = await temporary_database(self)
        store = VoiceRepository(database)
        await store.append("shared", [record(0, VoiceCheckpoint(), guild=None)])
        async with database.transaction() as connection:
            await connection.execute(
                text("UPDATE voice_records SET record_id=100 WHERE record_id=1")
            )
        initial = await store.history()
        self.assertEqual(initial.cutoff.last_record_id, 100)
        receipt = await store.append_batch(
            "guild", [record(1, VoiceSnapshot((human(),)))]
        )
        tail = await store.history(after_record_id=100)
        self.assertEqual(len(raw_records(tail)), 1)
        self.assertGreater(receipt.last_record_id, 100)
        for _ in range(2):
            analytics = VoiceAnalytics(store)
            try:
                await analytics.start()
                self.assertEqual(
                    (await analytics.snapshot()).timeline,
                    VoiceReplayState((await store.history()).batches).snapshot(),
                )
                await analytics.append("checkpoint", [record(10, VoiceCheckpoint())])
            finally:
                await analytics.close()

    async def test_cancelled_start_and_repeated_close_drain_recovery(self) -> None:
        await self.analytics.close()
        analytics = VoiceAnalytics(self.store)
        entered, release = asyncio.Event(), asyncio.Event()
        history = self.store.history

        async def hold(*, after_record_id: int = 0) -> VoiceHistory:
            entered.set()
            await release.wait()
            return await history(after_record_id=after_record_id)

        with patch.object(self.store, "history", side_effect=hold):
            start = asyncio.create_task(analytics.start())
            await entered.wait()
            start.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await start
            first = asyncio.create_task(analytics.close())
            second = asyncio.create_task(analytics.close())
            scheduled = asyncio.Event()
            asyncio.get_running_loop().call_soon(scheduled.set)
            await scheduled.wait()
            self.assertFalse(first.done())
            self.assertFalse(second.done())
            release.set()
            await asyncio.gather(first, second)
        with self.assertRaises(AnalyticsUnavailableError):
            await analytics.snapshot()
