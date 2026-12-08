from __future__ import annotations

from dataclasses import dataclass
from time import monotonic

from stupidbot.features.music.runtime.session import MusicSession


@dataclass(frozen=True, slots=True, eq=False)
class EmptyChannelTimer:
    """One timer instance, valid until the guild cancels or replaces it."""

    guild_id: int
    timestamp: float
    reason: str | None


class StateManager:
    """Own music sessions, playback history, and auto-leave timers."""

    def __init__(self) -> None:
        self.sessions: dict[int, MusicSession] = {}

        self._empty_channel_timers: dict[int, EmptyChannelTimer] = {}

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
        return guild_id in self._empty_channel_timers

    def is_current_timer(self, timer: EmptyChannelTimer) -> bool:
        """Check that the timer still owns the guild's auto-leave slot."""
        return self._empty_channel_timers.get(timer.guild_id) is timer

    def start_timer(self, guild_id: int, reason: str | None) -> None:
        if not self.is_timer_active(guild_id):
            self._empty_channel_timers[guild_id] = EmptyChannelTimer(
                guild_id=guild_id,
                timestamp=monotonic(),
                reason=reason,
            )

    def cancel_timer(self, guild_id: int) -> None:
        self._empty_channel_timers.pop(guild_id, None)

    def get_expired_timers(self, timeout_duration: float) -> list[EmptyChannelTimer]:
        """Return the timers that exceeded the timeout in seconds."""
        current_time = monotonic()
        return [
            timer
            for timer in self._empty_channel_timers.values()
            if current_time - timer.timestamp > timeout_duration
        ]
