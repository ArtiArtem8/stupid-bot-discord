from dataclasses import dataclass

from discord.ext import commands

from stupidbot.features.music.discord.controller_delivery import UIOrchestrator
from stupidbot.features.music.discord.views.controller import TrackControllerManager
from stupidbot.features.music.repository import VolumeStore
from stupidbot.features.music.runtime.connection import ConnectionManager
from stupidbot.features.music.runtime.playback_events import PlaybackEventHandlers
from stupidbot.features.music.runtime.recovery import SessionPlayback
from stupidbot.features.music.runtime.state import StateManager
from stupidbot.features.music.runtime.voice_lifecycle import VoiceLifecycleHandlers
from stupidbot.features.music.service import CoreMusicService
from stupidbot.features.music.volume import VolumeSettings


@dataclass(frozen=True, slots=True)
class MusicComponents:
    """Stateful objects owned by one music cog instance."""

    service: CoreMusicService
    connection: ConnectionManager
    state: StateManager
    volumes: VolumeStore
    controllers: TrackControllerManager
    ui: UIOrchestrator
    playback: SessionPlayback
    playback_events: PlaybackEventHandlers
    voice_lifecycle: VoiceLifecycleHandlers


def create_music_components(bot: commands.Bot, volumes: VolumeStore) -> MusicComponents:
    """Build the explicit music object graph for one cog lifecycle."""
    connection = ConnectionManager(bot)
    state = StateManager()
    volume_settings = VolumeSettings(volumes)
    playback = SessionPlayback(bot, connection, volume_settings)
    controllers = TrackControllerManager(bot, connection, state, playback)
    ui = UIOrchestrator(bot, controllers, state)
    voice_lifecycle = VoiceLifecycleHandlers(bot, connection, state, ui, playback)
    playback_events = PlaybackEventHandlers(
        bot,
        connection,
        state,
        ui,
        playback,
    )
    service = CoreMusicService(
        bot,
        connection,
        state,
        volume_settings,
        playback_events,
        playback,
        voice_lifecycle,
        ui,
    )
    return MusicComponents(
        service=service,
        connection=connection,
        state=state,
        volumes=volumes,
        controllers=controllers,
        ui=ui,
        playback=playback,
        playback_events=playback_events,
        voice_lifecycle=voice_lifecycle,
    )
