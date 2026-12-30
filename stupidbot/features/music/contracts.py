"""Interfaces for music controller delivery and session recovery."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

import discord

from stupidbot.features.music.playback.models import Track

if TYPE_CHECKING:
    from stupidbot.features.music.playback.models import PlaybackAttempt
    from stupidbot.features.music.playback.player import MusicPlayer


@dataclass(frozen=True, slots=True)
class MusicSessionCounts:
    """Process-local counts of registered music sessions and live playback.

    ``sessions`` is the state registry size: unclosed sessions, including
    recovering and recovery-expired entries until auto-leave removes them.
    ``playing`` counts sessions whose current run has started, holds a live
    attempt and runs on a connected, unpaused player outside recovery or a
    stuck attempt.
    """

    sessions: int
    playing: int


class ControllerManagerProtocol(Protocol):
    """Controller operations used by music services and recovery."""

    async def refresh_for_attempt(
        self, player: MusicPlayer, attempt: PlaybackAttempt
    ) -> None:
        """Refresh only the controller owned by the exact player and attempt."""
        ...

    async def create_for_user(
        self,
        *,
        guild_id: int,
        user_id: int,
        channel: discord.abc.Messageable,
        player: MusicPlayer,
        attempt: PlaybackAttempt,
    ) -> None:
        """Create controls for the player's current attempt."""
        ...

    async def destroy_for_guild(
        self,
        guild_id: int,
        reason: ControllerDestroyReason,
        *,
        expected_attempt_id: int | None = None,
        expected_player: MusicPlayer | None = None,
    ) -> None:
        """Remove guild controls when the supplied ownership checks match."""
        ...


class ControllerDestroyReason(StrEnum):
    """Reasons that an active controller is no longer valid."""

    TRACK_END = "track_end"
    TRACK_CHANGED = "track_changed"
    TRACK_EXCEPTION = "track_exception"
    VOICE_DISCONNECT = "voice_disconnect"
    PLAYER_ERROR = "player_error"
    MESSAGE_DELETED = "message_deleted"
    MANUAL_STOP = "manual_stop"
    SKIP = "skip"
    TIMEOUT = "timeout"
    STALE_VIEW = "stale_view"


@dataclass(frozen=True, slots=True)
class TrackExceptionPayload:
    """Track failure details dispatched to the music cog."""

    guild_id: int
    track: Track
    reason: str
    severity: str | None
    requester_id: int | None
    channel_id: int | None
