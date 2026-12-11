"""Music orchestration over one explicit component graph."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Never, TypeVar

import discord
import mafic
from discord.ext import commands

from stupidbot import settings
from stupidbot.features.music.contracts import ControllerDestroyReason
from stupidbot.features.music.discord.access import can_control_music
from stupidbot.features.music.discord.controller_delivery import UIOrchestrator
from stupidbot.features.music.errors import (
    EXPECTED_LAVALINK_IO_ERRORS,
    classify_music_exception,
    compact_external_log_text,
)
from stupidbot.features.music.playback.models import (
    PlaybackAttempt,
    QueueEntry,
    QueuePlacement,
    QueueSnapshot,
    RepeatMode,
    TrackRequester,
)
from stupidbot.features.music.playback.player import MusicPlayer
from stupidbot.features.music.results import (
    MUSIC_RECOVERING_MESSAGE,
    MUSIC_SERVICE_UNAVAILABLE_MESSAGE,
    MusicErrorCode,
    MusicResult,
    MusicResultReason,
    MusicResultStatus,
    PlayResponseData,
    RepeatModeData,
    RotateTrackData,
    SkipTrackData,
    VoiceCheckResult,
    VoiceJoinResult,
)
from stupidbot.features.music.runtime.connection import ConnectionManager
from stupidbot.features.music.runtime.playback_events import PlaybackEventHandlers
from stupidbot.features.music.runtime.recovery import SessionPlayback
from stupidbot.features.music.runtime.session import (
    MusicSession,
    dispatch_music_session_end,
)
from stupidbot.features.music.runtime.state import EmptyChannelTimer, StateManager
from stupidbot.features.music.runtime.voice_lifecycle import VoiceLifecycleHandlers
from stupidbot.features.music.volume import VolumeSettings

logger = logging.getLogger(__name__)

T = TypeVar("T")


class CoreMusicService:
    """Coordinate music operations while components retain ownership of their state."""

    def __init__(
        self,
        bot: commands.Bot,
        connection_manager: ConnectionManager,
        state_manager: StateManager,
        volume_settings: VolumeSettings,
        playback_events: PlaybackEventHandlers,
        playback: SessionPlayback,
        voice_lifecycle: VoiceLifecycleHandlers,
        ui_orchestrator: UIOrchestrator,
    ) -> None:
        self.bot = bot
        self.connection = connection_manager
        self.state = state_manager
        self.volume_settings = volume_settings
        self.volume_repo = volume_settings.repository
        self.playback_events = playback_events
        self.playback = playback
        self.voice_lifecycle = voice_lifecycle
        self.ui = ui_orchestrator
        self._initialized = False
        self._closing = False

    async def initialize(self) -> None:
        """Register listeners and start the background node connection."""
        if self._closing:
            return
        if self._initialized:
            logger.debug("CoreMusicService already initialized.")
            return

        self.playback_events.setup()
        self.voice_lifecycle.setup()
        self._initialized = True
        self.connection.start_lazy_connect()
        logger.info("CoreMusicService initialized.")

    def get_player(self, guild_id: int) -> MusicPlayer | None:
        """Get the music player for a guild."""
        return self.connection.get_player(guild_id)

    def _voice_transition_in_progress(self, guild_id: int) -> bool:
        return self.voice_lifecycle.is_healing(
            guild_id
        ) or self.voice_lifecycle.is_leaving(guild_id)

    async def reconnect(self, guild_id: int) -> bool:
        """Replace an existing voice binding while preserving the logical session."""
        if self._closing or self._voice_transition_in_progress(guild_id):
            return False
        session = self.state.get_session(guild_id)
        if session is None or session.player is None or session.channel is None:
            return False
        if not self.playback.can_recover(session):
            return False
        return await self.voice_lifecycle.heal(guild_id, force_reconnect=True)

    async def join(
        self, guild: discord.Guild, channel: discord.VoiceChannel | discord.StageChannel
    ) -> VoiceJoinResult:
        """Join a voice channel and apply the guild's saved volume."""
        if self._closing:
            return VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None
        if not self._join_allowed(guild.id):
            return VoiceCheckResult.RECOVERING, None
        session = self.state.get_or_create_session(guild.id)
        result, old_channel = await self.connection.join(guild, channel)
        if result.status is not MusicResultStatus.SUCCESS or session.ended:
            return self._finish_failed_join(session, result, old_channel)

        player = self.connection.get_player(guild.id, failure_context="successful_join")
        if player is None:
            return VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None
        if session.player is not player:
            session.bind(player)
            if not await self._initialize_volume(session, player):
                return VoiceCheckResult.MUSIC_SERVICE_UNAVAILABLE, None
        return result, old_channel

    def _join_allowed(self, guild_id: int) -> bool:
        if self._voice_transition_in_progress(guild_id):
            return False
        session = self.state.get_session(guild_id)
        if (
            session
            and session.player
            and not self.playback.usable(session, session.player)
        ):
            session.suspend()
            return False
        return True

    def _finish_failed_join(
        self,
        session: MusicSession,
        result: VoiceCheckResult,
        old_channel: discord.abc.GuildChannel | None,
    ) -> VoiceJoinResult:
        if session.ended:
            return VoiceCheckResult.RECOVERING, None
        if session.player is None:
            self.state.end_session(session.guild_id)
        return result, old_channel

    async def _initialize_volume(
        self, session: MusicSession, player: MusicPlayer
    ) -> bool:
        try:
            async with (
                self.volume_settings.operation(session.guild_id) as volume,
                player.operations,
            ):
                if not self.playback.usable(session, player):
                    return False
                await player.set_volume(volume)
        except EXPECTED_LAVALINK_IO_ERRORS as exc:
            self._handle_player_io_failure(player, exc)
            return False
        return self.playback.usable(session, player)

    async def leave(self, guild: discord.Guild) -> MusicResult[None]:
        """Leave the voice channel even when its Lavalink player is stale.

        Use ``guild.voice_client`` because ``connection.get_player()`` hides stale
        players that still need to be disconnected.
        """
        async with self.voice_lifecycle.leaving(guild.id):
            had_session = self.state.get_session(guild.id) is not None
            await self.end_session(guild.id)
            self.state.cancel_timer(guild.id)
            await self.voice_lifecycle.cancel_heal(guild.id)
            await self.connection.drain_join(guild.id)
            raw_voice_client = guild.voice_client

            await self.ui.controller.destroy_for_guild(
                guild.id, ControllerDestroyReason.VOICE_DISCONNECT
            )
            if raw_voice_client is None:
                if not had_session:
                    return MusicResult(
                        MusicResultStatus.FAILURE,
                        "Not connected",
                        reason=MusicResultReason.NOT_CONNECTED,
                    )
            elif not await self.connection.disconnect(guild, force=True):
                return MusicResult(
                    MusicResultStatus.ERROR,
                    "Не удалось отключиться от голосового канала.",
                    reason=MusicResultReason.DISCONNECT_FAILED,
                )
            return MusicResult(
                MusicResultStatus.SUCCESS,
                "Disconnected",
                reason=MusicResultReason.DISCONNECTED,
            )

    async def play(
        self,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel | discord.StageChannel,
        query: str,
        requester_id: int,
        text_channel_id: int | None = None,
        *,
        placement: QueuePlacement = "end",
    ) -> MusicResult[PlayResponseData | VoiceJoinResult]:
        if self._closing or self._voice_transition_in_progress(guild.id):
            return self._connection_failure_result((VoiceCheckResult.RECOVERING, None))
        session = self.state.get_or_create_session(guild.id)
        connection_result = await self.join(guild, voice_channel)
        if connection_result[0].status is not MusicResultStatus.SUCCESS:
            return self._connection_failure_result(connection_result)

        player = self.connection.get_player(guild.id, failure_context="play_after_join")
        if player is None:
            return MusicResult(
                MusicResultStatus.ERROR,
                "The player lost its connection.",
                reason=MusicResultReason.PLAYER_LOST,
            )
        requester = TrackRequester(requester_id, text_channel_id)
        return await self._load_and_enqueue(
            player,
            session,
            voice_channel.id,
            query,
            requester,
            connection_result,
            placement=placement,
        )

    def _connection_failure_result(
        self, connection_result: VoiceJoinResult
    ) -> MusicResult[PlayResponseData | VoiceJoinResult]:
        return MusicResult(
            connection_result[0].status,
            "Connection failed",
            data=connection_result,
            reason=MusicResultReason.CONNECTION_FAILED,
        )

    def _record_interaction_if_possible(
        self,
        session: MusicSession,
        requester_id: int | None,
        text_channel_id: int | None,
    ) -> None:
        if (
            not session.ended
            and text_channel_id is not None
            and requester_id is not None
        ):
            session.record_interaction(text_channel_id, requester_id)

    async def _load_and_enqueue(
        self,
        player: MusicPlayer,
        session: MusicSession,
        channel_id: int,
        query: str,
        requester: TrackRequester,
        connection_result: VoiceJoinResult,
        *,
        placement: QueuePlacement,
    ) -> MusicResult[PlayResponseData | VoiceJoinResult]:
        try:
            result = await player.fetch_tracks(query)
        except EXPECTED_LAVALINK_IO_ERRORS as exc:
            return self._handle_play_expected_failure(player, query, exc)
        playlist = None
        if isinstance(result, mafic.Playlist):
            playlist = result
            tracks = result.tracks
        else:
            tracks = (result[0],) if result else ()
        if not tracks:
            logger.debug(
                "Track load returned no results guild=%s query=%r",
                session.guild_id,
                compact_external_log_text(query),
            )
            return MusicResult(
                MusicResultStatus.FAILURE,
                "Nothing found",
                reason=MusicResultReason.NOTHING_FOUND,
            )

        permitted = self._may_admit(session, player, channel_id, requester.user_id)
        entries = session.admit(
            player, tracks, requester, placement, permitted=permitted
        )
        if not entries:
            return MusicResult(
                MusicResultStatus.FAILURE,
                "The originating session no longer admits this request.",
                reason=MusicResultReason.PLAYER_CHANGED,
            )
        started, launch_interrupted = await self._launch_accepted(session, player)
        undo_entries = session.waiting_from(entries)
        response_placement = (
            "now" if started is not None and started.entry in entries else placement
        )
        if playlist is not None:
            return MusicResult(
                MusicResultStatus.SUCCESS,
                "Playlist added",
                data={
                    "type": "playlist",
                    "playlist": playlist,
                    "undo_entries": undo_entries,
                    "placement": response_placement,
                    "connection": connection_result,
                    "launch_interrupted": launch_interrupted,
                },
                reason=MusicResultReason.PLAYLIST_ADDED,
            )
        return MusicResult(
            MusicResultStatus.SUCCESS,
            "Track processed",
            data={
                "type": "track",
                "track": tracks[0],
                "undo_entries": undo_entries,
                "placement": response_placement,
                "connection": connection_result,
                "launch_interrupted": launch_interrupted,
            },
            reason=MusicResultReason.TRACK_PROCESSED,
        )

    def _may_admit(
        self,
        session: MusicSession,
        player: MusicPlayer,
        channel_id: int,
        requester_id: int,
    ) -> bool:
        channel = player.channel
        member = player.guild.get_member(requester_id)
        return (
            not self._closing
            and not self.voice_lifecycle.is_leaving(session.guild_id)
            and self.state.get_session(session.guild_id) is session
            and self.playback.usable(session, player)
            and isinstance(channel, (discord.VoiceChannel, discord.StageChannel))
            and channel.id == channel_id
            and member is not None
            and can_control_music(member, channel_id, action="join")
        )

    async def _launch_accepted(
        self,
        session: MusicSession,
        player: MusicPlayer,
    ) -> tuple[PlaybackAttempt | None, bool]:
        if player.current_attempt is not None:
            return None, False
        try:
            attempt = await self.playback.pump(session, player)
            return attempt, session.recovery_deadline is not None
        except EXPECTED_LAVALINK_IO_ERRORS as exc:
            logger.warning(
                "Accepted play launch interrupted guild=%s error=%s",
                session.guild_id,
                type(exc).__name__,
            )
            return None, True

    async def remove_queued_entries(
        self,
        guild_id: int,
        expected: Sequence[QueueEntry],
        requester_id: int,
    ) -> MusicResult[tuple[QueueEntry, ...]]:
        """Remove requests owned by this requester, even during recovery."""
        session = self.state.get_session(guild_id)
        removed = session.remove_waiting(expected, requester_id) if session else ()
        if not removed:
            return MusicResult(
                MusicResultStatus.FAILURE,
                "Queued entries are stale",
                reason=MusicResultReason.STALE_QUEUE_ENTRIES,
            )
        return MusicResult(
            MusicResultStatus.SUCCESS,
            "Removed from queue",
            data=removed,
            reason=MusicResultReason.REMOVED_FROM_QUEUE,
        )

    def _handle_play_expected_failure(
        self, player: MusicPlayer, query: str, exc: Exception
    ) -> MusicResult[PlayResponseData | VoiceJoinResult]:
        query_text = compact_external_log_text(query)
        if isinstance(exc, mafic.TrackLoadException):
            message = compact_external_log_text(exc.message)
            cause = compact_external_log_text(exc.cause)
            message_format = (
                "Track load failure guild=%s query=%r severity=%s message=%r cause=%r"
            )
            logger.warning(
                message_format,
                player.guild.id,
                query_text,
                exc.severity,
                message,
                cause,
            )
        else:
            logger.warning(
                "Node unavailable during track load guild=%s query=%r error=%s",
                player.guild.id,
                query_text,
                type(exc).__name__,
            )
        safe_error = classify_music_exception(exc)
        status = (
            MusicResultStatus.FAILURE
            if isinstance(exc, mafic.TrackLoadException)
            else MusicResultStatus.ERROR
        )
        return MusicResult(status, safe_error.message, reason=safe_error.code)

    async def stop(
        self,
        guild_id: int,
        requester_id: int | None = None,
        text_channel_id: int | None = None,
    ) -> MusicResult[None]:
        player = self._operation_player(guild_id, context="stop")
        if isinstance(player, MusicResult):
            return player

        session = self.state.get_session(guild_id)
        if session is None:
            return self._missing_player_result(guild_id)
        ended = None
        try:
            async with player.operations:
                if (
                    not self.playback.usable(session, player)
                    or session.recovery_deadline is not None
                ):
                    return self._missing_player_result(guild_id)
                ended = session.stop(player)
                self._record_interaction_if_possible(
                    session, requester_id, text_channel_id
                )
                try:
                    await player.stop()
                except EXPECTED_LAVALINK_IO_ERRORS as exc:
                    return self._handle_player_io_failure(player, exc)
                except asyncio.CancelledError:
                    session.suspend()
                    raise
        finally:
            if ended is not None:
                await self.ui.controller.destroy_for_guild(
                    guild_id,
                    ControllerDestroyReason.MANUAL_STOP,
                    expected_attempt_id=ended.attempt_id,
                    expected_player=player,
                )

        return MusicResult(
            MusicResultStatus.SUCCESS, "Stopped", reason=MusicResultReason.STOPPED
        )

    async def skip(
        self,
        guild_id: int,
        requester_id: int | None = None,
        text_channel_id: int | None = None,
        *,
        expected: PlaybackAttempt | None = None,
    ) -> MusicResult[SkipTrackData]:
        player = self._operation_player(guild_id, context="skip")
        if isinstance(player, MusicResult):
            return player

        session = self.state.get_session(guild_id)
        if session is None:
            return self._missing_player_result(guild_id)
        try:
            skipped_attempt, started_attempt = await self.playback.advance(
                session, player, self.ui.controller, expected=expected
            )
        except EXPECTED_LAVALINK_IO_ERRORS as exc:
            return self._handle_player_io_failure(player, exc)

        self._record_interaction_if_possible(session, requester_id, text_channel_id)

        return MusicResult(
            MusicResultStatus.SUCCESS,
            "Skipped",
            data={
                "before": skipped_attempt.entry.track if skipped_attempt else None,
                "after": started_attempt.entry.track if started_attempt else None,
            },
            reason=MusicResultReason.SKIPPED,
        )

    async def pause(self, guild_id: int) -> MusicResult[None]:
        return await self._set_paused(guild_id, paused=True)

    async def resume(self, guild_id: int) -> MusicResult[None]:
        return await self._set_paused(guild_id, paused=False)

    async def _set_paused(self, guild_id: int, *, paused: bool) -> MusicResult[None]:
        player = self._operation_player(
            guild_id, context="pause" if paused else "resume"
        )
        if isinstance(player, MusicResult):
            return player
        try:
            async with player.operations:
                if self.connection.get_player(player.guild.id) is not player:
                    raise mafic.PlayerNotConnected
                await player.update(pause=paused)
        except EXPECTED_LAVALINK_IO_ERRORS as exc:
            return self._handle_player_io_failure(player, exc)
        return MusicResult(
            MusicResultStatus.SUCCESS,
            "Paused" if paused else "Resumed",
            reason=MusicResultReason.PAUSED if paused else MusicResultReason.RESUMED,
        )

    async def shuffle(
        self,
        guild_id: int,
        requester_id: int | None = None,
        text_channel_id: int | None = None,
    ) -> MusicResult[None]:
        player = self._operation_player(guild_id, context="shuffle")
        if isinstance(player, MusicResult):
            return player
        session = self.state.get_session(guild_id)
        if session is None:
            return self._missing_player_result(guild_id)
        session.shuffle()

        self._record_interaction_if_possible(session, requester_id, text_channel_id)

        return MusicResult(
            MusicResultStatus.SUCCESS, "Shuffled", reason=MusicResultReason.SHUFFLED
        )

    async def rotate(
        self,
        guild_id: int,
        requester_id: int | None = None,
        text_channel_id: int | None = None,
    ) -> MusicResult[RotateTrackData]:
        player = self._operation_player(guild_id, context="rotate")
        if isinstance(player, MusicResult):
            return player

        session = self.state.get_session(guild_id)
        if session is None:
            return self._missing_player_result(guild_id)
        try:
            moved_attempt, started_attempt = await self.playback.advance(
                session, player, self.ui.controller, rotate=True
            )
        except EXPECTED_LAVALINK_IO_ERRORS as exc:
            return self._handle_player_io_failure(player, exc)

        if not moved_attempt:
            return MusicResult(
                MusicResultStatus.FAILURE,
                "Nothing playing",
                reason=MusicResultReason.NOTHING_PLAYING,
            )

        self._record_interaction_if_possible(session, requester_id, text_channel_id)

        return MusicResult(
            MusicResultStatus.SUCCESS,
            "Rotated",
            data={
                "skipped": moved_attempt.entry.track,
                "next": started_attempt.entry.track if started_attempt else None,
            },
            reason=MusicResultReason.ROTATED,
        )

    async def set_volume(self, guild_id: int, volume: int) -> MusicResult[int]:
        if self._voice_transition_in_progress(guild_id):
            return MusicResult(
                MusicResultStatus.FAILURE,
                MUSIC_RECOVERING_MESSAGE,
                reason=MusicResultReason.RECOVERING,
            )
        async with self.volume_settings.operation(guild_id, desired=volume) as current:
            player = self.connection.get_player(guild_id)
            if player:
                try:
                    async with player.operations:
                        if self.connection.get_player(guild_id) is player:
                            await player.set_volume(current)
                except EXPECTED_LAVALINK_IO_ERRORS as exc:
                    return self._handle_player_io_failure(player, exc)
        return MusicResult(
            MusicResultStatus.SUCCESS,
            "Volume set",
            data=volume,
            reason=MusicResultReason.VOLUME_SET,
        )

    async def get_volume(self, guild_id: int) -> int:
        return await self.volume_repo.get_volume(guild_id)

    async def set_repeat(
        self,
        guild_id: int,
        mode: RepeatMode | None = None,
        requester_id: int | None = None,
        text_channel_id: int | None = None,
    ) -> MusicResult[RepeatModeData]:
        player = self._operation_player(guild_id, context="set_repeat")
        if isinstance(player, MusicResult):
            return player

        session = self.state.get_session(guild_id)
        if session is None:
            return self._missing_player_result(guild_id)
        updated, previous = session.set_repeat(mode)

        self._record_interaction_if_possible(session, requester_id, text_channel_id)

        return MusicResult(
            MusicResultStatus.SUCCESS,
            "Repeat updated",
            data={"mode": updated, "previous": previous},
            reason=MusicResultReason.REPEAT_UPDATED,
        )

    async def get_queue(self, guild_id: int) -> MusicResult[QueueSnapshot]:
        session = self.state.get_session(guild_id)
        if session is None:
            return self._missing_player_result(guild_id, context="get_queue")
        snapshot = session.snapshot()
        if not snapshot.queue and snapshot.current is None:
            return MusicResult(
                MusicResultStatus.FAILURE,
                "Queue empty",
                reason=MusicResultReason.QUEUE_EMPTY,
            )

        return MusicResult(
            MusicResultStatus.SUCCESS,
            "Retrieved",
            data=snapshot,
            reason=MusicResultReason.QUEUE_RETRIEVED,
        )

    async def get_queue_duration(self, guild_id: int) -> int:
        session = self.state.get_session(guild_id)
        if session is None:
            return 0
        total = session.waiting_duration
        if session.current is not None:
            player = session.player
            position = session.current.position or 0
            if (
                player
                and player.current_attempt
                and player.observes(player.current_attempt)
            ):
                position = player.position
            total += max(0, session.current.entry.track.length - position)
        return total

    def _operation_player(
        self, guild_id: int, *, context: str
    ) -> MusicPlayer | MusicResult[Never]:
        """Reject mutations during recovery before looking up an active player."""
        if self._voice_transition_in_progress(guild_id):
            return MusicResult(
                MusicResultStatus.FAILURE,
                MUSIC_RECOVERING_MESSAGE,
                reason=MusicResultReason.RECOVERING,
            )
        player = self.connection.get_player(guild_id)
        if player is None:
            return self._missing_player_result(guild_id, context=context)
        return player

    def _missing_player_result(
        self, guild_id: int | None = None, *, context: str | None = None
    ) -> MusicResult[T]:
        if self.connection.is_known_unavailable():
            logger.info(
                "Node unavailable for music operation guild=%s context=%s",
                guild_id,
                context,
            )
            return MusicResult[T](
                MusicResultStatus.FAILURE,
                MUSIC_SERVICE_UNAVAILABLE_MESSAGE,
                reason=MusicErrorCode.MUSIC_NODE_UNAVAILABLE,
            )
        return player_fail_result(guild_id, context=context)

    def _handle_player_io_failure[T](
        self, player: MusicPlayer, exc: Exception
    ) -> MusicResult[T]:
        session = self.state.get_session(player.guild.id)
        if session is not None and session.player is player:
            session.suspend()
        logger.warning(
            "Music operation interrupted guild=%s error=%s",
            player.guild.id,
            type(exc).__name__,
        )
        safe_error = classify_music_exception(exc)
        return MusicResult(
            MusicResultStatus.FAILURE, safe_error.message, reason=safe_error.code
        )

    async def check_auto_leave(self) -> None:
        """Check for guilds that have been empty for too long."""
        for guild_id, session in tuple(self.state.sessions.items()):
            if self.state.get_session(guild_id) is not session:
                continue
            if session.recovery_expired:
                try:
                    await self._expire_recovery(guild_id)
                except Exception:
                    logger.exception(
                        "Failed to expire music recovery guild=%s", guild_id
                    )
        for timer in self.state.get_expired_timers(settings.MUSIC_AUTO_LEAVE_TIMEOUT):
            try:
                await self._leave_expired(timer)
            except Exception:
                logger.exception("Failed to auto-leave guild %s", timer.guild_id)
        await self.voice_lifecycle.recover_sessions()

    async def _expire_recovery(self, guild_id: int) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            await self.end_session(guild_id)
        else:
            await self.leave(guild)

    async def _leave_expired(self, timer: EmptyChannelTimer) -> None:
        session = self.state.get_session(timer.guild_id)
        guild = self.bot.get_guild(timer.guild_id)
        channel = session.channel if session is not None else None
        if (
            guild is not None
            and channel is not None
            and self.state.is_current_timer(timer)
            and self.voice_lifecycle.empty_channel_reason(channel) is not None
        ):
            logger.info(
                "Auto-leave timer expired for guild %s (%s)",
                timer.guild_id,
                timer.reason,
            )
            await self.leave(guild)

    async def end_session(self, guild_id: int) -> None:
        """End the music session and dispatch the event."""
        session = self.state.end_session(guild_id)
        dispatch_music_session_end(self.bot, guild_id, session)

    async def cleanup(self) -> None:
        """Stop recovery producers before disconnecting and disposing voice I/O."""
        self._closing = True
        await self.playback_events.cleanup()
        await self.voice_lifecycle.cleanup()
        await self.connection.stop_connecting()
        try:
            for guild in self.bot.guilds:
                if guild.voice_client or self.state.get_session(guild.id):
                    await self.leave(guild)
        finally:
            pool_closed = await self.connection.cleanup()
            self._initialized = False
        if pool_closed:
            logger.info("CoreMusicService cleaned up.")


def player_fail_result(
    guild_id: int | None = None, *, context: str | None = None
) -> MusicResult[T]:
    """Create a standardized failure result when a music player is missing."""
    if guild_id is not None:
        suffix = f" ({context})" if context else ""
        logger.debug("No player for guild_id=%s%s", guild_id, suffix)
    return MusicResult(
        MusicResultStatus.FAILURE, "No player", reason=MusicResultReason.NO_PLAYER
    )
