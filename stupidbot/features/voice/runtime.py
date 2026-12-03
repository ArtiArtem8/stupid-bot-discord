"""Process-owned derived voice state; SQLite remains the durable authority."""

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from typing import Literal

from stupidbot.common.asyncio import run_in_thread
from stupidbot.features.voice.facts import VoiceJournalRecord
from stupidbot.features.voice.repository import (
    LEGACY_IMPORT_BATCH_PREFIX,
    VoiceCommit,
    VoiceRepository,
)
from stupidbot.features.voice.timeline import VoiceReplayState, VoiceTimeline

logger = logging.getLogger(__name__)
type AnalyticsStatus = Literal[
    "ready", "updating", "recovering", "unavailable", "closed"
]


class AnalyticsUnavailableError(RuntimeError):
    """No current snapshot can be published while recovery is pending."""


@dataclass(frozen=True, slots=True)
class AnalysisSnapshot:
    """Immutable analytical view and its scope version within one owner."""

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

    def _recover(self, previous: VoiceReplayState | None = None) -> asyncio.Task[None]:
        if self._recovery is None or self._recovery.done():
            self._recovery = asyncio.create_task(
                self._rebuild(previous), name="voice-recovery"
            )
            self._recovery.add_done_callback(self._recovery_finished)
        return self._recovery

    @staticmethod
    def _recovery_finished(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Voice analytics recovery failed; next request may retry")
            logger.debug("Voice recovery traceback", exc_info=task.exception())

    async def _load_replay(self) -> tuple[VoiceReplayState, VoiceCommit]:
        history = await self._repository.history()
        state = await run_in_thread(
            partial(
                VoiceReplayState,
                history.records,
                imported_starts=history.imported_starts,
            )
        )
        return state, history.cutoff

    async def _rebuild(self, previous: VoiceReplayState | None) -> None:
        state, cutoff = await self._load_replay()
        async with self._lock:
            # Exclude commits while catching up and publishing one consistent cutoff.
            tail = await self._repository.history(after_record_id=cutoff.last_record_id)
            if tail.imported_starts or not await run_in_thread(
                partial(state.apply_many, tail.records)
            ):
                state, cutoff = await self._load_replay()
            else:
                cutoff = tail.cutoff
            affected = (
                await run_in_thread(partial(state.changed_guilds, previous))
                if previous is not None
                else None
            )
            if not self._closed:
                self._advance_versions(affected)
                self._cutoff = cutoff
                self._state = state
                logger.info(
                    "Voice analytics restored: revision=%d record_id=%d",
                    self._cutoff.revision,
                    self._cutoff.last_record_id,
                )

    def _advance_versions(self, affected: set[int] | None) -> None:
        if affected is not None and not affected:
            return
        self._version += 1
        if affected is None:
            self._shared_version = self._version
            self._guild_versions.clear()
            self._snapshots.clear()
        else:
            for guild in affected:
                self._guild_versions[guild] = self._version

    async def append(self, batch_id: str, records: Sequence[VoiceJournalRecord]) -> int:
        """Persist journal work, then update RAM without changing durable success."""
        async with self._lock:
            if self._closed:
                raise AnalyticsUnavailableError("Voice analytics is closed")
            try:
                committed = await self._repository.append_batch(batch_id, records)
            except BaseException:
                # An interrupted commit can have an unknown durable outcome.
                self._state = None
                self._snapshots.clear()
                raise
            await self._apply_committed(
                committed,
                records,
                imported=batch_id.startswith(LEGACY_IMPORT_BATCH_PREFIX),
            )
            return committed.revision

    async def _apply_committed(
        self,
        committed: VoiceCommit,
        records: Sequence[VoiceJournalRecord],
        *,
        imported: bool,
    ) -> None:
        if committed.revision <= self._cutoff.revision:
            return
        state, self._state = self._state, None
        self._applying = state is not None
        previous: VoiceReplayState | None = None
        try:
            if state is not None and committed.revision == self._cutoff.revision + 1:
                if imported or not await run_in_thread(
                    partial(state.apply_many, records)
                ):
                    # Ordering rejection leaves the previous replay intact.
                    previous = state
                else:
                    self._publish_append(state, committed, records)
        except Exception:
            logger.warning(
                "Voice facts committed but analytics needs recovery: revision=%d",
                committed.revision,
            )
            logger.debug("Voice apply traceback", exc_info=True)
        finally:
            self._applying = False
            if self._state is None and not self._closed:
                self._recover(previous)

    def _publish_append(
        self,
        state: VoiceReplayState,
        committed: VoiceCommit,
        records: Sequence[VoiceJournalRecord],
    ) -> None:
        # A scoped continuation only mutates that guild's replay. Global
        # evidence is applicable to every guild and invalidates their versions.
        scopes = {record.guild_id for record in records}
        self._advance_versions(
            None if None in scopes else {guild for guild in scopes if guild is not None}
        )
        self._cutoff = committed
        self._state = state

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
