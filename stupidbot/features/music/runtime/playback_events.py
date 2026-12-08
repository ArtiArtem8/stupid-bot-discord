from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Generator
from contextlib import contextmanager

import mafic
from discord.ext import commands
from mafic.typings import LavalinkException

from stupidbot.features.music.contracts import (
    ControllerDestroyReason,
    TrackExceptionPayload,
)
from stupidbot.features.music.discord.controller_delivery import UIOrchestrator
from stupidbot.features.music.errors import (
    EXPECTED_LAVALINK_IO_ERRORS,
    compact_external_log_text,
)
from stupidbot.features.music.playback.models import (
    PLAYBACK_USER_DATA_KEY,
    PlaybackAttempt,
)
from stupidbot.features.music.playback.player import MusicPlayer
from stupidbot.features.music.runtime.connection import ConnectionManager
from stupidbot.features.music.runtime.recovery import SessionPlayback
from stupidbot.features.music.runtime.session import MusicSession
from stupidbot.features.music.runtime.state import StateManager

logger = logging.getLogger(__name__)

TRACK_TITLE_TEXT_LIMIT = 160


class PlaybackEventHandlers:
    """Correlate Mafic playback events before applying application side effects."""

    def __init__(
        self,
        bot: commands.Bot,
        connection_manager: ConnectionManager,
        state_manager: StateManager,
        ui_orchestrator: UIOrchestrator,
        playback: SessionPlayback,
    ) -> None:
        self.bot = bot
        self.connection = connection_manager
        self.state = state_manager
        self.ui = ui_orchestrator
        self.playback = playback
        self._setup_done = False
        self._closing = False
        self._active_callbacks: set[asyncio.Task[object]] = set()
        self._cleanup_task: asyncio.Task[None] | None = None

    def setup(self) -> None:
        """Register Mafic playback listeners once."""
        if self._closing:
            return
        if self._setup_done:
            logger.warning("PlaybackEventHandlers setup called multiple times.")
            return

        self.bot.add_listener(self._on_track_start, "on_track_start")
        self.bot.add_listener(self._on_track_end, "on_track_end")
        self.bot.add_listener(self._on_track_exception, "on_track_exception")
        self.bot.add_listener(self._on_track_stuck, "on_track_stuck")
        self._setup_done = True

    async def cleanup(self) -> None:
        """Reject late events and drain accepted callbacks before voice disposal.

        Repeated callers share one drain; cancelling a caller leaves it running.
        """
        if self._cleanup_task is None:
            self._closing = True
            if self._setup_done:
                self.bot.remove_listener(self._on_track_start, "on_track_start")
                self.bot.remove_listener(self._on_track_end, "on_track_end")
                self.bot.remove_listener(self._on_track_exception, "on_track_exception")
                self.bot.remove_listener(self._on_track_stuck, "on_track_stuck")
                self._setup_done = False
            self._cleanup_task = asyncio.create_task(self._drain_callbacks())
        await asyncio.shield(self._cleanup_task)

    def _correlate(
        self, player: MusicPlayer, track: mafic.Track
    ) -> tuple[MusicSession, PlaybackAttempt] | None:
        if self._closing:
            return None
        session = self.state.get_session(player.guild.id)
        node = player.assigned_node
        if (
            session is None
            or node is None
            or node.session_id != session.remote_session_id
        ):
            return None
        voice_client = player.guild.voice_client
        if voice_client is not None and voice_client is not player:
            return None
        token = track.user_data.get(PLAYBACK_USER_DATA_KEY)
        if not isinstance(token, str):
            return None
        attempt = session.match_attempt(player, token)
        return (session, attempt) if attempt is not None else None

    async def _on_track_start(self, event: mafic.TrackStartEvent[MusicPlayer]) -> None:
        target = self._correlate(event.player, event.track)
        if target is None:
            return
        session, attempt = target
        with self._handling_event():
            session.started(attempt)
            if session.recovery_deadline is None:
                await self.ui.spawn_controller(event.player, attempt)

    async def _on_track_end(self, event: mafic.TrackEndEvent[MusicPlayer]) -> None:
        player = event.player
        target = self._correlate(player, event.track)
        if target is None:
            return
        session, attempt = target
        reason = event.reason
        with self._handling_event():
            session.finish(player, attempt, reason)
            if (
                reason is mafic.EndReason.LOAD_FAILED
                and player.exception_token != attempt.event_token
            ):
                self._dispatch_track_exception(
                    player,
                    attempt,
                    reason="Lavalink: загрузка не удалась",
                    severity=None,
                )
            try:
                if reason in (mafic.EndReason.FINISHED, mafic.EndReason.LOAD_FAILED):
                    await self.playback.pump(session, player)
            except EXPECTED_LAVALINK_IO_ERRORS as exc:
                logger.warning(
                    "Successor launch interrupted guild=%s error=%s",
                    session.guild_id,
                    type(exc).__name__,
                )
            finally:
                await self.ui.controller.destroy_for_guild(
                    session.guild_id,
                    ControllerDestroyReason.TRACK_END,
                    expected_attempt_id=attempt.attempt_id,
                    expected_player=player,
                )

    async def _on_track_exception(
        self, event: mafic.TrackExceptionEvent[MusicPlayer]
    ) -> None:
        player = event.player
        target = self._correlate(player, event.track)
        if target is None:
            return
        _, attempt = target
        if player.exception_token == attempt.event_token:
            return
        player.exception_token = attempt.event_token
        with self._handling_event():
            reason, severity = self._extract_exception_details(event.exception)
            message = compact_external_log_text(event.exception.get("message"))
            cause = compact_external_log_text(event.exception.get("cause"))
            title = compact_external_log_text(
                attempt.entry.track.title,
                limit=TRACK_TITLE_TEXT_LIMIT,
            )
            position = player.position if player.current_attempt is attempt else None
            logger.warning(
                "Track playback/source failure: %s",
                {
                    "guild": player.guild.id,
                    "attempt": attempt.attempt_id,
                    "source": attempt.entry.track.source,
                    "id": attempt.entry.track.identifier,
                    "title": title,
                    "position_ms": position,
                    "length_ms": attempt.entry.track.length,
                    "severity": severity,
                    "message": message,
                    "cause": cause,
                },
            )

            self._dispatch_track_exception(player, attempt, reason, severity)
            await self.ui.controller.destroy_for_guild(
                player.guild.id,
                ControllerDestroyReason.TRACK_EXCEPTION,
                expected_attempt_id=attempt.attempt_id,
                expected_player=player,
            )

    async def _on_track_stuck(self, event: mafic.TrackStuckEvent[MusicPlayer]) -> None:
        player = event.player
        target = self._correlate(player, event.track)
        if target is None:
            return
        _, attempt = target
        with self._handling_event():
            title = compact_external_log_text(
                attempt.entry.track.title,
                limit=TRACK_TITLE_TEXT_LIMIT,
            )
            position = player.position if player.current_attempt is attempt else None
            logger.warning(
                "Track stuck: %s",
                {
                    "guild": player.guild.id,
                    "attempt": attempt.attempt_id,
                    "source": attempt.entry.track.source,
                    "id": attempt.entry.track.identifier,
                    "title": title,
                    "position_ms": position,
                    "threshold_ms": event.threshold_ms,
                },
            )
            if player.mark_stuck(attempt):
                await self.ui.controller.refresh_for_attempt(player, attempt)

    async def _drain_callbacks(self) -> None:
        callbacks = tuple(self._active_callbacks)
        for task in callbacks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*callbacks, return_exceptions=True)
        self._active_callbacks.clear()
        logger.info("Playback listeners removed and accepted callbacks drained.")

    @contextmanager
    def _handling_event(self) -> Generator[None]:
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("Playback handling requires an asyncio task")
        self._active_callbacks.add(task)
        try:
            yield
        finally:
            self._active_callbacks.discard(task)

    def _extract_exception_details(
        self, exception: LavalinkException
    ) -> tuple[str, str | None]:
        message = exception.get("message") or exception.get("cause")
        reason = str(message) if message else "Неизвестная ошибка"
        severity = exception.get("severity")
        return reason, severity

    def _dispatch_track_exception(
        self,
        player: MusicPlayer,
        attempt: PlaybackAttempt,
        reason: str,
        severity: str | None,
    ) -> None:
        track = attempt.entry.track
        requester = attempt.entry.requester
        payload = TrackExceptionPayload(
            guild_id=player.guild.id,
            track=copy.copy(track),
            reason=reason,
            severity=severity,
            requester_id=requester.user_id if requester else None,
            channel_id=requester.channel_id if requester else None,
        )
        self.bot.dispatch("music_track_exception", payload)
