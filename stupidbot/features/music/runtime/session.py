"""Guild music session, playback settlement and listening history."""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

import discord
import mafic
from discord.ext import commands
from discord.utils import utcnow

from stupidbot import settings
from stupidbot.features.music.playback.models import (
    PlaybackAttempt,
    QueueEntry,
    QueuePlacement,
    QueueSnapshot,
    RepeatMode,
    TrackRequester,
)
from stupidbot.features.music.playback.player import MusicPlayer
from stupidbot.features.music.playback.queue import QueueManager


def main_session_channel_id(session: MusicSession) -> int | None:
    """Return the text channel with the most interactions in the session."""
    if not session.channel_usage:
        return None
    return max(session.channel_usage, key=session.channel_usage.__getitem__)


def dispatch_music_session_end(
    bot: commands.Bot, guild_id: int, session: MusicSession | None
) -> None:
    """Dispatch a completed music session when it has reportable activity."""
    if session is None or not session.tracks:
        return
    channel_id = main_session_channel_id(session)
    if channel_id is None:
        return
    bot.dispatch("music_session_end", guild_id, session, channel_id)


@dataclass(slots=True)
class TrackInfo:
    """Historical information about a played track."""

    title: str
    uri: str
    skipped: bool = False
    requester_id: int | None = None
    channel_id: int | None = None
    thumbnail_url: str | None = None
    start_timestamp: datetime | None = None
    end_timestamp: datetime = field(default_factory=utcnow)


@dataclass(slots=True)
class MusicRun:
    """One logical playthrough, possibly launched on multiple bindings."""

    entry: QueueEntry
    started_at: datetime | None = None
    position: int | None = None
    paused: bool = False
    launch_refusals: int = 0

    def capture_playback(self, player: MusicPlayer) -> None:
        """Remember same-attempt playback for reconstruction after detaching."""
        attempt = player.current_attempt
        # A warm start uses a temporary pause and position.
        if (
            attempt is None
            or player.warm_start is not None
            or not player.observes(attempt)
        ):
            return
        if player.position_attempt is attempt:
            self.position = _resume_position(self.entry.track, player.reported_position)
        self.paused = player.paused

    def launch_position(self, track: mafic.Track) -> int:
        """Recheck the saved offset because a refreshed source may differ."""
        return _resume_position(track, self.position) or 0


def _resume_position(track: mafic.Track, position: int | None) -> int | None:
    if (
        position is None
        or not track.seekable
        or track.stream
        or position >= track.length
    ):
        return None
    return position


@dataclass(eq=False)
class MusicSession:
    """Own accepted requests, logical playback and recovery until retirement.

    Transitions are synchronous on the Discord event loop. The transport lock
    serializes wire operations without delaying correlated event settlement.
    """

    guild_id: int
    start_time: datetime = field(default_factory=utcnow)
    tracks: list[TrackInfo] = field(default_factory=list[TrackInfo])
    channel_usage: dict[int, int] = field(default_factory=dict[int, int])
    participants: set[int] = field(default_factory=set[int])

    _waiting: QueueManager = field(default_factory=QueueManager, init=False)
    _repeat: RepeatMode = field(default=RepeatMode.OFF, init=False)
    current: MusicRun | None = field(default=None, init=False)
    player: MusicPlayer | None = field(default=None, init=False)
    channel: discord.VoiceChannel | discord.StageChannel | None = field(
        default=None, init=False
    )
    remote_session_id: str | None = field(default=None, init=False)
    recovery_deadline: float | None = field(default=None, init=False)
    ended: bool = field(default=False, init=False)
    _next_entry_id: int = field(default=1, init=False)
    _next_attempt_id: int = field(default=1, init=False)

    @property
    def recovery_expired(self) -> bool:
        deadline = self.recovery_deadline
        return deadline is not None and time.monotonic() >= deadline

    @property
    def active(self) -> bool:
        return not self.ended and not self.recovery_expired

    @property
    def playing(self) -> bool:
        """Whether a started run is live on an unpaused, connected player.

        ``run.paused`` snapshots pause for recovery; live pause state comes
        from the player.
        """
        run = self.current
        player = self.player
        return (
            not self.ended
            and self.recovery_deadline is None
            and run is not None
            and run.started_at is not None
            and player is not None
            and player.current_attempt is not None
            and player.connected
            and not player.paused
            and player.stuck_attempt is None
        )

    def bind(self, player: MusicPlayer) -> None:
        self.player = player
        node = player.assigned_node
        self.remote_session_id = node.session_id if node is not None else None
        if isinstance(player.channel, (discord.VoiceChannel, discord.StageChannel)):
            self.channel = player.channel

    def bound_node(self, player: MusicPlayer) -> mafic.Node[discord.Client] | None:
        """Return the active binding only within its original Lavalink session."""
        if not self.active or self.player is not player:
            return None
        node = player.assigned_node
        if node is None or node.session_id != self.remote_session_id:
            return None
        return node

    def admit(
        self,
        player: MusicPlayer,
        tracks: Sequence[mafic.Track],
        requester: TrackRequester,
        placement: QueuePlacement,
        *,
        permitted: bool,
    ) -> tuple[QueueEntry, ...]:
        """Apply admission, request ordering and interaction attribution together."""
        if (
            not tracks
            or not permitted
            or self.ended
            or self.recovery_deadline is not None
            or self.player is not player
        ):
            return ()
        entries = tuple(
            QueueEntry(index, track, requester)
            for index, track in enumerate(tracks, self._next_entry_id)
        )
        self._next_entry_id += len(entries)
        if placement == "end":
            self._waiting.extend(entries)
        else:
            self._waiting.extend_front(entries)
        if requester.channel_id is not None:
            self.record_interaction(requester.channel_id, requester.user_id)
        return entries

    def waiting_from(self, expected: Sequence[QueueEntry]) -> tuple[QueueEntry, ...]:
        ids = {entry.request_id for entry in expected}
        return tuple(entry for entry in self._waiting if entry.request_id in ids)

    def remove_waiting(
        self, expected: Sequence[QueueEntry], requester_id: int
    ) -> tuple[QueueEntry, ...]:
        if not self.active:
            return ()
        live = self.waiting_from(expected)
        if any(
            entry.requester is None or entry.requester.user_id != requester_id
            for entry in live
        ):
            return ()
        return self._waiting.remove_entries(live)

    def set_repeat(self, mode: RepeatMode | None) -> tuple[RepeatMode, RepeatMode]:
        previous = self._repeat
        if mode is None:
            mode = RepeatMode.QUEUE if previous is RepeatMode.OFF else RepeatMode.OFF
        self._repeat = mode
        return mode, previous

    def shuffle(self) -> None:
        self._waiting.shuffle()

    def stop(self, player: MusicPlayer) -> PlaybackAttempt | None:
        if not self.active or self.player is not player:
            return None
        self._waiting.clear()
        return self.interrupt(player)

    @property
    def waiting_duration(self) -> int:
        return self._waiting.duration

    def snapshot(self) -> QueueSnapshot:
        return QueueSnapshot(
            self.current.entry if self.current else None,
            tuple(self._waiting),
            self._repeat,
        )

    def prepare_launch(self, player: MusicPlayer) -> PlaybackAttempt | None:
        """Assign a wire token before sending the launch for the current run."""
        if (
            self.ended
            or self.player is not player
            or player.current_attempt is not None
        ):
            return None
        if self.current is None:
            entry = self._waiting.pop_next()
            if entry is None:
                return None
            self.current = MusicRun(entry)
        attempt = PlaybackAttempt(self._next_attempt_id, self.current.entry)
        self._next_attempt_id += 1
        player.current_attempt = attempt
        return attempt

    def match_attempt(self, player: MusicPlayer, token: str) -> PlaybackAttempt | None:
        if not self.active or self.player is not player or player.is_stale:
            return None
        attempt = player.current_attempt
        return attempt if attempt is not None and attempt.event_token == token else None

    def discard_unlaunched(
        self,
        player: MusicPlayer,
        attempt: PlaybackAttempt,
        *,
        track_refused: bool = False,
    ) -> None:
        """Retire a refused wire token while keeping its logical run for recovery.

        Only a refusal attributable to this request advances the per-run skip
        policy. Node-wide failures release the token without consuming the
        queue.
        """
        if self.player is player and player.current_attempt is attempt:
            self._clear_attempt()
            if track_refused and self.current is not None:
                self.current.launch_refusals += 1

    def started(self, attempt: PlaybackAttempt) -> None:
        run = self.current
        if run is not None and self.player and self.player.current_attempt is attempt:
            run.launch_refusals = 0
            if run.started_at is None:
                run.started_at = utcnow()

    def finish(
        self, player: MusicPlayer, attempt: PlaybackAttempt, reason: mafic.EndReason
    ) -> None:
        """Settle an exact run once, before any successor launch."""
        if self.match_attempt(player, attempt.event_token) is not attempt:
            return
        if reason is not mafic.EndReason.FINISHED:
            self._settle(skipped=True)
            return
        self.started(attempt)
        self._settle(skipped=False)
        if self._repeat is RepeatMode.TRACK:
            self._waiting.prepend(attempt.entry)
        elif self._repeat is RepeatMode.QUEUE:
            self._waiting.append(attempt.entry)

    def interrupt(
        self, player: MusicPlayer, *, rotate: bool = False
    ) -> PlaybackAttempt | None:
        attempt = player.current_attempt
        if attempt is not None and self.match_attempt(player, attempt.event_token):
            self._settle(skipped=True)
            if rotate:
                self._waiting.append(attempt.entry)
            return attempt
        return None

    def discard_current(self) -> bool:
        """Drop a run that never reached the transport.

        The request is not replayed, so a repeatedly refused launch cannot
        block the waiting queue until the recovery deadline.
        """
        if self.current is None:
            return False
        self._settle(skipped=True)
        return True

    def _clear_attempt(self) -> None:
        if self.player is not None:
            self.player.current_attempt = None
            self.player.warm_start = None

    def _settle(self, *, skipped: bool) -> None:
        run, self.current = self.current, None
        self._clear_attempt()
        if run is None or run.started_at is None:
            return
        track = run.entry.track
        requester = run.entry.requester
        self.add_track(
            track.title,
            track.uri or "",
            requester.user_id if requester else None,
            requester.channel_id if requester else None,
            skipped=skipped,
            start_timestamp=run.started_at,
            thumbnail_url=track.artwork_url,
        )

    def suspend(self) -> None:
        """Keep the original deadline and a same-attempt position when available."""
        if self.ended:
            return
        if self.recovery_deadline is None:
            self.recovery_deadline = (
                time.monotonic() + settings.MUSIC_AUTO_LEAVE_TIMEOUT
            )
        if self.player is not None and self.current is not None:
            self.current.capture_playback(self.player)

    def complete_recovery(self, player: MusicPlayer) -> bool:
        if not self.active or self.player is not player:
            return False
        self.recovery_deadline = None
        return True

    def detach(self) -> None:
        self._clear_attempt()
        self.player = None

    def retire(self) -> None:
        self.ended = True
        self._settle(skipped=True)
        self.detach()
        self._waiting.clear()

    def record_interaction(self, channel_id: int, user_id: int) -> None:
        """Record a user interaction in a text channel."""
        self.channel_usage[channel_id] = self.channel_usage.get(channel_id, 0) + 1
        self.participants.add(user_id)

    def add_track(
        self,
        title: str,
        uri: str,
        requester_id: int | None,
        channel_id: int | None,
        skipped: bool = False,
        start_timestamp: datetime | None = None,
        thumbnail_url: str | None = None,
    ) -> None:
        """Add a track to the session."""
        track = TrackInfo(
            title=title,
            uri=uri,
            skipped=skipped,
            requester_id=requester_id,
            channel_id=channel_id,
            thumbnail_url=thumbnail_url,
            start_timestamp=start_timestamp,
            end_timestamp=utcnow(),
        )
        self.tracks.append(track)
        if requester_id is not None:
            self.participants.add(requester_id)
