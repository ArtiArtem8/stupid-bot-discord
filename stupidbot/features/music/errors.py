"""Music failure classification and bounded external diagnostics."""

from __future__ import annotations

from dataclasses import dataclass

import aiohttp
import mafic
from mafic.errors import RequestNotSent

from stupidbot.common.text import truncate_text
from stupidbot.features.music.results import (
    MUSIC_SERVICE_UNAVAILABLE_MESSAGE,
    MusicErrorCode,
)

EXTERNAL_LOG_TEXT_LIMIT = 320
NODE_TRANSPORT_ERRORS = (aiohttp.ClientError,)

PLAYER_LIFECYCLE_ERRORS = (
    mafic.HTTPNotFound,
    mafic.PlayerNotConnected,
)


class NodeNotConnectedError(RuntimeError):
    """Raised when Lavalink node is not connected."""


EXPECTED_LAVALINK_IO_ERRORS = (
    *NODE_TRANSPORT_ERRORS,
    TimeoutError,
    *PLAYER_LIFECYCLE_ERRORS,
    mafic.PlayerException,
    mafic.HTTPException,
    RequestNotSent,
    NodeNotConnectedError,
)


_TRACK_LAUNCH_REFUSALS = frozenset({400, 422})
_CONFIRMED_LAUNCH_REFUSALS = _TRACK_LAUNCH_REFUSALS | {401, 403, 405}


def launch_refused(exc: mafic.HTTPException) -> bool:
    """Identify HTTP refusals that confirm Lavalink did not accept the launch."""
    # A refused launch can still have changed voice, pause or volume.
    return exc.status in _CONFIRMED_LAUNCH_REFUSALS


def track_launch_refused(exc: mafic.HTTPException) -> bool:
    """Identify a refusal attributable to this track rather than the node.

    Authorization and method failures can affect every launch on the node.
    They release the wire token but must not consume the waiting queue.
    """
    return exc.status in _TRACK_LAUNCH_REFUSALS


def compact_external_log_text(
    value: object | None,
    *,
    limit: int = EXTERNAL_LOG_TEXT_LIMIT,
) -> str | None:
    """Normalize external failure text for one-line operational logs.

    Whitespace is collapsed before truncation so the useful beginning of a
    multiline vendor diagnostic remains searchable without expanding the log
    record into a stack trace.
    """
    if value is None:
        return None

    text = " ".join(str(value).split())
    return truncate_text(text, width=limit, placeholder="…")


def is_player_lifecycle_error(exc: Exception) -> bool:
    """Return whether an error means the player lifecycle is no longer usable."""
    return isinstance(exc, PLAYER_LIFECYCLE_ERRORS) or (
        isinstance(exc, mafic.PlayerException)
        and not isinstance(exc, mafic.TrackLoadException)
    )


@dataclass(frozen=True, slots=True)
class UserFacingMusicError:
    """Safe error information that may be displayed to a user."""

    code: MusicErrorCode
    message: str


def classify_music_exception(exc: Exception) -> UserFacingMusicError:
    """Map implementation exceptions to short and stable user messages."""
    if isinstance(exc, mafic.TrackLoadException):
        return UserFacingMusicError(
            MusicErrorCode.SOURCE_UNAVAILABLE,
            "Не удалось загрузить трек. Источник временно недоступен или не ответил.",
        )
    if is_player_lifecycle_error(exc):
        return UserFacingMusicError(
            MusicErrorCode.PLAYER_DISCONNECTED,
            "Плеер потерял соединение. Попробуйте запустить трек ещё раз.",
        )
    if isinstance(
        exc,
        (*NODE_TRANSPORT_ERRORS, TimeoutError, RequestNotSent, NodeNotConnectedError),
    ):
        return UserFacingMusicError(
            MusicErrorCode.MUSIC_NODE_UNAVAILABLE,
            MUSIC_SERVICE_UNAVAILABLE_MESSAGE,
        )
    return UserFacingMusicError(
        MusicErrorCode.INTERNAL,
        "Внутренняя ошибка музыкального модуля. Детали записаны в лог.",
    )
