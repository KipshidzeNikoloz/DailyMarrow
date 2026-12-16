"""Tests for private reader notes and saved-article exports."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import reader_notes
import storage


class ReaderNotesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-notes-test-")
        self._saved = config.NEWS_DIR
        config.NEWS_DIR = Path(self.tmp.name)
        storage.user_dir("alice").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        config.NEWS_DIR = self._saved
        self.tmp.cleanup()

    def test_normalize_note(self):
        self.assertEqual(reader_notes.normalize_note(None), "")
        self.assertEqual(reader_notes.normalize_note("  hello\r\nworld \r"), "hello\nworld")
        self.assertEqual(reader_notes.normalize_note(""), "")
        with self.assertRaises(ValueError):
            reader_notes.normalize_note("x" * 4001)
        with self.assertRaises(ValueError):
            reader_notes.normalize_note(123)

    def test_set_get_list_and_clear_notes(self):
        url = "https://news.example/note"
        sid = "a" * 64
        self.assertIsNone(reader_notes.get_note("alice", sid))
        entry = reader_notes.set_note("alice", sid, url, "Private thought", True)
        self.assertEqual(entry["note"], "Private thought")
        self.assertTrue(entry["bookmark"])
        self.assertEqual(reader_notes.get_note("alice", sid)["url"], url)
        self.assertEqual(len(reader_notes.list_notes("alice")), 1)
        path = reader_notes.notes_path("alice")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIsNone(reader_notes.set_note("alice", sid, url, "", False))
        self.assertEqual(reader_notes.load_notes("alice"), {})

    def test_export_saved_json_and_markdown(self):
        url = "https://news.example/export"
        sid = storage.article_sidecar_id(url)
        storage.write_article_sidecar(sid, {
            "schema_version": 1, "id": sid, "canonical_url": url,
            "title": "Export Story",
            "provenance": {"status": "ok", "extractor": "test", "word_count": 3},
            "body_text": "Export body paragraph.",
            "body_html": "<p>Export body paragraph.</p>",
        })
        storage.set_user_saved("alice", sid, {
            "url": url, "title": "Export Story", "source": "Wire",
            "saved_at": "2026-12-16T00:00:00Z", "tags": ["work"],
        }, saved=True)
        reader_notes.set_note("alice", sid, url, "Remember this", True)
        exported = reader_notes.export_saved("alice", "json")
        self.assertEqual(exported["count"], 1)
        payload = json.loads(exported["content"])
        item = payload["items"][0]
        self.assertEqual(item["title"], "Export Story")
        self.assertEqual(item["tags"], ["work"])
        self.assertEqual(item["note"], "Remember this")
        self.assertTrue(item["bookmark"])
        self.assertEqual(item["body_text"], "Export body paragraph.")
        md = reader_notes.export_saved("alice", "markdown")
        self.assertIn("Export Story", md["content"])
        self.assertIn("Export body paragraph.", md["content"])
        self.assertIn("work", md["content"])
        self.assertIn("Remember this", md["content"])
        self.assertIn("Bookmarked:** yes", md["content"])
        with self.assertRaises(ValueError):
            reader_notes.export_saved("alice", "opml")

    def test_markdown_export_escapes_links_and_requires_http(self):
        sid = storage.article_sidecar_id("javascript:alert(1)")
        storage.write_article_sidecar(sid, {
            "schema_version": 1, "id": sid, "canonical_url": "javascript:alert(1)",
            "title": "Bad [title]\nnext", "body_text": "",
        })
        storage.set_user_saved(
            "alice", sid, {"url": "javascript:alert(1)", "title": "Bad", "saved_at": "2026-01-01"}, saved=True
        )
        sid2 = storage.article_sidecar_id("https://news.example/a(b)")
        storage.write_article_sidecar(sid2, {
            "schema_version": 1, "id": sid2, "canonical_url": "https://news.example/a(b)",
            "title": "A [b]\nc", "body_text": "",
        })
        storage.set_user_saved(
            "alice", sid2,
            {"url": "https://news.example/a(b)", "title": "A [b]\nc", "saved_at": "2026-01-02"},
            saved=True,
        )
        md = reader_notes.export_saved("alice", "markdown")["content"]
        self.assertNotIn("javascript:", md)
        self.assertIn("\\[", md)
        self.assertIn("%28b%29", md)
        self.assertIn(r"A \[b\] c", md)
        self.assertNotIn("\n## A [b]\nc", md)


if __name__ == "__main__":
    unittest.main()
