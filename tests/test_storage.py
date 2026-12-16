"""Offline tests for storage.py: file locks, atomic JSON, sidecars, backlog."""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import storage


class _StorageTestCase(unittest.TestCase):
    def setUp(self):
        self._saved_news_dir = config.NEWS_DIR
        self._saved_shared = config.SHARED_TRANSCRIPT_CACHE
        self._saved_stale = config.WORKER_TASK_STALE_SECONDS
        self.tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-storage-test-")
        config.NEWS_DIR = Path(self.tmp.name).resolve()

    def tearDown(self):
        config.NEWS_DIR = self._saved_news_dir
        config.SHARED_TRANSCRIPT_CACHE = self._saved_shared
        config.WORKER_TASK_STALE_SECONDS = self._saved_stale
        self.tmp.cleanup()


class FileLockTests(_StorageTestCase):
    def test_file_lock_excludes_waiters_and_times_out(self):
        lock_path = storage.news_dir() / "exclusive.lock"
        holder = storage.FileLock(lock_path, timeout=1.0, poll=0.01)
        holder.acquire()
        try:
            waiter = storage.FileLock(lock_path, timeout=0.05, poll=0.01)
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                waiter.acquire()
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            holder.release()

        with storage.FileLock(lock_path, timeout=0.2, poll=0.01):
            pass
        # The lock file is intentionally retained for future waiters.
        self.assertTrue(lock_path.is_file())

    def test_locked_json_roundtrip_fallback_and_timeout(self):
        path = storage.news_dir() / "doc.json"
        with storage.locked_json(path, {"value": 0}) as (data, save):
            self.assertEqual(data, {"value": 0})
            data["value"] += 1
            save()
        self.assertEqual(storage.read_json(path), {"value": 1})
        self.assertTrue(path.with_name(path.name + ".lock").is_file())

        # Non-dict documents fall back to a copy of the supplied default.
        storage.atomic_write_json(path, [1, 2, 3])
        with storage.locked_json(path, {"items": []}) as (data, save):
            self.assertEqual(data, {"items": []})
            data["items"].append("x")
            save()
        self.assertEqual(storage.read_json(path), {"items": ["x"]})

        lock_path = path.with_name(path.name + ".lock")
        with storage.FileLock(lock_path, timeout=1.0, poll=0.01):
            with self.assertRaises(TimeoutError):
                with storage.locked_json(path, {}, timeout=0.05):
                    pass


class JsonSafetyTests(_StorageTestCase):
    def test_read_json_quarantines_corrupt_file_and_locked_json_recovers(self):
        path = storage.news_dir() / "users.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not valid json", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            data = storage.read_json(path, {"users": {}})
        self.assertEqual(data, {"users": {}})
        self.assertFalse(path.exists())
        corrupt = list(path.parent.glob("users.json.corrupt-*"))
        self.assertEqual(len(corrupt), 1)
        self.assertEqual(corrupt[0].read_text("utf-8"), "{not valid json")
        self.assertIn("quarantined corrupt JSON", stderr.getvalue())

        with storage.locked_json(path, {"users": {}}) as (doc, save):
            doc["users"]["alice"] = {"role": "admin"}
            save()
        self.assertEqual(storage.read_json(path), {"users": {"alice": {"role": "admin"}}})
        self.assertEqual(len(list(path.parent.glob("users.json.corrupt-*"))), 1)

    def test_critical_json_writes_keep_one_backup(self):
        settings_path = storage.news_dir() / "users" / "alice" / "settings.json"
        storage.atomic_write_json(settings_path, {"version": 1})
        storage.atomic_write_json(settings_path, {"version": 2})
        backup = settings_path.with_name("settings.json.bak")
        self.assertEqual(storage.read_json(backup), {"version": 1})
        self.assertEqual(storage.read_json(settings_path), {"version": 2})
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

        other_path = storage.news_dir() / "scratch.json"
        storage.atomic_write_json(other_path, {"a": 1})
        storage.atomic_write_json(other_path, {"a": 2})
        self.assertFalse(other_path.with_name("scratch.json.bak").exists())


class SidecarTests(_StorageTestCase):
    def test_prune_old_sidecars_removes_locks_orphans_and_prunes_index(self):
        sid = hashlib.sha256(b"old-podcast-episode").hexdigest()
        sidecar = {
            "schema_version": 1,
            "id": sid,
            "abs": {
                "library_item_id": "li_old",
                "episode_id": "ep_old",
            },
            "audio": {
                "relative_path": "Show/old.mp3",
                "size_bytes": 10,
                "mtime": 1.0,
                "sha256": sid,
            },
        }
        storage.write_podcast_sidecar(sid, sidecar)
        sidecar_path = storage.podcast_sidecar_path(sid)
        lock_path = sidecar_path.with_name(sidecar_path.name + ".lock")
        self.assertTrue(sidecar_path.is_file())
        self.assertTrue(lock_path.is_file())

        article_sid = hashlib.sha256(b"old-article").hexdigest()
        storage.write_article_sidecar(article_sid, {"id": article_sid})
        article_path = storage.article_sidecar_path(article_sid)
        article_lock = article_path.with_name(article_path.name + ".lock")

        keep_sid = hashlib.sha256(b"keep-article").hexdigest()
        storage.write_article_sidecar(keep_sid, {"id": keep_sid})
        keep_path = storage.article_sidecar_path(keep_sid)

        orphan_lock = storage.podcast_store_dir() / ("deadbeef" * 8 + ".json.lock")
        orphan_lock.write_text("", encoding="utf-8")

        old = 1_000_000.0
        for p in (
            sidecar_path,
            lock_path,
            article_path,
            article_lock,
            keep_path,
            orphan_lock,
        ):
            os.utime(p, (old, old))

        removed = storage.prune_old_sidecars(retention_days=1, keep_ids={keep_sid})
        self.assertEqual(removed, 2)
        self.assertFalse(sidecar_path.exists())
        self.assertFalse(lock_path.exists())
        self.assertFalse(article_path.exists())
        self.assertFalse(article_lock.exists())
        self.assertFalse(orphan_lock.exists())
        self.assertTrue(keep_path.exists())
        self.assertEqual(storage.read_podcast_index()["entries"], {})
        # Pruning updated the podcast index under its own lock.
        index_lock = storage.podcast_index_path().with_name("index.json.lock")
        self.assertTrue(index_lock.is_file())

    def test_rebuild_podcast_index_skips_missing_audio_sidecars(self):
        sha = hashlib.sha256(b"real-audio").hexdigest()
        real_sid = storage.podcast_sidecar_id(sha)
        real_sidecar = {
            "schema_version": 1,
            "id": real_sid,
            "abs": {"library_item_id": "li1", "episode_id": "ep1"},
            "audio": {
                "relative_path": "Show/ep1.mp3",
                "size_bytes": 5,
                "mtime": 1.0,
                "sha256": sha,
            },
        }
        storage.write_podcast_sidecar(real_sid, real_sidecar)

        missing_sid = "f" * 64
        self.assertNotEqual(missing_sid, real_sid)
        storage.write_sidecar(
            "podcast",
            missing_sid,
            {
                "schema_version": 1,
                "id": missing_sid,
                "status": "missing_audio",
                "abs": {"library_item_id": "li1", "episode_id": "ep1"},
                "audio": {
                    "relative_path": "Show/ep1.mp3",
                    "size_bytes": 5,
                    "mtime": 1.0,
                    "sha256": "",
                },
            },
        )
        storage.podcast_index_path().unlink()
        entries = storage._rebuild_podcast_index()["entries"]
        self.assertEqual(entries["path:Show/ep1.mp3"]["sidecar_id"], real_sid)
        self.assertEqual(entries["episode:li1:ep1"]["sidecar_id"], real_sid)

    def test_prune_old_sidecars_preserves_index_lock_and_skips_bad_ids(self):
        podcast_dir = storage.podcast_store_dir()
        podcast_dir.mkdir(parents=True, exist_ok=True)
        index_path = storage.podcast_index_path()
        index_lock = index_path.with_name(index_path.name + ".lock")
        index_lock.write_text("", encoding="utf-8")

        # With no index.json present the index lock must still be preserved.
        self.assertEqual(storage.prune_old_sidecars(retention_days=1), 0)
        self.assertTrue(index_lock.is_file())

        keep_sha = hashlib.sha256(b"keep-audio").hexdigest()
        keep_sid = storage.podcast_sidecar_id(keep_sha)
        storage.write_podcast_sidecar(
            keep_sid,
            {
                "schema_version": 1,
                "id": keep_sid,
                "abs": {"library_item_id": "li_keep", "episode_id": "ep_keep"},
                "audio": {
                    "relative_path": "Show/keep.mp3",
                    "size_bytes": 5,
                    "mtime": 1.0,
                    "sha256": keep_sha,
                },
            },
        )
        old_sid = hashlib.sha256(b"old-sidecar").hexdigest()
        old_path = storage.podcast_sidecar_path(old_sid)
        storage.write_sidecar("podcast", old_sid, {"id": old_sid})
        old = 1_000_000.0
        os.utime(old_path, (old, old))

        with storage.locked_json(
            index_path, {"schema_version": 1, "entries": {}}
        ) as (data, save):
            entries = data.setdefault("entries", {})
            entries["path:empty"] = {"sidecar_id": ""}
            entries["path:bad-hex"] = {"sidecar_id": "not-a-hex"}
            entries["path:bad-traversal"] = {"sidecar_id": "../evil"}
            entries["path:old"] = {"sidecar_id": old_sid}
            save()

        removed = storage.prune_old_sidecars(
            retention_days=1, keep_ids={keep_sid}
        )
        self.assertEqual(removed, 1)
        self.assertFalse(old_path.exists())
        self.assertTrue(index_lock.is_file())
        entries = storage.read_podcast_index()["entries"]
        self.assertNotIn("path:empty", entries)
        self.assertNotIn("path:bad-hex", entries)
        self.assertNotIn("path:bad-traversal", entries)
        self.assertNotIn("path:old", entries)
        self.assertEqual(
            entries["path:Show/keep.mp3"]["sidecar_id"], keep_sid
        )

    def test_prune_old_sidecars_retention_disabled(self):
        sid = hashlib.sha256(b"whatever").hexdigest()
        storage.write_podcast_sidecar(
            sid, {"id": sid, "audio": {"relative_path": "x.mp3"}}
        )
        self.assertEqual(storage.prune_old_sidecars(retention_days=0), 0)
        self.assertTrue(storage.podcast_sidecar_path(sid).is_file())

    def test_podcast_index_scoping_when_cache_not_shared(self):
        config.SHARED_TRANSCRIPT_CACHE = False
        sha = hashlib.sha256(b"audio").hexdigest()
        ids = {}
        for uid in ("alice", "bob"):
            sid = storage.podcast_sidecar_id(sha, user_id=uid, shared=False)
            ids[uid] = sid
            sidecar = {
                "schema_version": 1,
                "id": sid,
                "abs": {"library_item_id": "li1", "episode_id": "ep1"},
                "audio": {
                    "relative_path": "Show/ep1.mp3",
                    "size_bytes": 5,
                    "mtime": 1.0,
                    "sha256": sha,
                },
            }
            storage.write_podcast_sidecar(sid, sidecar, user_id=uid)
        entries = storage.read_podcast_index()["entries"]
        self.assertIn("user:alice:path:Show/ep1.mp3", entries)
        self.assertIn("user:bob:path:Show/ep1.mp3", entries)
        found_alice = storage.lookup_podcast_index(
            relative_path="Show/ep1.mp3", user_id="alice"
        )
        found_bob = storage.lookup_podcast_index(
            relative_path="Show/ep1.mp3", user_id="bob"
        )
        self.assertEqual((found_alice or {}).get("sidecar_id"), ids["alice"])
        self.assertEqual((found_bob or {}).get("sidecar_id"), ids["bob"])


class BacklogTests(_StorageTestCase):
    def test_skip_task_and_legacy_paywall_reclassification(self):
        tid = storage.enqueue_task({
            "type": "article_extract",
            "payload": {"url": "https://example.com/pw"},
            "max_attempts": 1,
        })
        skipped = storage.skip_task(tid, error="paywalled")
        self.assertEqual((skipped or {}).get("status"), "skipped")
        self.assertIsNone((skipped or {}).get("next_attempt_at"))
        self.assertEqual((storage.get_task(tid) or {}).get("last_error"), "paywalled")
        self.assertEqual(storage.prune_backlog(max_age_hours=0.000001, keep_ids={"nope"}), 1)

        legacy = storage.enqueue_task({
            "type": "article_extract",
            "payload": {"url": "https://example.com/legacy"},
            "max_attempts": 1,
        })
        storage.fail_task(legacy, permanent=True, error="blocked")
        self.assertEqual(storage.reclassify_legacy_skipped_tasks(), 1)
        self.assertEqual((storage.get_task(legacy) or {}).get("status"), "skipped")

    def test_stale_running_task_is_recovered_or_failed(self):
        task_id = storage.enqueue_task(
            {
                "type": "article_extract",
                "payload": {"url": "https://example.com/stale"},
                "max_attempts": 3,
                "next_attempt_at": 1000.0,
            }
        )
        claimed = storage.claim_due_tasks(limit=10, now=1000.0)
        self.assertEqual([t["id"] for t in claimed], [task_id])
        stale_at = 1000.0 + float(config.WORKER_TASK_STALE_SECONDS) + 5.0
        recovered = storage.claim_due_tasks(limit=10, now=stale_at)
        self.assertEqual([t["id"] for t in recovered], [task_id])
        self.assertEqual(recovered[0]["attempts"], 2)
        self.assertEqual((storage.get_task(task_id) or {}).get("status"), "running")

        dead_id = storage.enqueue_task(
            {
                "type": "article_extract",
                "payload": {"url": "https://example.com/dead"},
                "max_attempts": 1,
                "next_attempt_at": 2000.0,
            }
        )
        storage.claim_due_tasks(limit=10, now=2000.0)
        failed_by_recovery = []
        self.assertEqual(
            storage.claim_due_tasks(
                limit=10,
                now=2000.0 + float(config.WORKER_TASK_STALE_SECONDS) + 5.0,
                stale_failed=failed_by_recovery,
            ),
            [],
        )
        self.assertEqual([t["id"] for t in failed_by_recovery], [dead_id])
        dead = storage.get_task(dead_id) or {}
        self.assertEqual(dead.get("status"), "failed")
        self.assertIsNone(dead.get("next_attempt_at"))

    def test_prune_backlog_removes_old_terminal_tasks_and_honours_keep_ids(self):
        old_ts = "2020-01-01T00:00:00Z"
        recent_ts = storage.now_iso()
        base = {
            "type": "article_extract",
            "payload": {"url": "https://example.com/a"},
            "attempts": 1,
            "max_attempts": 3,
            "next_attempt_at": None,
        }
        tasks = [
            dict(base, id="old-done", status="done", updated_at=old_ts),
            dict(base, id="old-failed", status="failed", created_at=old_ts),
            dict(base, id="keep-done", status="done", updated_at=old_ts),
            dict(base, id="old-pending", status="pending", updated_at=old_ts),
            dict(base, id="recent-done", status="done", updated_at=recent_ts),
        ]
        with storage.locked_json(
            storage.backlog_path(), storage._empty_queue()
        ) as (data, save):
            data["tasks"] = tasks
            save()

        removed = storage.prune_backlog(max_age_hours=48.0, keep_ids={"keep-done"})
        self.assertEqual(removed, 2)
        remaining = {task["id"] for task in storage.list_tasks()}
        self.assertEqual(
            remaining, {"keep-done", "old-pending", "recent-done"}
        )
        self.assertEqual(storage.prune_backlog(max_age_hours=0), 0)


if __name__ == "__main__":
    unittest.main()

class PermissionTests(_StorageTestCase):
    def test_data_files_are_private_and_dirs_use_private_mode(self):
        path = storage.news_dir() / "users" / "alice" / "settings.json"
        storage.atomic_write_json(path, {"ok": True})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        storage.atomic_write_json(path, {"ok": False})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)


