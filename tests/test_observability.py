"""Tests for structured logs, audit log, and readiness checks."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import observability
import storage


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self._saved_news_dir = config.NEWS_DIR
        self._saved_min_mb = config.READINESS_MIN_FREE_MB
        self.tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-obs-test-")
        self.news = Path(self.tmp.name)
        config.NEWS_DIR = self.news
        config.READINESS_MIN_FREE_MB = 0

    def tearDown(self):
        config.NEWS_DIR = self._saved_news_dir
        config.READINESS_MIN_FREE_MB = self._saved_min_mb
        self.tmp.cleanup()

    def test_audit_log_is_private_json_lines_and_read_newest_first(self):
        observability.audit("login_failed", actor="mallory", ip="1.2.3.4")
        observability.audit("login", actor="alice", ip="1.2.3.4", details={"role": "admin"})
        path = observability.audit_path()
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        lines = path.read_text("utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0])["event"], "login_failed")
        items = observability.read_audit(limit=1)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["event"], "login")
        self.assertEqual(items[0]["details"], {"role": "admin"})

    def test_audit_truncates_oversized_actor_and_ip(self):
        observability.audit("login_failed", actor="x" * 500000, ip="1" * 200)
        path = observability.audit_path()
        self.assertLess(path.stat().st_size, 2048)
        item = observability.read_audit(limit=1)[0]
        self.assertEqual(len(item["actor"]), 128)
        self.assertEqual(len(item["ip"]), 64)

    def test_log_event_writes_json_line(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            observability.log_event("worker_started", count=2, mode="daemon")
        payload = json.loads(buf.getvalue().strip())
        self.assertEqual(payload["event"], "worker_started")
        self.assertEqual(payload["level"], "info")
        self.assertEqual(payload["count"], 2)

    def test_readiness_ok_and_failure_cases(self):
        storage.write_worker_status({
            "last_heartbeat_at": storage.now_iso(), "pid": 1, "mode": "daemon"
        })
        result = observability.readiness()
        self.assertTrue(result["ok"], result)
        for key in ("news_dir", "disk", "worker", "backlog", "search_index"):
            self.assertIn(key, result["checks"])

        storage.write_worker_status({
            "last_heartbeat_at": "2020-01-01T00:00:00Z", "pid": 1, "mode": "daemon"
        })
        self.assertFalse(observability.readiness()["ok"])

        storage.write_worker_status({
            "last_heartbeat_at": storage.now_iso(), "pid": 1, "mode": "daemon"
        })
        with mock.patch.object(
            observability.shutil,
            "disk_usage",
            return_value=mock.Mock(free=10 * 1024 * 1024),
        ), mock.patch.object(config, "READINESS_MIN_FREE_MB", 100):
            self.assertFalse(observability.readiness()["ok"])

    def test_readiness_reports_stale_running_task(self):
        storage.write_worker_status({
            "last_heartbeat_at": storage.now_iso(), "pid": 1, "mode": "daemon"
        })
        storage.enqueue_task({
            "type": "article_extract",
            "payload": {"url": "https://example.com/stale"},
            "max_attempts": 1,
            "next_attempt_at": 100.0,
        })
        storage.claim_due_tasks(limit=10, now=200.0)
        result = observability.readiness()
        self.assertEqual(result["checks"]["backlog"]["stale_running"], 1)
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
