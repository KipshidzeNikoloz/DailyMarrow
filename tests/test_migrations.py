"""Tests for storage schema migration and compatibility guards."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import news_server
import storage


class SchemaMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-migrations-test-")
        self.root = Path(self.tmp.name)
        self._saved_news_dir = config.NEWS_DIR
        config.NEWS_DIR = self.root

    def tearDown(self):
        config.NEWS_DIR = self._saved_news_dir
        self.tmp.cleanup()

    def _write(self, rel, data):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_missing_schema_versions_are_stamped_and_existing_untouched(self):
        users = self._write("users.json", {"users": {"alice": {"role": "admin"}}})
        backlog = self._write("queue/backlog.json", {"tasks": []})
        index = self._write("store/podcasts/index.json", {"entries": {}})
        archive = self._write("users/alice/archive.json", {"items": {}})
        saved = self._write("users/alice/saved.json", {"schema_version": 1, "items": {}})
        res = storage.migrate_storage_schemas()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["migrated"], 4)
        for path in (users, backlog, index, archive, saved):
            data = json.loads(path.read_text("utf-8"))
            self.assertEqual(data["schema_version"], 1)
        self.assertEqual(json.loads(backlog.read_text("utf-8"))["tasks"], [])

    def test_future_or_invalid_schema_refuses_and_preserves_document(self):
        future = self._write("users.json", {"schema_version": 99, "users": []})
        bad = self._write("queue/backlog.json", {"schema_version": "one", "tasks": []})
        res = storage.migrate_storage_schemas()
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["problems"]), 2)
        self.assertEqual(json.loads(future.read_text("utf-8"))["schema_version"], 99)
        self.assertEqual(json.loads(bad.read_text("utf-8"))["schema_version"], "one")

    def test_corrupt_json_is_reported_without_quarantine_or_data_loss(self):
        users = self.root / "users.json"
        users.write_text("{broken", encoding="utf-8")
        res = storage.migrate_storage_schemas()
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["problems"]), 1)
        self.assertIn("not valid JSON", res["problems"][0]["error"])
        self.assertTrue(users.is_file())
        self.assertEqual(users.read_text("utf-8"), "{broken")
        self.assertEqual(list(self.root.glob("users.json.corrupt-*")), [])

    def test_server_main_refuses_to_start_on_corrupt_users_without_wiping(self):
        users = self.root / "users.json"
        users.write_text("{broken", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = news_server.main(["--host", "127.0.0.1", "--port", "0"])
        self.assertEqual(rc, 1)
        self.assertEqual(users.read_text("utf-8"), "{broken")
        self.assertEqual(list(self.root.glob("users.json.corrupt-*")), [])

    def test_server_main_refuses_to_start_on_future_schema(self):
        self._write("users.json", {"schema_version": 99, "users": {}})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = news_server.main(["--host", "127.0.0.1", "--port", "0"])
        self.assertEqual(rc, 1)
        self.assertIn("unsupported storage schema", err.getvalue())
        self.assertEqual(
            json.loads((self.root / "users.json").read_text("utf-8"))["schema_version"], 99
        )


if __name__ == "__main__":
    unittest.main()
