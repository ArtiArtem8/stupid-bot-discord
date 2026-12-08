"""Queue-entry identity and enqueue results."""

import unittest
from dataclasses import FrozenInstanceError

from stupidbot.features.music.playback.models import (
    PlaybackAttempt,
    QueueEntry,
    TrackRequester,
)
from tests.features.music.fixtures import make_track


class TestPlaybackIdentityModels(unittest.TestCase):
    def test_queue_entry_and_attempt_are_immutable_and_distinct(self) -> None:
        requester = TrackRequester(1, 2)
        entry = QueueEntry(3, make_track("track"), requester)
        attempt = PlaybackAttempt(4, entry)

        self.assertEqual(attempt.attempt_id, 4)
        self.assertIs(attempt.entry, entry)
        self.assertFalse(hasattr(entry, "__dict__"))
        with self.assertRaises(FrozenInstanceError):
            entry.__setattr__("entry_id", 5)
