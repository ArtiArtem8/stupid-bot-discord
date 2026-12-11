"""Drive wire effects for session transitions and per-guild recovery."""

from __future__ import annotations

import asyncio
import logging

import mafic
from discord.ext import commands
from mafic.errors import RequestNotSent
from mafic.typings import Player as PlayerPayload

from stupidbot.features.music.contracts import (
    ControllerDestroyReason,
    ControllerManagerProtocol,
)
from stupidbot.features.music.discord.controller_delivery import UIOrchestrator
from stupidbot.features.music.errors import (
    EXPECTED_LAVALINK_IO_ERRORS,
    NodeNotConnectedError,
    launch_refusal_scope,
)
from stupidbot.features.music.playback.models import (
    PLAYBACK_USER_DATA_KEY,
    PlaybackAttempt,
)
from stupidbot.features.music.playback.player import MusicPlayer
from stupidbot.features.music.results import MusicResultStatus
from stupidbot.features.music.runtime.connection import ConnectionManager
from stupidbot.features.music.runtime.session import MusicRun, MusicSession
from stupidbot.features.music.volume import VolumeSettings

logger = logging.getLogger(__name__)

RESTORE_SEEK_THRESHOLD_MS = 3_000
MAX_LAUNCH_REFUSALS = 2
# The YouTube client can ignore a seek that arrives before its first client is
# ready. A paused launch plus this delay restores the position without muting.
WARM_START_DELAY_SECONDS = 1.5
# Mafic sends the voice leave only after the Lavalink DELETE, and Discord's
# gateway update is not awaited. Joining at once can time out while the old
# voice state is still settling, so a rebuild leaves a short window first.
REBUILD_JOIN_SETTLE_SECONDS = 2.0


class SessionPlayback:
    """Apply playback and binding effects for the live session."""

    def __init__(
        self,
        bot: commands.Bot,
        connection: ConnectionManager,
        volumes: VolumeSettings,
    ) -> None:
        self.bot = bot
        self.connection = connection
        self.volumes = volumes

    def usable(self, session: MusicSession, player: MusicPlayer) -> bool:
        node = player.assigned_node
        return (
            session.active
            and session.player is player
            and node is not None
            and node.session_id == session.remote_session_id
            and self.connection.is_player_usable(player)
        )

    async def advance(
        self,
        session: MusicSession,
        player: MusicPlayer,
        controller: ControllerManagerProtocol,
        *,
        expected: PlaybackAttempt | None = None,
        rotate: bool = False,
    ) -> tuple[PlaybackAttempt | None, PlaybackAttempt | None]:
        ended = None
        try:
            async with player.operations:
                if (
                    not self.usable(session, player)
                    or session.recovery_deadline is not None
                ):
                    return None, None
                if expected is not None and expected is not player.current_attempt:
                    return None, None
                ended = session.interrupt(player, rotate=rotate)
                if ended is None:
                    return None, None
                return ended, await self._replace_interrupted(session, player)
        finally:
            if ended is not None:
                await controller.destroy_for_guild(
                    session.guild_id,
                    ControllerDestroyReason.TRACK_CHANGED
                    if rotate
                    else ControllerDestroyReason.SKIP,
                    expected_attempt_id=ended.attempt_id,
                    expected_player=player,
                )

    async def _replace_interrupted(
        self, session: MusicSession, player: MusicPlayer
    ) -> PlaybackAttempt | None:
        try:
            started = await self.launch_next(session, player)
            if started is None and self.usable(session, player):
                await player.stop()
        except (Exception, asyncio.CancelledError):
            if session.player is player:
                session.suspend()
            raise
        return started

    async def pump(
        self, session: MusicSession, player: MusicPlayer
    ) -> PlaybackAttempt | None:
        """Wait for earlier wire work without holding up local event settlement."""
        async with player.operations:
            if session.recovery_deadline is not None:
                if self.can_recover(session):
                    await self._retain_binding(session, player)
                return None
            return await self.launch_next(session, player)

    async def launch_next(
        self, session: MusicSession, player: MusicPlayer
    ) -> PlaybackAttempt | None:
        """Launch under the transport lock. An unresolved write preserves intent."""
        if player.current_attempt is not None:
            return None
        run = session.current
        track = await self._refresh_recovery_track(session, player, run)
        if not self.usable(session, player):
            if session.player is player:
                session.suspend()
            return None
        attempt = session.prepare_launch(player)
        if attempt is None:
            return None
        try:
            await self._launch(
                session, player, attempt, track or attempt.entry.track, run
            )
        except (Exception, asyncio.CancelledError):
            if session.player is player:
                session.suspend()
            raise
        if session.match_attempt(
            player, attempt.event_token
        ) is attempt and not player.observes(attempt):
            session.suspend()
            raise NodeNotConnectedError("Lavalink did not confirm the launch")
        return attempt

    async def _refresh_recovery_track(
        self, session: MusicSession, player: MusicPlayer, run: MusicRun | None
    ) -> mafic.Track | None:
        if run is None or not self.usable(session, player):
            return None
        track = run.entry.track
        if not track.uri:
            return track
        try:
            result = await player.fetch_tracks(track.uri)
        except EXPECTED_LAVALINK_IO_ERRORS as exc:
            logger.debug("Could not refresh recovery source (%s)", type(exc).__name__)
            return track
        tracks = result.tracks if isinstance(result, mafic.Playlist) else result
        return tracks[0] if tracks else track

    async def _launch(
        self,
        session: MusicSession,
        player: MusicPlayer,
        attempt: PlaybackAttempt,
        track: mafic.Track,
        run: MusicRun | None,
    ) -> None:
        position = self._launch_position(track, run)
        paused = run.paused if run else False
        warm = (
            position > RESTORE_SEEK_THRESHOLD_MS
            and track.source.casefold() == "youtube"
        )
        # YouTube MWEB can fail to start at a nonzero offset.
        if warm:
            player.warm_start = attempt, position
        await self._send_launch(
            session,
            player,
            attempt,
            track,
            position=0 if warm else position,
            paused=warm or paused,
        )
        if warm and player.current_attempt is attempt and player.observes(attempt):
            await self._finish_warm_start(session, player, fresh_launch=True)

    async def _send_launch(
        self,
        session: MusicSession,
        player: MusicPlayer,
        attempt: PlaybackAttempt,
        track: mafic.Track,
        *,
        position: int,
        paused: bool,
    ) -> None:
        try:
            await player.launch(attempt, track, position=position, paused=paused)
        except (RequestNotSent, mafic.PlayerNotConnected, mafic.HTTPNotFound):
            session.discard_unlaunched(player, attempt)
            raise
        except mafic.HTTPException as exc:
            scope = launch_refusal_scope(exc)
            if scope is not None:
                session.discard_unlaunched(
                    player, attempt, track_refused=scope == "track"
                )
                # The refusal can still have changed voice, pause or volume.
                await self._stop_untracked_audio(session, player)
            raise

    async def _stop_untracked_audio(
        self, session: MusicSession, player: MusicPlayer
    ) -> None:
        if player.current is None or not self.usable(session, player):
            return
        try:
            await player.stop()
        except EXPECTED_LAVALINK_IO_ERRORS as exc:
            logger.warning(
                "Could not stop predecessor guild=%s error=%s",
                session.guild_id,
                type(exc).__name__,
            )

    @staticmethod
    def _launch_position(track: mafic.Track, run: MusicRun | None) -> int:
        position = run.position if run is not None else None
        if (
            position is None
            or not track.seekable
            or track.stream
            or position >= track.length
        ):
            return 0
        return position

    async def _finish_warm_start(
        self,
        session: MusicSession,
        player: MusicPlayer,
        *,
        fresh_launch: bool,
    ) -> None:
        pending = player.warm_start
        run = session.current
        if pending is None or run is None:
            return
        attempt, position = pending
        if position is not None:
            if fresh_launch:
                await asyncio.sleep(WARM_START_DELAY_SECONDS)
            if not await self._seek_warm_start(session, player, attempt, position):
                return
            player.warm_start = attempt, None
        if player.current_attempt is not attempt or session.current is not run:
            return
        # A failed seek still leaves a usable paused launch at the start. An
        # unpause failure propagates so recovery stays open on a lost transport.
        if not run.paused:
            await player.update(pause=False)
        if player.current_attempt is attempt:
            player.warm_start = None

    async def _seek_warm_start(
        self,
        session: MusicSession,
        player: MusicPlayer,
        attempt: PlaybackAttempt,
        position: int,
    ) -> bool:
        """Seek for a warm start, keeping playback usable when the seek fails."""
        if player.current_attempt is not attempt:
            return False
        try:
            await player.seek(position)
        except EXPECTED_LAVALINK_IO_ERRORS as exc:
            logger.warning(
                "Could not restore playback position guild=%s error=%s; "
                "continuing from the start",
                session.guild_id,
                type(exc).__name__,
            )
            return True
        return player.current_attempt is attempt

    def can_recover(self, session: MusicSession) -> bool:
        return session.active and self.connection.has_ready_node()

    def _discard_refused_run(self, session: MusicSession) -> None:
        """Drop a track whose own launch was refused repeatedly.

        Only track-attributable refusals reach this counter. Node-wide
        authorization or method failures release the wire token without
        consuming the waiting queue.
        """
        run = session.current
        if run is None or run.launch_refusals < MAX_LAUNCH_REFUSALS:
            return
        logger.warning(
            "Skipping track after repeated track launch refusals guild=%s refusals=%s",
            session.guild_id,
            run.launch_refusals,
        )
        session.discard_current()

    async def recover(
        self,
        session: MusicSession,
        ui: UIOrchestrator,
        *,
        force_reconnect: bool = False,
    ) -> bool:
        """Retain a usable binding unless a manual reconnect requires replacement."""
        if not self.can_recover(session):
            return False
        self._discard_refused_run(session)
        if (player := session.player) is not None:
            async with player.operations:
                if not self.can_recover(session):
                    return False
                retained = await self._retain_binding(
                    session, player, force_reconnect=force_reconnect
                )
                if not retained:
                    if not self.can_recover(session):
                        return False
                    session.detach()
                    await self.connection.invalidate_player(
                        player, context="music_recovery"
                    )
            if retained:
                resumed = session.recovery_deadline is None
                if resumed and player.current_attempt is not None:
                    await ui.spawn_controller(player, player.current_attempt)
                return resumed
            try:
                return await self._rebuild(session, ui)
            finally:
                await ui.controller.destroy_for_guild(
                    session.guild_id,
                    ControllerDestroyReason.PLAYER_ERROR,
                    expected_player=player,
                )
        return await self._rebuild(session, ui)

    async def _retain_binding(
        self,
        session: MusicSession,
        player: MusicPlayer,
        *,
        force_reconnect: bool = False,
    ) -> bool:
        """Keep the binding when the current player and attempt still match."""
        if force_reconnect:
            # An in-flight control may have completed since suspension.
            session.suspend()
            return False
        node = player.assigned_node
        if node is None or not self._owns_binding(session, player):
            return False
        attempt = player.current_attempt
        try:
            remote = await node.fetch_player(session.guild_id)
        except mafic.HTTPNotFound:
            return False
        if (
            player.assigned_node is not node
            or not self.usable(session, player)
            or not remote["state"]["connected"]
        ):
            return False
        if not self._matches_resume(session, player, attempt, remote):
            return False
        await self._finish_warm_start(session, player, fresh_launch=False)
        await self.launch_next(session, player)
        if not self.usable(session, player):
            return False
        return session.complete_recovery(player)

    def _owns_binding(self, session: MusicSession, player: MusicPlayer) -> bool:
        node = player.assigned_node
        return (
            session.active
            and session.player is player
            and node is not None
            and self.connection.owns_node(node)
            and node.available
            and node.session_id == session.remote_session_id
            and node.get_player(session.guild_id) is player
            and self.connection.is_current_player(player)
        )

    @staticmethod
    def _matches_resume(
        session: MusicSession,
        player: MusicPlayer,
        before: PlaybackAttempt | None,
        remote: PlayerPayload,
    ) -> bool:
        track = remote["track"]
        token = track.get("userData", {}).get(PLAYBACK_USER_DATA_KEY) if track else None
        current = player.current_attempt
        if current is not None:
            return token == current.event_token and player.observes(current)
        # A refused launch can leave its predecessor in the remote snapshot.
        # The logical run has no wire attempt to wait for.
        if session.current is not None or track is None:
            return True
        # The GET can still contain the predecessor settled by a buffered event.
        return before is not None and before.event_token == token

    async def _rebuild(self, session: MusicSession, ui: UIOrchestrator) -> bool:
        player = await self._connect_replacement(session)
        if player is None:
            return False
        session.bind(player)
        if not await self._initialize_replacement(session, player):
            return False
        if player.current_attempt is not None:
            await ui.spawn_controller(player, player.current_attempt)
        return True

    async def _connect_replacement(self, session: MusicSession) -> MusicPlayer | None:
        guild = self.bot.get_guild(session.guild_id)
        channel = session.channel
        if (
            session.ended
            or session.recovery_expired
            or guild is None
            or channel is None
        ):
            return None
        if guild.voice_client is not None and not await self.connection.disconnect(
            guild, force=True
        ):
            return None
        if not self.can_recover(session):
            return None
        await asyncio.sleep(REBUILD_JOIN_SETTLE_SECONDS)
        if not self.can_recover(session):
            return None
        result, _ = await self.connection.join(guild, channel)
        if not session.active or result.status is not MusicResultStatus.SUCCESS:
            return None
        return self.connection.get_player(session.guild_id)

    async def _initialize_replacement(
        self,
        session: MusicSession,
        player: MusicPlayer,
    ) -> bool:
        async with (
            self.volumes.operation(session.guild_id) as volume,
            player.operations,
        ):
            if not self.usable(session, player):
                return False
            await player.set_volume(volume)
            attempt = await self.launch_next(session, player)
            # If FINISHED arrived before the REST reply, start the next logical
            # run now. A buffered end callback may also be waiting for this lock.
            if attempt is not None and player.current_attempt is None:
                await self.launch_next(session, player)
            if not self.usable(session, player):
                return False
            return session.complete_recovery(player)
