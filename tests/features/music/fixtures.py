"""Shared factories for music tests."""

from __future__ import annotations

import secrets
from collections.abc import Mapping

import mafic
from mafic.typings import JSONValue, TrackWithInfo
from mafic.typings import Player as PlayerPayload

from stupidbot.features.music.playback.models import QueueEntry, TrackRequester


def make_track(identifier: str, *, length: int = 1000) -> mafic.Track:
    return mafic.Track(
        track_id=f"encoded-{identifier}",
        identifier=identifier,
        seekable=True,
        author="artist",
        length=length,
        stream=False,
        position=0,
        title=f"Track {identifier}",
        uri=f"https://example.com/{identifier}",
        artwork_url=None,
        isrc=None,
        source="test",
    )


def track_payload(
    track: mafic.Track, metadata: Mapping[str, JSONValue]
) -> TrackWithInfo:
    return {
        "encoded": track.id,
        "info": {
            "identifier": track.identifier,
            "isSeekable": track.seekable,
            "author": track.author,
            "length": track.length,
            "isStream": track.stream,
            "position": track.position,
            "title": track.title,
            "uri": track.uri,
            "sourceName": track.source,
            "artworkUrl": track.artwork_url,
            "isrc": track.isrc,
        },
        "userData": dict(metadata),
        "pluginInfo": dict(track.plugin_info),
    }


def player_payload(
    guild_id: int,
    track: mafic.Track | None = None,
    *,
    paused: bool = False,
    position: int = 0,
) -> PlayerPayload:
    return {
        "guildId": str(guild_id),
        "track": track_payload(track, track.user_data) if track else None,
        "paused": paused,
        "volume": 100,
        "filters": {},
        "state": {"time": 1000, "position": position, "connected": True, "ping": 1},
        "voice": {
            "sessionId": "session",
            "token": secrets.token_hex(16),
            "endpoint": "voice.example.com",
            "channelId": "10",
        },
    }


def make_playlist(name: str, tracks: list[mafic.Track]) -> mafic.Playlist:
    return mafic.Playlist(
        info={"name": name, "selectedTrack": -1},
        tracks=[track_payload(track, track.user_data) for track in tracks],
        plugin_info={},
    )


def make_entry(
    identifier: str,
    *,
    entry_id: int = 1,
    requester_id: int | None = None,
    length: int = 1000,
) -> QueueEntry:
    requester = TrackRequester(requester_id) if requester_id is not None else None
    return QueueEntry(entry_id, make_track(identifier, length=length), requester)
