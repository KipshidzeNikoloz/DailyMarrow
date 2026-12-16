"""Tests for backup.py archive creation and safe restore."""

from __future__ import annotations

import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import backup
import config


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-backup-test-")
        base = Path(self.tmp.name)
        self.news = base / "data"
        self.news.mkdir()
        self._saved_news_dir = config.NEWS_DIR
        config.NEWS_DIR = self.news

    def tearDown(self):
        config.NEWS_DIR = self._saved_news_dir
        self.tmp.cleanup()

    def _seed(self):
        (self.news / "users" / "alice").mkdir(parents=True)
        (self.news / "users.json").write_text('{"users":{}}', encoding="utf-8")
        (self.news / "users" / "alice" / "settings.json").write_text('{"timezone":""}', encoding="utf-8")
        (self.news / "queue").mkdir()
        (self.news / "queue" / "backlog.json").write_text('{"tasks":[]}', encoding="utf-8")
        (self.news / "queue" / "backlog.json.lock").write_text("", encoding="utf-8")
        (self.news / "search.db").write_bytes(b"rebuildable")
        (self.news / "search.db-wal").write_bytes(b"wal")
        (self.news / "tmp.tmp.123").write_text("tmp", encoding="utf-8")
        (self.news / "__pycache__").mkdir()
        (self.news / "__pycache__" / "x.pyc").write_bytes(b"pyc")

    def test_create_archive_excludes_transient_files_and_sets_private_mode(self):
        self._seed()
        dest = Path(self.tmp.name) / "backup.tar.gz"
        path = backup.create_archive(dest)
        self.assertEqual(path, dest)
        self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
        with tarfile.open(dest, "r:gz") as tf:
            names = sorted(tf.getnames())
        self.assertIn("users.json", names)
        self.assertIn("users/alice/settings.json", names)
        self.assertIn("queue/backlog.json", names)
        self.assertNotIn("search.db", names)
        self.assertNotIn("search.db-wal", names)
        self.assertNotIn("queue/backlog.json.lock", names)
        self.assertNotIn("tmp.tmp.123", names)
        self.assertNotIn("__pycache__/x.pyc", names)

    def test_create_refuses_destination_inside_news_dir(self):
        self._seed()
        with self.assertRaises(ValueError):
            backup.create_archive(self.news / "backup.tar.gz")

    def test_restore_replaces_data_and_keeps_pre_restore_backup(self):
        self._seed()
        archive = backup.create_archive(Path(self.tmp.name) / "backup.tar.gz")
        (self.news / "users.json").write_text('{"users":{"changed":true}}', encoding="utf-8")
        result = backup.restore_archive(archive)
        self.assertEqual(result["files"], 3)
        self.assertEqual((self.news / "users.json").read_text("utf-8"), '{"users":{}}')
        self.assertTrue(result["pre_restore_backup"])
        pre = Path(result["pre_restore_backup"])
        self.assertTrue(pre.is_file())
        with tarfile.open(pre, "r:gz") as tf:
            self.assertIn("users.json", tf.getnames())
        self.assertEqual((self.news / "users" / "alice" / "settings.json").stat().st_mode & 0o777, 0o600)

    def test_restore_accepts_directory_members_and_enforces_limits(self):
        self._seed()
        archive = Path(self.tmp.name) / "dir.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            info = tarfile.TarInfo(name="users/")
            info.type = tarfile.DIRTYPE
            info.mode = 0o700
            tf.addfile(info)
            _tar_file(tf, "users/alice/extra.txt", b"ok")
            _tar_file(tf, "users/alice/extra2.txt", b"ok2")
        result = backup.restore_archive(archive)
        self.assertEqual(result["files"], 2)
        self.assertEqual((self.news / "users" / "alice" / "extra.txt").read_bytes(), b"ok")
        with mock.patch.object(backup, "MAX_ARCHIVE_MEMBERS", 1):
            with self.assertRaisesRegex(ValueError, "too many files"):
                backup.restore_archive(archive)

    def test_restore_skips_server_lock_and_falls_back_inside_data_dir(self):
        self._seed()
        archive = backup.create_archive(Path(self.tmp.name) / "backup.tar.gz")
        (self.news / ".server.lock").write_text("lock", encoding="utf-8")
        real_open = backup.os.open

        def deny_sibling(path, flags, *args, **kwargs):
            if Path(path).parent == self.news.parent:
                raise PermissionError("read-only parent")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(backup.os, "open", side_effect=deny_sibling):
            result = backup.restore_archive(archive)
        self.assertTrue((self.news / ".server.lock").exists())
        self.assertTrue(result["pre_restore_backup"])
        pre = Path(result["pre_restore_backup"])
        self.assertEqual(pre.parent, self.news)
        self.assertTrue(pre.is_file())
        self.assertEqual(pre.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.news / "users.json").read_text("utf-8"), '{"users":{}}')

    def test_restore_rejects_traversal_and_non_file_members_without_touching_target(self):
        self._seed()
        (self.news / "users.json").write_text('{"keep":true}', encoding="utf-8")
        for label, add in (
            ("traversal", lambda tf: _tar_file(tf, "../evil.txt", b"evil")),
            ("absolute", lambda tf: _tar_file(tf, "/evil.txt", b"evil")),
            ("symlink", lambda tf: _tar_symlink(tf, "link", "/etc/passwd")),
        ):
            bad = Path(self.tmp.name) / f"{label}.tar.gz"
            with tarfile.open(bad, "w:gz") as tf:
                add(tf)
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    backup.restore_archive(bad)
                self.assertEqual((self.news / "users.json").read_text("utf-8"), '{"keep":true}')
                self.assertFalse((Path(self.tmp.name) / "evil.txt").exists())

    def test_cli_create_and_restore_with_yes(self):
        self._seed()
        archive = Path(self.tmp.name) / "cli.tar.gz"
        out = io.StringIO()
        old_stdout = sys.stdout
        try:
            sys.stdout = out
            rc = backup.main(["create", str(archive)])
        finally:
            sys.stdout = old_stdout
        self.assertEqual(rc, 0)
        self.assertTrue(archive.is_file())
        target = Path(self.tmp.name) / "restored"
        rc = backup.main(["restore", str(archive), str(target), "--yes"])
        self.assertEqual(rc, 0)
        self.assertTrue((target / "users.json").is_file())


def _tar_file(tf, name, data):
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    tf.addfile(info, io.BytesIO(data))


def _tar_symlink(tf, name, target):
    info = tarfile.TarInfo(name=name)
    info.type = tarfile.SYMTYPE
    info.linkname = target
    tf.addfile(info)


if __name__ == "__main__":
    unittest.main()
