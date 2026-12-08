"""Tests for music state manager sessions and timers."""

import unittest
from typing import override
from unittest.mock import patch

from stupidbot.features.music.runtime import state as state_module
from stupidbot.features.music.runtime.state import StateManager


class TestStateManager(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.manager = StateManager()

    def test_get_or_create_session(self) -> None:
        session = self.manager.get_or_create_session(123)
        self.assertEqual(session.guild_id, 123)
        self.assertEqual(self.manager.get_session(123), session)

        session2 = self.manager.get_or_create_session(123)
        self.assertIs(session2, session)

    def test_end_session(self) -> None:
        self.manager.get_or_create_session(123)

        sess = self.manager.end_session(123)
        if sess is None:
            self.fail("expected session to be returned before removal")
        self.assertEqual(sess.guild_id, 123)
        self.assertIsNone(self.manager.get_session(123))
        self.assertTrue(sess.ended)

    def test_timers(self) -> None:
        self.manager.start_timer(123, "empty")
        self.assertTrue(self.manager.is_timer_active(123))

        self.manager.cancel_timer(123)
        self.assertFalse(self.manager.is_timer_active(123))

    def test_get_expired_timers(self) -> None:
        with patch.object(state_module, "monotonic", side_effect=[100, 200, 200]):
            self.manager.start_timer(123, "test")
            expired = self.manager.get_expired_timers(timeout_duration=50)
            not_expired = self.manager.get_expired_timers(timeout_duration=200)
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0].guild_id, 123)
        self.assertEqual(len(not_expired), 0)
