"""Tests for per-user archive and saved/read-later persistence."""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import storage


class LibraryStorageTests(unittest.TestCase):
    def setUp(self):
        self._saved_news_dir = config.NEWS_DIR
        self.tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-library-test-")
        config.NEWS_DIR = Path(self.tmp.name).resolve()

    def tearDown(self):
        config.NEWS_DIR = self._saved_news_dir
        self.tmp.cleanup()

    def test_merge_archive_adds_updates_and_preserves_archived_at(self):
        sid = hashlib.sha256(b"https://example.com/a").hexdigest()
        count = storage.merge_user_archive("alice", {
            sid: {
                "url": "https://example.com/a",
                "title": "First title",
                "source": "Example",
                "feed_url": "https://example.com/rss",
                "published_at": "2026-12-15T10:00:00Z",
            },
            "not-a-sid": {"title": "ignored"},
        })
        self.assertEqual(count, 1)
        archive = storage.load_user_archive("alice")
        self.assertEqual(archive[sid]["title"], "First title")
        archived_at = archive[sid]["archived_at"]
        self.assertTrue(archived_at)

        count = storage.merge_user_archive("alice", {
            sid: {"title": "Updated title"},
        })
        self.assertEqual(count, 0)
        archive = storage.load_user_archive("alice")
        self.assertEqual(archive[sid]["title"], "Updated title")
        self.assertEqual(archive[sid]["archived_at"], archived_at)
        self.assertEqual(storage.archive_sidecar_ids("alice"), {sid})
        self.assertEqual(storage.archive_sidecar_ids("bob"), set())

    def test_saved_toggle_persists_metadata_and_returns_items(self):
        sid = hashlib.sha256(b"https://example.com/saved").hexdigest()
        items = storage.set_user_saved("alice", sid, {
            "url": "https://example.com/saved",
            "title": "Saved story",
            "source": "Example",
        }, saved=True)
        self.assertEqual(set(items), {sid})
        saved_at = items[sid]["saved_at"]
        self.assertEqual(items[sid]["sidecar_id"], sid)
        self.assertTrue(saved_at)

        items = storage.set_user_saved("alice", sid, {"title": "Saved story v2"}, saved=True)
        self.assertEqual(items[sid]["title"], "Saved story v2")
        self.assertEqual(items[sid]["saved_at"], saved_at)
        self.assertEqual(storage.saved_sidecar_ids("alice"), {sid})

        items = storage.set_user_saved("alice", sid, saved=False)
        self.assertEqual(items, {})
        self.assertEqual(storage.saved_sidecar_ids("alice"), set())
        self.assertFalse(storage.user_saved_path("alice").with_name("missing").exists())

    def test_clear_archive_and_paths(self):
        sid = hashlib.sha256(b"https://example.com/b").hexdigest()
        storage.merge_user_archive("alice", {sid: {"url": "https://example.com/b"}})
        self.assertTrue(storage.user_archive_path("alice").is_file())
        self.assertTrue(storage.user_saved_path("alice").name == "saved.json")
        self.assertEqual(storage.clear_user_archive("alice"), 1)
        self.assertEqual(storage.load_user_archive("alice"), {})


if __name__ == "__main__":
    unittest.main()
