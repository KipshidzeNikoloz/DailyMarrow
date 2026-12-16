"""Tests for persistent per-account login throttling."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import login_throttle


class LoginThrottleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-throttle-test-")
        self._saved = (config.NEWS_DIR, config.LOGIN_MAX_FAILURES,
                       config.LOGIN_LOCKOUT_SECONDS, config.LOGIN_LOCKOUT_MAX_SECONDS)
        config.NEWS_DIR = Path(self.tmp.name)
        config.LOGIN_MAX_FAILURES = 3
        config.LOGIN_LOCKOUT_SECONDS = 30
        config.LOGIN_LOCKOUT_MAX_SECONDS = 120

    def tearDown(self):
        (config.NEWS_DIR, config.LOGIN_MAX_FAILURES,
         config.LOGIN_LOCKOUT_SECONDS, config.LOGIN_LOCKOUT_MAX_SECONDS) = self._saved
        self.tmp.cleanup()

    def test_backoff_threshold_persists_and_clear_resets(self):
        for expected in (1, 2):
            res = login_throttle.record_failure("Alice", ip="1.2.3.4", now=100.0)
            self.assertEqual(res["failures"], expected)
            self.assertEqual(res["locked_seconds"], 0)
            self.assertEqual(login_throttle.remaining_seconds("alice", now=101.0), 0)
        res = login_throttle.record_failure("alice", ip="1.2.3.4", now=100.0)
        self.assertEqual(res["failures"], 3)
        self.assertEqual(res["locked_seconds"], 30)
        self.assertEqual(login_throttle.remaining_seconds("ALICE", now=105.0), 25)
        path = login_throttle._path()
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        entries = login_throttle.list_entries(now=105.0)
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0]["locked"])
        self.assertEqual(entries[0]["remaining_seconds"], 25)

        # After the lock expires, another failure escalates the backoff.
        res = login_throttle.record_failure("alice", now=131.0)
        self.assertEqual(res["locked_seconds"], 60)

        self.assertTrue(login_throttle.clear("alice"))
        self.assertFalse(login_throttle.clear("alice"))
        self.assertEqual(login_throttle.remaining_seconds("alice", now=135.0), 0)
        self.assertEqual(login_throttle.list_entries(now=135.0), [])

    def test_cap_escalation_and_clear_all(self):
        res = {}
        now = 1000.0
        for _ in range(8):
            res = login_throttle.record_failure("bob", now=now)
            now += max(1, int(res["locked_seconds"])) + 1
        self.assertEqual(res["locked_seconds"], 120)
        login_throttle.record_failure("carol", now=now)
        self.assertEqual(len(login_throttle.list_entries(now=now)), 2)
        self.assertEqual(login_throttle.clear_all(), 2)
        self.assertEqual(login_throttle.clear_all(), 0)

    def test_oversized_keys_are_hashed_and_bounded(self):
        huge = "X" * 500_000
        res = login_throttle.record_failure(huge, now=100.0)
        self.assertEqual(res["failures"], 1)
        self.assertTrue(login_throttle._key(huge).startswith("sha256:"))
        self.assertLess(len(login_throttle._path().read_text("utf-8")), 2048)
        self.assertEqual(login_throttle.remaining_seconds(huge, now=101.0), 0)

    def test_locked_entries_survive_dummy_eviction(self):
        with mock.patch.object(login_throttle, "MAX_TRACKED_ENTRIES", 3):
            for _ in range(3):
                login_throttle.record_failure("bob", now=100.0)
            self.assertGreater(login_throttle.remaining_seconds("bob", now=101.0), 0)
            for i in range(8):
                login_throttle.record_failure(f"dummy{i}", now=101.0 + i)
            self.assertGreater(login_throttle.remaining_seconds("bob", now=115.0), 0)
            data = login_throttle._path().read_text("utf-8")
            self.assertLessEqual(len(data), 4096)

    def test_stale_failures_expire(self):
        login_throttle.record_failure("dave", now=10.0)
        self.assertEqual(login_throttle.remaining_seconds("dave", now=20.0), 0)
        self.assertEqual(login_throttle.list_entries(now=10.0 + 3601.0), [])


if __name__ == "__main__":
    unittest.main()
