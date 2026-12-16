"""Tests for single-instance locking and graceful background shutdown."""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import news_server
import storage


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-runtime-test-")
        self._saved_news_dir = config.NEWS_DIR
        self.news = Path(self.tmp.name).resolve()
        config.NEWS_DIR = self.news

    def tearDown(self):
        config.NEWS_DIR = self._saved_news_dir
        self.tmp.cleanup()

    def test_instance_lock_is_exclusive(self):
        path = self.news / ".server.lock"
        first = storage.InstanceLock(path)
        second = storage.InstanceLock(path)
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        first.release()
        self.assertTrue(second.acquire())
        second.release()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_main_refuses_second_instance(self):
        holder = storage.InstanceLock(self.news / ".server.lock")
        self.assertTrue(holder.acquire())
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = news_server.main(["--host", "127.0.0.1", "--port", "0"])
            self.assertEqual(rc, 1)
            self.assertIn("already using", err.getvalue())
        finally:
            holder.release()

    def test_background_threads_stop_and_mark_worker_stopped(self):

        stop = news_server.threading.Event()
        with mock.patch.object(config, "WORKER_POLL_SECONDS", 0.05), \
                mock.patch.object(config, "REFRESH_INTERVAL_MINUTES", 0), \
                contextlib.redirect_stderr(io.StringIO()):
            threads = news_server._start_background_threads(stop)
            self.assertTrue(threads)
            time.sleep(0.15)
            stop.set()
            for thread in threads:
                thread.join(timeout=3.0)
                self.assertFalse(thread.is_alive(), thread.name)
        status = storage.read_worker_status()
        self.assertEqual(status.get("mode"), "stopped")


if __name__ == "__main__":
    unittest.main()
