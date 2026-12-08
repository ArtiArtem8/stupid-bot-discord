from __future__ import annotations

import logging
import time
from typing import TypedDict

from stupidbot.features.music.runtime.session import MusicSession

logger = logging.getLogger(__name__)


class EmptyTimerInfo(TypedDict):
    timestamp: float
    reason: str | None


class StateManager:
    """Own music sessions, playback history, and auto-leave timers."""

    def __init__(self) -> None:
        self.sessions: dict[int, MusicSession] = {}

        self.empty_channel_timers: dict[int, EmptyTimerInfo] = {}

    def get_session(self, guild_id: int) -> MusicSession | None:
        return self.sessions.get(guild_id)

    def get_or_create_session(self, guild_id: int) -> MusicSession:
        if guild_id not in self.sessions:
            self.sessions[guild_id] = MusicSession(guild_id=guild_id)
        return self.sessions[guild_id]

    def end_session(self, guild_id: int) -> MusicSession | None:
        """Remove and return the session for a guild."""
        session = self.sessions.pop(guild_id, None)
        if session is not None:
            session.retire()
        return session

    def is_timer_active(self, guild_id: int) -> bool:
        return guild_id in self.empty_channel_timers

    def start_timer(self, guild_id: int, reason: str | None) -> None:
        if guild_id not in self.empty_channel_timers:
            self.empty_channel_timers[guild_id] = EmptyTimerInfo(
                timestamp=time.monotonic(),
                reason=reason,
            )

    def cancel_timer(self, guild_id: int) -> None:
        self.empty_channel_timers.pop(guild_id, None)

    def cancel_timer_if_current(self, guild_id: int, expected: EmptyTimerInfo) -> None:
        """Remove only the expiry observed before an external await."""
        if self.empty_channel_timers.get(guild_id) is expected:
            self.cancel_timer(guild_id)

    def get_expired_timers(
        self, timeout_duration: float
    ) -> list[tuple[int, str | None]]:
        """Return expired guilds and reasons after a timeout measured in seconds."""
        expired: list[tuple[int, str | None]] = []
        current_time = time.monotonic()
        for guild_id, info in self.empty_channel_timers.items():
            if current_time - info["timestamp"] > timeout_duration:
                expired.append((guild_id, info["reason"]))
        return expired

    def check_auto_leave(self) -> list[int]:
        """Check for guilds that have been empty for too long."""
        from stupidbot import settings as config

        expired_timers = self.get_expired_timers(config.MUSIC_AUTO_LEAVE_TIMEOUT)
        expired_guild_ids = [guild_id for guild_id, _ in expired_timers]

        for guild_id, reason in expired_timers:
            logger.info("Auto-leave timer expired for guild %s (%s)", guild_id, reason)

        return expired_guild_ids
