from __future__ import annotations

import time
from typing import TypedDict

from stupidbot.features.music.runtime.session import MusicSession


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

    def get_expired_timers(
        self, timeout_duration: float
    ) -> list[tuple[int, EmptyTimerInfo]]:
        """Return the timers that exceeded the timeout in seconds."""
        current_time = time.monotonic()
        return [
            (guild_id, timer)
            for guild_id, timer in self.empty_channel_timers.items()
            if current_time - timer["timestamp"] > timeout_duration
        ]
