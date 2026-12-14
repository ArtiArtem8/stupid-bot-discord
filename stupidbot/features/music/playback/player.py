"""Mafic transport for one guild voice binding."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, override

import discord
import mafic
from mafic.typings.incoming import PlayerUpdateState

from stupidbot.features.music.playback.models import (
    PLAYBACK_USER_DATA_KEY,
    PlaybackAttempt,
)

if TYPE_CHECKING:
    from discord.abc import Connectable
    from discord.types.voice import GuildVoiceState as GuildVoiceStatePayload


class MusicPlayer(mafic.Player[discord.Client]):
    """Serialize playback I/O and expose observations of the bound attempt."""

    _stuck_attempt: PlaybackAttempt | None = None
    _stuck_position: int = 0

    @property
    @override
    def position(self) -> int:
        """Use reported milliseconds while stalled; otherwise use Mafic's estimate."""
        if (
            self._stuck_attempt is not None
            and self._stuck_attempt is self.current_attempt
        ):
            return self.reported_position
        return super().position

    @property
    def stuck_attempt(self) -> PlaybackAttempt | None:
        """Return the stalled current attempt until real Lavalink progress resumes."""
        if self.is_stale or self._stuck_attempt is not self.current_attempt:
            return None
        return self._stuck_attempt

    def _is_live_attempt(self, expected: PlaybackAttempt) -> bool:
        return not self.is_stale and self.current_attempt is expected

    def mark_stuck(self, expected: PlaybackAttempt) -> bool:
        """Mark a live current attempt at its last reported Lavalink position."""
        if not self._is_live_attempt(expected):
            return False
        self._stuck_attempt = expected
        self._stuck_position = self.reported_position
        return True

    @override
    def update_state(self, state: PlayerUpdateState) -> None:
        super().update_state(state)
        attempt = self.current_attempt
        if attempt is not None and self.observes(attempt) and state["connected"]:
            self.position_attempt = attempt
        if self.stuck_attempt is not None and state["connected"]:
            if not self.paused and self.reported_position > self._stuck_position:
                self._stuck_attempt = None
            # A backward seek establishes a new baseline for reported progress.
            self._stuck_position = self.reported_position

    def __init__(self, client: discord.Client, channel: Connectable) -> None:
        super().__init__(client, channel)
        self.current_attempt: PlaybackAttempt | None = None
        # A None offset means the seek succeeded and only unpause remains.
        self.warm_start: tuple[PlaybackAttempt, int | None] | None = None
        self.exception_token: str | None = None
        self.position_attempt: PlaybackAttempt | None = None
        self.operations = asyncio.Lock()
        self.is_stale = False
        self.gateway_disconnected = False

    @override
    async def on_voice_state_update(self, data: GuildVoiceStatePayload) -> None:
        # Discord can remove the voice client before the cog's listener runs.
        # Distinguish an unsolicited departure from our teardown handshake.
        if not data["channel_id"] and not self.disconnect_started:
            self.gateway_disconnected = True
        await super().on_voice_state_update(data)

    def mark_stale(self) -> None:
        self.is_stale = True

    def observes(self, attempt: PlaybackAttempt) -> bool:
        track = self.current
        return (
            track is not None
            and track.user_data.get(PLAYBACK_USER_DATA_KEY) == attempt.event_token
        )

    async def launch(
        self,
        attempt: PlaybackAttempt,
        track: mafic.Track,
        *,
        position: int,
        paused: bool,
    ) -> None:
        await self.play(
            track,
            start_time=position,
            pause=paused,
            user_data={PLAYBACK_USER_DATA_KEY: attempt.event_token},
        )

    async def seek_attempt(self, expected: PlaybackAttempt, position: int) -> bool:
        async with self.operations:
            if not self._is_live_attempt(expected):
                return False
            await self.seek(position)
            return self._is_live_attempt(expected)

    async def toggle_pause_for_attempt(self, expected: PlaybackAttempt) -> bool | None:
        async with self.operations:
            if not self._is_live_attempt(expected):
                return None
            paused = not self.paused
            await self.update(pause=paused)
            return paused if self._is_live_attempt(expected) else None


def music_player_factory(
    client: discord.Client, connectable: Connectable
) -> MusicPlayer:
    """Create a custom Mafic Player."""
    return MusicPlayer(client, connectable)
