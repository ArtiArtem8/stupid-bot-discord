"""Process-owned derived voice state; SQLite remains the durable authority."""

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from typing import Literal

from stupidbot.common.asyncio import run_in_thread
from stupidbot.features.voice.facts import CommittedVoiceBatch, VoiceJournalRecord
from stupidbot.features.voice.repository import VoiceCommit, VoiceRepository
from stupidbot.features.voice.timeline import (
    VoiceReplayState,
    VoiceTimeline,
    affected_scopes,
)

logger = logging.getLogger(__name__)
type AnalyticsStatus = Literal[
    "ready", "updating", "recovering", "unavailable", "closed"
]


class AnalyticsUnavailableError(RuntimeError):
    """No current snapshot can be published while recovery is pending."""


@dataclass(frozen=True, slots=True)
class AnalysisSnapshot:
    """Immutable analytical view with a conservative invalidation version.

    Compare versions only within the same owner and scope. A new version may
    describe the same timeline.
    """

    timeline: VoiceTimeline
    version: int


class VoiceAnalytics:
    """Serialize runtime commits, replay mutation and stable snapshot publication.

    Restore before starting producers. Journal reloads reuse this owner. A
    failed derived update never changes the outcome of a confirmed SQL write.
    Close after draining the journal and before disposing the shared database.
    Independent writers to the runtime voice tables are not supported.
    """

    def __init__(self, repository: VoiceRepository) -> None:
        self._repository = repository
        self._lock = asyncio.Lock()
        self._state: VoiceReplayState | None = None
        self._applying = False
        self._cutoff = VoiceCommit(0, 0)
        self._version = 0
        self._shared_version = 0
        self._guild_versions: dict[int, int] = {}
        self._recovery: asyncio.Task[None] | None = None
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None
        self._snapshots: OrderedDict[int | None, AnalysisSnapshot] = OrderedDict()

    @property
    def status(self) -> AnalyticsStatus:
        """Distinguish normal committed updates from unavailable or recovering state."""
        if self._closed:
            return "closed"
        if self._state is not None:
            return "ready"
        if self._recovery is not None and not self._recovery.done():
            return "recovering"
        if self._applying:
            return "updating"
        return "unavailable"

    async def start(self) -> None:
        """Restore once before collection; propagate startup failures."""
        if self._closed:
            raise AnalyticsUnavailableError("Voice analytics is closed")
        if self._state is None:
            await asyncio.shield(self._recover())

    def _recover(self) -> asyncio.Task[None]:
        if self._recovery is None or self._recovery.done():
            self._recovery = asyncio.create_task(self._rebuild(), name="voice-recovery")
            self._recovery.add_done_callback(self._recovery_finished)
        return self._recovery

    @staticmethod
    def _recovery_finished(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Voice analytics recovery failed; next request may retry")
            logger.debug("Voice recovery traceback", exc_info=task.exception())

    async def _load_replay(
        self, published_id: int
    ) -> tuple[VoiceReplayState, VoiceCommit, set[int | None]]:
        history = await self._repository.history()

        def replay() -> tuple[VoiceReplayState, VoiceCommit, set[int | None]]:
            return (
                VoiceReplayState(history.batches),
                history.cutoff,
                affected_scopes(history.batches, after_record_id=published_id),
            )

        return await run_in_thread(replay)

    async def _rebuild(self) -> None:
        published_id = self._cutoff.last_record_id
        state, cutoff, scopes = await self._load_replay(published_id)
        async with self._lock:
            # Exclude commits while catching up and publishing one consistent cutoff.
            tail = await self._repository.history(after_record_id=cutoff.last_record_id)
            appended = await run_in_thread(partial(state.apply_many, tail.batches))
            if appended is None:
                state, cutoff, scopes = await self._load_replay(published_id)
            else:
                cutoff = tail.cutoff
                scopes.update(appended)
            if not self._closed:
                self._publish(state, cutoff, scopes)
                logger.info(
                    "Voice analytics restored: revision=%d record_id=%d",
                    self._cutoff.revision,
                    self._cutoff.last_record_id,
                )

    def _publish(
        self, state: VoiceReplayState, cutoff: VoiceCommit, scopes: set[int | None]
    ) -> None:
        if scopes:
            self._version += 1
            if None in scopes:
                self._shared_version = self._version
                self._guild_versions.clear()
            else:
                for guild in scopes:
                    if guild is not None:
                        self._guild_versions[guild] = self._version
        self._cutoff = cutoff
        self._state = state

    async def append(self, batch_id: str, records: Sequence[VoiceJournalRecord]) -> int:
        """Persist journal work, then update RAM without changing durable success."""
        facts = tuple(records)
        async with self._lock:
            if self._closed:
                raise AnalyticsUnavailableError("Voice analytics is closed")
            try:
                committed = await self._repository.append_batch(batch_id, facts)
            except BaseException:
                # An interrupted commit can have an unknown durable outcome.
                self._state = None
                raise
            await self._apply_committed(
                committed,
                CommittedVoiceBatch(batch_id, facts, committed.last_record_id),
            )
            return committed.revision

    async def _apply_committed(
        self,
        committed: VoiceCommit,
        batch: CommittedVoiceBatch,
    ) -> None:
        if committed.revision <= self._cutoff.revision:
            return
        state, self._state = self._state, None
        self._applying = state is not None
        try:
            if state is not None and committed.revision == self._cutoff.revision + 1:
                scopes = await run_in_thread(partial(state.apply_many, (batch,)))
                if scopes is not None:
                    self._publish(state, committed, scopes)
        except Exception:
            logger.warning(
                "Voice facts committed but analytics needs recovery: revision=%d",
                committed.revision,
            )
            logger.debug("Voice apply traceback", exc_info=True)
        finally:
            self._applying = False
            if self._state is None and not self._closed:
                self._recover()

    async def snapshot(self, guild_id: int | None = None) -> AnalysisSnapshot:
        """Read RAM only; reject dirty state and trigger one owned recovery."""
        async with self._lock:
            if self._closed:
                raise AnalyticsUnavailableError("Voice analytics is closed")
            if self._state is None:
                self._recover()
                raise AnalyticsUnavailableError("Voice analytics is recovering")
            version = (
                self._version
                if guild_id is None
                else self._guild_versions.get(guild_id, self._shared_version)
            )
            cached = self._snapshots.get(guild_id)
            if cached is not None and cached.version == version:
                self._snapshots.move_to_end(guild_id)
                return cached
            timeline = await run_in_thread(partial(self._state.snapshot, guild_id))
            snapshot = AnalysisSnapshot(timeline, version)
            self._snapshots[guild_id] = snapshot
            self._snapshots.move_to_end(guild_id)
            if len(self._snapshots) > 8:
                self._snapshots.popitem(last=False)
            return snapshot

    async def close(self) -> None:
        """Close admission and join workers, including cancelled startup recovery."""
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._drain())
        await asyncio.shield(self._close_task)

    async def _drain(self) -> None:
        if self._recovery is not None:
            await asyncio.gather(self._recovery, return_exceptions=True)
        async with self._lock:
            self._state = None
            self._snapshots.clear()
