"""Lifetime and memory limits of completed profile media."""

import unittest
from unittest.mock import patch

from stupidbot.features.voice.profile import media as media_module
from stupidbot.features.voice.profile.media import ProfileMedia, _MediaCache


class TestMediaCache(unittest.TestCase):
    def test_expiry_counts_from_each_render_and_clear_releases_media(self) -> None:
        cache = _MediaCache()
        media = ProfileMedia(b"png", "png")
        with patch.object(media_module, "monotonic", return_value=0):
            cache.put("short", media, ttl=15)
            cache.put("normal", media)
        with patch.object(media_module, "monotonic", return_value=15):
            self.assertIsNone(cache.get("short"))
            self.assertIs(cache.get("normal"), media)
            cache.clear()
            self.assertIsNone(cache.get("normal"))

    def test_still_fallback_counts_towards_byte_limit_and_eviction(self) -> None:
        cache = _MediaCache(byte_limit=7)
        animated = ProfileMedia(b"webp", "webp", b"png")
        cache.put("animated", animated)
        self.assertIs(cache.get("animated"), animated)
        still = ProfileMedia(b"png", "png")
        cache.put("still", still)
        self.assertIsNone(cache.get("animated"))
        self.assertIs(cache.get("still"), still)
        cache.put("oversized", ProfileMedia(b"oversized", "png"))
        self.assertIsNone(cache.get("oversized"))
        self.assertIs(cache.get("still"), still)

    def test_recency_and_replacement_use_current_size(self) -> None:
        cache = _MediaCache(entries=2, byte_limit=6)
        still = ProfileMedia(b"png", "png")
        cache.put("keep", still)
        cache.put("evict", still)
        self.assertIs(cache.get("keep"), still)
        cache.put("new", still)
        cache.put("keep", still)
        self.assertIsNone(cache.get("evict"))
        self.assertIs(cache.get("new"), still)
        self.assertIs(cache.get("keep"), still)
