"""Tests for user-safe music error classification."""

import unittest

import aiohttp
import mafic

from stupidbot.features.music.errors import (
    NodeNotConnectedError,
    classify_music_exception,
    compact_external_log_text,
    launch_refusal_scope,
)
from stupidbot.features.music.results import (
    MUSIC_SERVICE_UNAVAILABLE_MESSAGE,
    MusicErrorCode,
)


class TestMusicErrors(unittest.TestCase):
    def test_compact_external_log_text_normalizes_and_bounds_text(self) -> None:
        self.assertIsNone(compact_external_log_text(None, limit=12))
        self.assertEqual(
            compact_external_log_text("  first\n\tsecond  ", limit=20),
            "first second",
        )

        truncated = compact_external_log_text("first second third", limit=12)

        if truncated is None:
            self.fail("Non-None input unexpectedly produced None")
        self.assertEqual(truncated, "first secon…")
        self.assertEqual(len(truncated), 12)

    def test_launch_refusal_scope_distinguishes_confirmed_refusals(self) -> None:
        expected = {
            400: "track",
            422: "track",
            401: "node",
            403: "node",
            405: "node",
            500: None,
        }
        for status, scope in expected.items():
            with self.subTest(status=status):
                error = mafic.HTTPException(status, "launch rejected")
                self.assertEqual(launch_refusal_scope(error), scope)

    def test_node_failure_is_music_node_unavailable(self) -> None:
        result = classify_music_exception(NodeNotConnectedError("secret details"))

        self.assertEqual(result.code, MusicErrorCode.MUSIC_NODE_UNAVAILABLE)
        self.assertNotIn("secret details", result.message)

    def test_unexpected_exception_is_not_exposed(self) -> None:
        result = classify_music_exception(RuntimeError("raw backend response"))

        self.assertEqual(result.code, MusicErrorCode.INTERNAL)
        self.assertNotIn("raw backend response", result.message)

    def test_player_lifecycle_failures_use_disconnected_message(self) -> None:
        expected_message = (
            "Плеер потерял соединение. Попробуйте запустить трек ещё раз."
        )

        for error in (mafic.PlayerNotConnected(), mafic.HTTPNotFound("missing")):
            with self.subTest(error=type(error).__name__):
                result = classify_music_exception(error)

                self.assertEqual(result.code, MusicErrorCode.PLAYER_DISCONNECTED)
                self.assertEqual(result.message, expected_message)

    def test_track_load_failure_uses_source_unavailable_message(self) -> None:
        error = mafic.TrackLoadException(
            message="load failed",
            severity="common",
            cause="backend detail",
        )

        result = classify_music_exception(error)

        self.assertEqual(result.code, MusicErrorCode.SOURCE_UNAVAILABLE)
        self.assertEqual(
            result.message,
            "Не удалось загрузить трек. Источник временно недоступен или не ответил.",
        )

    def test_node_transport_failures_use_service_unavailable_message(self) -> None:
        for error in (
            mafic.TrackLoadProtocolError("unexpected load type"),
            aiohttp.ClientConnectionError("down"),
            TimeoutError("timed out"),
        ):
            with self.subTest(error=type(error).__name__):
                result = classify_music_exception(error)

                self.assertEqual(
                    result.code,
                    MusicErrorCode.MUSIC_NODE_UNAVAILABLE,
                )
                self.assertEqual(result.message, MUSIC_SERVICE_UNAVAILABLE_MESSAGE)
