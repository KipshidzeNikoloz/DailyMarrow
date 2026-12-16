"""Offline tests for backlog_worker.py."""

import contextlib
import hashlib
import json
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import backlog_worker as bw  # noqa: E402
import config  # noqa: E402
import storage  # noqa: E402


def article_edition(uid, url, sid, status="pending", summary="Feed summary text for the story."):
    return {
        "schema_version": 2,
        "edition_id": "2026-12-14T00:00:00Z",
        "generated_at": "2026-12-14T00:00:00Z",
        "user_id": uid,
        "stats": {
            "articles_total": 1,
            "articles_fulltext_ok": 0,
            "articles_degraded": 0,
            "articles_pending": 1,
            "podcasts_total": 0,
            "podcasts_transcribed": 0,
            "podcasts_pending": 0,
            "feeds_failed": 0,
        },
        "lead_story": {"$ref": "#/sections/0/items/0"},
        "sections": [{
            "id": "world", "title": "World", "kind": "news",
            "items": [{
                "id": "art_" + sid[:12],
                "kind": "article",
                "title": "Story title",
                "source": "Wire",
                "source_feed_url": "https://feed.example/rss",
                "published_at": "2026-12-14T00:00:00Z",
                "canonical_url": storage.canonicalize_url(url),
                "summary": summary,
                "excerpt": summary,
                "read_time_minutes": 1,
                "image_url": "",
                "reader": True,
                "link": url,
                "published": "2026-12-14T00:00:00Z",
                "sidecar": {
                    "type": "article", "id": sid, "status": status,
                    "extractor": "pending", "extracted_at": "", "word_count": 0,
                },
            }],
        }],
        "feed_errors": [],
        "generated": "2026-12-14T00:00:00Z",
        "generated_human": "Monday 14 December 2026, 00:00",
        "masthead_date": "MONDAY, 14 DECEMBER 2026",
        "errors": [],
        "curated": {"title": "Watch & Listen", "items": []},
    }


def podcast_edition(uid, sid, canonical_url="https://abs.example/item/x?episode=y"):
    return {
        "schema_version": 2,
        "edition_id": "2026-12-14T00:00:00Z",
        "generated_at": "2026-12-14T00:00:00Z",
        "user_id": uid,
        "stats": {
            "articles_total": 0,
            "articles_fulltext_ok": 0,
            "articles_degraded": 0,
            "articles_pending": 0,
            "podcasts_total": 1,
            "podcasts_transcribed": 0,
            "podcasts_pending": 1,
            "feeds_failed": 0,
        },
        "lead_story": None,
        "sections": [{
            "id": "podcasts", "title": "Podcasts", "kind": "podcasts",
            "items": [{
                "id": "pod_" + sid[:12],
                "kind": "podcast",
                "title": "Episode title",
                "source": "Show name",
                "published_at": "2026-12-13T21:00:00Z",
                "duration_seconds": 120,
                "read_time_minutes": 2,
                "canonical_url": canonical_url,
                "abs": {"library_id": "lib1", "library_item_id": "li1", "episode_id": "ep1"},
                "summary": "Show notes summary.",
                "takeaways": [],
                "highlights": [],
                "sidecar": {"type": "podcast", "id": sid, "status": "pending"},
            }],
        }],
        "feed_errors": [],
        "generated": "2026-12-14T00:00:00Z",
        "generated_human": "Monday 14 December 2026, 00:00",
        "masthead_date": "MONDAY, 14 DECEMBER 2026",
        "errors": [],
        "curated": {"title": "Watch & Listen", "items": []},
    }


def ok_article_result(url, feed_summary="", extractor="fake"):
    body = "Extracted body sentence. " + ("word " * 140)
    return {
        "schema_version": 1,
        "id": storage.article_sidecar_id(url),
        "canonical_url": storage.canonicalize_url(url),
        "final_url": url,
        "title": "Story title",
        "byline": "Reporter",
        "feed_summary": feed_summary,
        "body_text": body,
        "body_html": "<p>" + body + "</p>",
        "provenance": {
            "status": "ok",
            "extractor": extractor,
            "fallback_chain_tried": ["fake"],
            "http_status": 200,
            "content_type": "text/html",
            "fetched_at": storage.now_iso(),
            "word_count": len(body.split()),
            "char_count": len(body),
            "paywall_detected": False,
            "robots_allowed": True,
            "attempts": 1,
            "next_retry_at": None,
            "last_error": None,
        },
    }


def cached_sidecar_result(url, status="ok", extractor="cached"):
    result = ok_article_result(url, "", extractor=extractor)
    result["provenance"].update({
        "status": status,
        "paywall_detected": status == "paywalled",
        "robots_allowed": status != "blocked",
    })
    return result


class WorkerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_news_dir = config.NEWS_DIR
        config.NEWS_DIR = Path(self.tmp.name).resolve()

    def tearDown(self):
        config.NEWS_DIR = self.old_news_dir
        self.tmp.cleanup()

    def config_patch(self, **kwargs):
        defaults = {
            "WORKER_EXTRACT_CONCURRENCY": 2,
            "WORKER_ASR_CONCURRENCY": 1,
            "WORKER_POLL_SECONDS": 0.02,
            "ASR_MODEL": "",
        }
        defaults.update(kwargs)
        stack = contextlib.ExitStack()
        for name, value in defaults.items():
            stack.enter_context(mock.patch.object(config, name, value))
        return stack

    def fake_module(self, name, **attrs):
        return mock.patch.dict(sys.modules, {name: types.SimpleNamespace(**attrs)})

    def enqueue_article(self, url, uid, sid=None, feed_summary="Feed summary text"):
        sid = sid or storage.article_sidecar_id(url)
        return storage.enqueue_task({
            "type": "article_extract",
            "payload": {
                "url": url,
                "sidecar_id": sid,
                "title": "Story title",
                "feed_summary": feed_summary,
                "user_ids": [uid],
            },
            "user_ids": [uid],
            "max_attempts": 3,
        })

    def enqueue_podcast(self, sid, uid, audio_path, **extra):
        payload = {
            "sidecar_id": sid,
            "audio_path": str(audio_path),
            "title": "Episode title",
            "show_title": "Show name",
            "duration_seconds": 120,
            "canonical_url": "https://abs.example/item/x?episode=y",
            "abs": {"library_id": "lib1", "library_item_id": "li1", "episode_id": "ep1"},
            "user_ids": [uid],
        }
        payload.update(extra)
        return storage.enqueue_task({
            "type": "podcast_transcribe",
            "payload": payload,
            "user_ids": [uid],
            "max_attempts": 3,
        })


class ArticleWorkerTest(WorkerCase):
    def test_article_success_writes_sidecar_and_patches_all_referencing_users(self):
        url = "https://news.example/story"
        sid = storage.article_sidecar_id(url)
        storage.save_user_edition("alice", article_edition("alice", url, sid))
        storage.save_user_edition("bob", article_edition("bob", url, sid))
        other_url = "https://news.example/other"
        other_sid = storage.article_sidecar_id(other_url)
        storage.save_user_edition("carol", article_edition("carol", other_url, other_sid))
        task_id = self.enqueue_article(url, "alice", sid)
        calls = []

        def extract(url_arg, feed_summary=""):
            calls.append((url_arg, feed_summary))
            return ok_article_result(url_arg, feed_summary, extractor="test-extractor")

        with self.config_patch(), mock.patch.object(bw.extractor, "extract_article", side_effect=extract):
            summary = bw.run_once()

        self.assertEqual(summary["completed"], 1)
        self.assertEqual(calls, [(url, "Feed summary text")])
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["attempts"], 1)

        sidecar = storage.read_article_sidecar(sid) or {}
        self.assertEqual(sidecar["provenance"]["status"], "ok")
        self.assertEqual(sidecar["feed_summary"], "Feed summary text")
        self.assertEqual(sidecar["id"], sid)

        for uid in ("alice", "bob"):
            edition = storage.load_user_edition(uid) or {}
            item = edition["sections"][0]["items"][0]
            self.assertEqual(item["sidecar"]["status"], "ok")
            self.assertEqual(item["sidecar"]["extractor"], "test-extractor")
            self.assertTrue(item["excerpt"].startswith("Extracted body sentence."))
            self.assertGreaterEqual(item["read_time_minutes"], 1)
            self.assertEqual(edition["stats"]["articles_fulltext_ok"], 1)
            self.assertEqual(edition["stats"]["articles_pending"], 0)
            # file on disk is valid atomic JSON
            raw = storage.user_edition_path(uid).read_text("utf-8")
            self.assertIsInstance(json.loads(raw), dict)

        carol = storage.load_user_edition("carol") or {}
        self.assertEqual(carol["sections"][0]["items"][0]["sidecar"]["status"], "pending")

    def test_permanent_paywalled_and_blocked_mark_failed(self):
        with self.config_patch():
            for idx, status in enumerate(("paywalled", "blocked")):
                uid = f"user_{status}"
                url = f"https://news.example/{status}/{idx}"
                sid = storage.article_sidecar_id(url)
                storage.save_user_edition(uid, article_edition(uid, url, sid))
                storage.save_user_settings(uid, {
                    "hide_unreadable_articles": False,
                    "require_full_text": False,
                })
                task_id = self.enqueue_article(url, uid, sid, feed_summary=f"summary {status}")

                def extract(url_arg, feed_summary="", _status=status):
                    result = ok_article_result(url_arg, feed_summary)
                    result["body_text"] = ""
                    result["body_html"] = ""
                    result["provenance"].update({
                        "status": _status,
                        "word_count": 3,
                        "char_count": 0,
                        "paywall_detected": _status == "paywalled",
                        "robots_allowed": _status != "blocked",
                    })
                    return result

                with mock.patch.object(bw.extractor, "extract_article", side_effect=extract):
                    summary = bw.run_once()
                self.assertEqual(summary["skipped"], 1)
                self.assertEqual(summary["permanent_failed"], 0)
                self.assertEqual(summary["completed"], 0)
                task = storage.get_task(task_id) or {}
                self.assertEqual(task["status"], "skipped")
                self.assertIsNone(task["next_attempt_at"])
                self.assertEqual(task["last_error"], status)
                sidecar = storage.read_article_sidecar(sid) or {}
                self.assertEqual(sidecar["provenance"]["status"], status)
                edition = storage.load_user_edition(uid) or {}
                item = edition["sections"][0]["items"][0]
                self.assertEqual(item["sidecar"]["status"], status)
                self.assertEqual(item["excerpt"], "Feed summary text for the story.")
                self.assertEqual(edition["stats"]["articles_degraded"], 1)
                self.assertEqual(edition["stats"]["articles_pending"], 0)

    def test_transient_error_backoff_and_successful_retry(self):
        url = "https://news.example/retry"
        sid = storage.article_sidecar_id(url)
        storage.save_user_edition("drew", article_edition("drew", url, sid))
        task_id = self.enqueue_article(url, "drew", sid)

        def failing_extract(url_arg, feed_summary=""):
            raise TimeoutError("timed out")

        start = time.time()
        with self.config_patch(), mock.patch.object(bw.extractor, "extract_article", side_effect=failing_extract):
            summary = bw.run_once(now=start)
        self.assertEqual(summary["retried"], 1)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "pending")
        self.assertEqual(task["attempts"], 1)
        self.assertIn("timed out", task["last_error"])
        self.assertGreater(task["next_attempt_at"], start + 100)

        # Not due yet: no claim, no extra attempt.
        with self.config_patch(), mock.patch.object(bw.extractor, "extract_article", side_effect=failing_extract):
            summary2 = bw.run_once(now=start + 10)
        self.assertEqual(summary2["claimed"], 0)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["attempts"], 1)
        pending_sidecar = storage.read_article_sidecar(sid) or {}
        self.assertEqual(pending_sidecar["provenance"]["status"], "pending")

        # Once due, a successful retry completes and patches the edition.
        def good_extract(url_arg, feed_summary=""):
            return ok_article_result(url_arg, feed_summary)

        with self.config_patch(), mock.patch.object(bw.extractor, "extract_article", side_effect=good_extract):
            summary3 = bw.run_once(now=task["next_attempt_at"] + 1)
        self.assertEqual(summary3["completed"], 1)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["attempts"], 2)
        edition = storage.load_user_edition("drew") or {}
        self.assertEqual(edition["sections"][0]["items"][0]["sidecar"]["status"], "ok")
        self.assertEqual(edition["stats"]["articles_fulltext_ok"], 1)

    def test_max_attempts_ends_transient_retries(self):
        url = "https://news.example/max"
        sid = storage.article_sidecar_id(url)
        storage.save_user_edition("eve", article_edition("eve", url, sid))
        task_id = storage.enqueue_task({
            "type": "article_extract",
            "payload": {"url": url, "sidecar_id": sid, "title": "T", "feed_summary": "S", "user_ids": ["eve"]},
            "user_ids": ["eve"],
            "max_attempts": 2,
        })

        def failing_extract(url_arg, feed_summary=""):
            raise RuntimeError("network down")

        now = time.time()
        with self.config_patch(), mock.patch.object(bw.extractor, "extract_article", side_effect=failing_extract):
            bw.run_once(now=now)
            task = storage.get_task(task_id) or {}
            self.assertEqual(task["status"], "pending")
            self.assertEqual(task["attempts"], 1)
            nxt = float(task["next_attempt_at"])
            summary = bw.run_once(now=nxt + 1)
        self.assertEqual(summary["permanent_failed"], 0)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["attempts"], 2)
        # No due tasks remain; another pass does nothing.
        with self.config_patch(), mock.patch.object(bw.extractor, "extract_article", side_effect=failing_extract):
            idle = bw.run_once(now=nxt + 1000)
        self.assertEqual(idle["claimed"], 0)

    def test_stale_running_tasks_patch_editions_on_recovery(self):
        url = "https://news.example/stale-article"
        sid = storage.article_sidecar_id(url)
        storage.save_user_edition("staleart", article_edition("staleart", url, sid))
        article_task = storage.enqueue_task({
            "type": "article_extract",
            "payload": {
                "url": url,
                "sidecar_id": sid,
                "title": "Story title",
                "user_ids": ["staleart"],
            },
            "user_ids": ["staleart"],
            "max_attempts": 1,
            "next_attempt_at": 1000.0,
        })
        psid = hashlib.sha256(b"stale-podcast").hexdigest()
        storage.save_user_edition("stalepod", podcast_edition("stalepod", psid))
        podcast_task = storage.enqueue_task({
            "type": "podcast_transcribe",
            "payload": {
                "sidecar_id": psid,
                "title": "Episode title",
                "show_title": "Show name",
                "canonical_url": "https://abs.example/item/x?episode=y",
                "user_ids": ["stalepod"],
            },
            "user_ids": ["stalepod"],
            "max_attempts": 1,
            "next_attempt_at": 1000.0,
        })
        claimed = storage.claim_due_tasks(limit=None, now=1000.0)
        self.assertEqual({t["id"] for t in claimed}, {article_task, podcast_task})
        stale_at = 1000.0 + float(config.WORKER_TASK_STALE_SECONDS) + 5.0
        with self.config_patch():
            summary = bw.run_once(now=stale_at)
        self.assertEqual(summary["claimed"], 0)
        self.assertEqual((storage.get_task(article_task) or {}).get("status"), "failed")
        self.assertEqual((storage.get_task(podcast_task) or {}).get("status"), "failed")
        art_card = storage.load_user_edition("staleart")["sections"][0]["items"][0]
        self.assertEqual(art_card["sidecar"]["status"], "error")
        pod_card = storage.load_user_edition("stalepod")["sections"][0]["items"][0]
        self.assertEqual(pod_card["sidecar"]["status"], "failed")

    def test_missing_extractor_module_degrades_gracefully(self):
        url = "https://news.example/no-module"
        sid = storage.article_sidecar_id(url)
        storage.save_user_edition("fay", article_edition("fay", url, sid))
        task_id = self.enqueue_article(url, "fay", sid)
        with self.config_patch(), mock.patch.object(bw, "extractor", None):
            summary = bw.run_once(now=time.time())
        self.assertEqual(summary["retried"], 1)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "pending")
        self.assertIn("extractor unavailable", task["last_error"])

    def test_respects_extract_concurrency_cap(self):
        lock = threading.Lock()
        state = {"active": 0, "max": 0}

        def slow_extract(url_arg, feed_summary=""):
            with lock:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            time.sleep(0.05)
            with lock:
                state["active"] -= 1
            return ok_article_result(url_arg, feed_summary)

        for idx in range(3):
            uid = f"u{idx}"
            url = f"https://news.example/concurrency/{idx}"
            sid = storage.article_sidecar_id(url)
            storage.save_user_edition(uid, article_edition(uid, url, sid))
            self.enqueue_article(url, uid, sid)
        with self.config_patch(WORKER_EXTRACT_CONCURRENCY=1), \
                mock.patch.object(bw.extractor, "extract_article", side_effect=slow_extract):
            summary = bw.run_once(now=time.time())
        self.assertEqual(summary["completed"], 3)
        self.assertEqual(state["max"], 1)


class LateEvictionTest(WorkerCase):
    def _reserve_item(self, url, title="Reserve story"):
        sid = storage.article_sidecar_id(url)
        return {
            "id": "art_" + sid[:12],
            "kind": "article",
            "title": title,
            "source": "Wire",
            "source_feed_url": "https://feed.example/rss",
            "published_at": "2026-12-14T00:00:00Z",
            "canonical_url": storage.canonicalize_url(url),
            "summary": "Reserve summary text for replacement.",
            "excerpt": "Reserve summary text for replacement.",
            "read_time_minutes": 1,
            "image_url": "",
            "reader": True,
            "author": "",
            "ts": 0,
        }

    def _paywalled_result(self, url, feed_summary=""):
        result = ok_article_result(url, feed_summary)
        result["body_text"] = ""
        result["body_html"] = ""
        result["provenance"].update({
            "status": "paywalled",
            "word_count": 3,
            "char_count": 0,
            "paywall_detected": True,
        })
        return result

    def test_late_paywalled_item_evicted_and_reserve_promoted_with_lead_update(self):
        uid = "latebackfill"
        url = "https://news.example/late-paywall"
        sid = storage.article_sidecar_id(url)
        reserve_url = "https://news.example/reserve-next"
        reserve_sid = storage.article_sidecar_id(reserve_url)
        edition = article_edition(uid, url, sid)
        edition["lead_story"] = {"$ref": "#/sections/9/items/9"}
        storage.save_user_edition(uid, edition)
        storage.save_user_reserve(uid, {"world": [self._reserve_item(reserve_url)]})
        task_id = self.enqueue_article(url, uid, sid)

        with self.config_patch(), mock.patch.object(
            bw.extractor, "extract_article", side_effect=self._paywalled_result
        ):
            summary = bw.run_once()

        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["permanent_failed"], 0)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "skipped")
        self.assertEqual(task["last_error"], "paywalled")
        updated = storage.load_user_edition(uid) or {}
        self.assertEqual(len(updated["sections"]), 1)
        items = updated["sections"][0]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(
            items[0]["canonical_url"], storage.canonicalize_url(reserve_url)
        )
        self.assertEqual(items[0]["sidecar"]["id"], reserve_sid)
        self.assertEqual(items[0]["sidecar"]["status"], "pending")
        self.assertEqual(updated["lead_story"], {"$ref": "#/sections/0/items/0"})
        self.assertEqual(updated["stats"]["articles_total"], 1)
        self.assertEqual(updated["stats"]["articles_pending"], 1)
        self.assertEqual(updated["stats"]["articles_filtered"], 1)
        reserve = storage.load_user_reserve(uid)
        self.assertEqual(reserve.get("world"), [])
        tasks = storage.list_tasks("pending")
        replacement_tasks = [
            t for t in tasks
            if (t.get("payload") or {}).get("url") == reserve_url
        ]
        self.assertEqual(len(replacement_tasks), 1)
        self.assertEqual(
            replacement_tasks[0]["payload"]["sidecar_id"], reserve_sid
        )

    def test_cached_reserve_skips_excluded_and_attaches_cached_ok(self):
        uid = "cachedreserve"
        url = "https://news.example/late-paywall-2"
        sid = storage.article_sidecar_id(url)
        storage.save_user_edition(uid, article_edition(uid, url, sid))
        skipped_url = "https://news.example/reserve-skip-paywall"
        cached_ok_url = "https://news.example/reserve-cached-ok"
        untouched_url = "https://news.example/reserve-untouched"
        storage.write_article_sidecar(
            storage.article_sidecar_id(skipped_url),
            cached_sidecar_result(skipped_url, status="paywalled"),
        )
        storage.write_article_sidecar(
            storage.article_sidecar_id(cached_ok_url),
            cached_sidecar_result(cached_ok_url, status="ok", extractor="cached-ok"),
        )
        storage.save_user_reserve(uid, {
            "world": [
                self._reserve_item(skipped_url, "Skipped reserve"),
                self._reserve_item(cached_ok_url, "Cached reserve"),
                self._reserve_item(untouched_url, "Untouched reserve"),
            ]
        })
        self.enqueue_article(url, uid, sid)
        with self.config_patch(), mock.patch.object(
            bw.extractor, "extract_article", side_effect=self._paywalled_result
        ):
            bw.run_once()

        updated = storage.load_user_edition(uid) or {}
        items = updated["sections"][0]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(
            items[0]["canonical_url"], storage.canonicalize_url(cached_ok_url)
        )
        self.assertEqual(items[0]["sidecar"]["status"], "ok")
        self.assertEqual(items[0]["sidecar"]["extractor"], "cached-ok")
        reserve = storage.load_user_reserve(uid)
        self.assertEqual(
            [it["canonical_url"] for it in reserve.get("world", [])],
            [storage.canonicalize_url(untouched_url)],
        )
        tasks = storage.list_tasks("pending")
        queued_urls = {(t.get("payload") or {}).get("url") for t in tasks}
        self.assertNotIn(cached_ok_url, queued_urls)
        self.assertNotIn(untouched_url, queued_urls)

    def test_empty_section_removed_and_lead_story_recomputed(self):
        uid = "emptysec"
        url = "https://news.example/empty-paywall"
        sid = storage.article_sidecar_id(url)
        edition = article_edition(uid, url, sid)
        edition["lead_story"] = {"$ref": "#/sections/7/items/7"}
        other_url = "https://news.example/tech-still-here"
        other_sid = storage.article_sidecar_id(other_url)
        edition["sections"].append({
            "id": "tech",
            "title": "Tech",
            "kind": "news",
            "items": [{
                "id": "art_" + other_sid[:12],
                "kind": "article",
                "title": "Tech story",
                "source": "Wire",
                "source_feed_url": "https://feed.example/rss",
                "published_at": "2026-12-14T00:00:00Z",
                "canonical_url": storage.canonicalize_url(other_url),
                "summary": "Tech summary.",
                "excerpt": "Tech summary.",
                "read_time_minutes": 1,
                "image_url": "",
                "reader": True,
                "author": "",
                "ts": 0,
                "sidecar": {
                    "type": "article", "id": other_sid, "status": "ok",
                    "extractor": "cached", "extracted_at": "", "word_count": 130,
                },
            }],
        })
        storage.save_user_edition(uid, edition)
        self.enqueue_article(url, uid, sid)
        with self.config_patch(), mock.patch.object(
            bw.extractor, "extract_article", side_effect=self._paywalled_result
        ):
            bw.run_once()

        updated = storage.load_user_edition(uid) or {}
        self.assertEqual([s["id"] for s in updated["sections"]], ["tech"])
        self.assertEqual(updated["lead_story"], {"$ref": "#/sections/0/items/0"})
        self.assertEqual(updated["stats"]["articles_total"], 1)
        self.assertEqual(updated["stats"]["articles_fulltext_ok"], 1)
        self.assertEqual(updated["stats"]["articles_filtered"], 1)

    def test_reader_false_items_are_never_evicted(self):
        uid = "readerexempt"
        url = "https://www.youtube.com/watch?v=late-exempt"
        sid = storage.article_sidecar_id(url)
        edition = article_edition(uid, url, sid)
        edition["sections"][0]["items"][0]["reader"] = False
        curated_url = "https://www.youtube.com/watch?v=late-curated"
        curated_sid = storage.article_sidecar_id(curated_url)
        edition["curated"] = {
            "title": "Watch & Listen",
            "items": [{
                "id": "art_" + curated_sid[:12],
                "kind": "article",
                "title": "Curated video",
                "source": "Wire",
                "canonical_url": storage.canonicalize_url(curated_url),
                "summary": "Curated summary.",
                "excerpt": "Curated summary.",
                "read_time_minutes": 1,
                "reader": False,
                "sidecar": {
                    "type": "article", "id": curated_sid, "status": "pending",
                    "extractor": "pending", "extracted_at": "", "word_count": 0,
                },
            }],
        }
        storage.save_user_edition(uid, edition)
        self.enqueue_article(url, uid, sid)
        self.enqueue_article(curated_url, uid, curated_sid)

        def blocked_extract(url_arg, feed_summary=""):
            result = ok_article_result(url_arg, feed_summary)
            result["provenance"].update({
                "status": "blocked",
                "robots_allowed": False,
            })
            return result

        with self.config_patch(WORKER_EXTRACT_CONCURRENCY=1), mock.patch.object(
            bw.extractor, "extract_article", side_effect=blocked_extract
        ):
            bw.run_once()

        updated = storage.load_user_edition(uid) or {}
        self.assertEqual(len(updated["sections"]), 1)
        self.assertEqual(len(updated["sections"][0]["items"]), 1)
        self.assertEqual(
            updated["sections"][0]["items"][0]["canonical_url"],
            storage.canonicalize_url(url),
        )
        self.assertIs(updated["sections"][0]["items"][0]["reader"], False)
        self.assertEqual(
            updated["sections"][0]["items"][0]["sidecar"]["status"], "blocked"
        )
        curated_items = updated["curated"]["items"]
        self.assertEqual(len(curated_items), 1)
        self.assertIs(curated_items[0]["reader"], False)
        self.assertEqual(curated_items[0]["sidecar"]["status"], "blocked")

    def test_require_full_text_false_keeps_degraded_item(self):
        uid = "keepdegraded"
        url = "https://news.example/keep-degraded"
        sid = storage.article_sidecar_id(url)
        storage.save_user_edition(uid, article_edition(uid, url, sid))
        storage.save_user_settings(uid, {
            "require_full_text": False,
            "hide_unreadable_articles": True,
        })
        self.enqueue_article(url, uid, sid)

        def degraded_extract(url_arg, feed_summary=""):
            result = ok_article_result(url_arg, feed_summary)
            result["provenance"].update({"status": "degraded", "word_count": 20})
            return result

        with self.config_patch(), mock.patch.object(
            bw.extractor, "extract_article", side_effect=degraded_extract
        ):
            bw.run_once()

        updated = storage.load_user_edition(uid) or {}
        items = updated["sections"][0]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["sidecar"]["status"], "degraded")
        self.assertEqual(updated["stats"]["articles_degraded"], 1)
        self.assertEqual(updated["stats"]["articles_filtered"], 0)


class PodcastWorkerTest(WorkerCase):
    def setUp(self):
        super().setUp()
        self.audio_dir = Path(self.tmp.name) / "audio"
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self.audio_file = self.audio_dir / "episode.mp3"
        self.audio_file.write_bytes(b"fake mp3 bytes")

    def test_podcast_success_writes_sidecar_and_patches_edition(self):
        sid = hashlib.sha256(b"episode-key").hexdigest()
        storage.save_user_edition("poduser", podcast_edition("poduser", sid))
        task_id = self.enqueue_podcast(sid, "poduser", self.audio_file)
        recorded = {}

        def transcribe(path, duration_seconds=None):
            recorded["audio"] = (path, duration_seconds)
            return {
                "status": "ok",
                "model": "whisper-test",
                "language": "en",
                "full_text": "Hello world. This is a test.",
                "segments": [
                    {"id": 0, "start": 0.0, "end": 5.0, "text": "Hello world."},
                    {"id": 1, "start": 5.0, "end": 12.0, "text": "This is a test."},
                ],
                "timestamps_estimated": False,
                "attempts": 1,
                "last_error": None,
            }

        def summarize(segments, meta):
            recorded["segments"] = segments
            recorded["meta"] = meta
            return {
                "status": "ok",
                "model": "llm-test",
                "generated_at": "2026-12-14T05:42:35Z",
                "executive_summary": "Digest summary of the episode.",
                "takeaways": ["Take one"],
                "highlights": [{
                    "start_sec": 0.0, "end_sec": 5.0, "title": "Intro",
                    "summary": "Greeting", "quote": "Hello world.",
                }],
            }

        with self.config_patch(), mock.patch.object(
            bw.podcast_ingest.asr_client, "transcribe_audio", side_effect=transcribe
        ), mock.patch.object(
            bw.podcast_ingest.asr_client, "summarize_transcript", side_effect=summarize
        ):
            summary = bw.run_once(now=time.time())

        self.assertEqual(summary["completed"], 1)
        self.assertEqual(recorded["audio"], (str(self.audio_file), 120))
        self.assertEqual(len(recorded["segments"]), 2)
        self.assertEqual(recorded["meta"]["duration_seconds"], 120)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "done")

        sidecar = storage.read_podcast_sidecar(sid) or {}
        self.assertEqual(sidecar["transcription"]["status"], "ok")
        self.assertEqual(sidecar["transcription"]["model"], "whisper-test")
        self.assertEqual(sidecar["transcription"]["full_text"], "Hello world. This is a test.")
        self.assertEqual(len(sidecar["transcription"]["segments"]), 2)
        self.assertEqual(sidecar["digest"]["status"], "ok")
        self.assertEqual(sidecar["digest"]["executive_summary"], "Digest summary of the episode.")
        self.assertEqual(sidecar["digest"]["takeaways"], ["Take one"])
        self.assertEqual(sidecar["audio"]["size_bytes"], len(b"fake mp3 bytes"))
        self.assertEqual(sidecar["abs"]["episode_id"], "ep1")

        edition = storage.load_user_edition("poduser") or {}
        card = edition["sections"][0]["items"][0]
        self.assertEqual(card["summary"], "Digest summary of the episode.")
        self.assertEqual(card["takeaways"], ["Take one"])
        self.assertEqual(card["highlights"][0]["title"], "Intro")
        self.assertEqual(card["sidecar"]["status"], "ok")
        self.assertEqual(card["sidecar"]["summary_status"], "ok")
        self.assertEqual(card["sidecar"]["asr_model"], "whisper-test")
        self.assertEqual(card["sidecar"]["segment_count"], 2)
        self.assertEqual(edition["stats"]["podcasts_total"], 1)
        self.assertEqual(edition["stats"]["podcasts_transcribed"], 1)
        self.assertEqual(edition["stats"]["podcasts_pending"], 0)

    def test_podcast_missing_file_marks_permanent(self):
        sid = hashlib.sha256(b"missing-episode").hexdigest()
        storage.save_user_edition("missing", podcast_edition("missing", sid))
        task_id = self.enqueue_podcast(sid, "missing", self.audio_dir / "nope.mp3")
        with self.config_patch(), mock.patch.object(
            bw.podcast_ingest.asr_client, "transcribe_audio",
            side_effect=AssertionError("should not transcribe"),
        ):
            summary = bw.run_once(now=time.time())
        self.assertEqual(summary["permanent_failed"], 1)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["last_error"], "missing_file")
        edition = storage.load_user_edition("missing") or {}
        card = edition["sections"][0]["items"][0]
        self.assertEqual(card["sidecar"]["status"], "missing_audio")
        self.assertEqual(edition["stats"]["podcasts_pending"], 0)

    def test_podcast_transient_asr_error_retries(self):
        sid = hashlib.sha256(b"transient-episode").hexdigest()
        storage.save_user_edition("retry", podcast_edition("retry", sid))
        task_id = self.enqueue_podcast(sid, "retry", self.audio_file)

        def transcribe(path, duration_seconds=None):
            return {"status": "error", "last_error": "ASR server down"}

        with self.config_patch(), mock.patch.object(
            bw.podcast_ingest.asr_client, "transcribe_audio", side_effect=transcribe
        ), mock.patch.object(
            bw.podcast_ingest.asr_client, "summarize_transcript", return_value={}
        ):
            summary = bw.run_once(now=time.time())
        self.assertEqual(summary["retried"], 1)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "pending")
        self.assertEqual(task["attempts"], 1)
        self.assertIn("ASR server down", task["last_error"])
        self.assertGreater(float(task["next_attempt_at"]), time.time() - 5)
        edition = storage.load_user_edition("retry") or {}
        self.assertEqual(edition["sections"][0]["items"][0]["sidecar"]["status"], "pending")
        self.assertIn("ASR server down", edition["sections"][0]["items"][0]["sidecar"]["last_error"])

    def test_podcast_too_large_is_permanent_and_summary_exception_falls_back(self):
        sid = hashlib.sha256(b"too-large").hexdigest()
        storage.save_user_edition("big", podcast_edition("big", sid))
        task_id = self.enqueue_podcast(sid, "big", self.audio_file)
        with self.config_patch(), mock.patch.object(
            bw.podcast_ingest.asr_client, "transcribe_audio",
            return_value={"status": "too_large", "last_error": "too big"},
        ), mock.patch.object(
            bw.podcast_ingest.asr_client, "summarize_transcript", return_value={}
        ):
            summary = bw.run_once(now=time.time())
        self.assertEqual(summary["permanent_failed"], 1)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["last_error"], "too_large")
        edition = storage.load_user_edition("big") or {}
        self.assertEqual(edition["sections"][0]["items"][0]["sidecar"]["status"], "too_large")

        sid2 = hashlib.sha256(b"degraded-summary").hexdigest()
        storage.save_user_edition("degraded", podcast_edition("degraded", sid2))
        self.enqueue_podcast(sid2, "degraded", self.audio_file)

        def transcribe_ok(path, duration_seconds=None):
            return {
                "status": "ok", "model": "asr", "full_text": "Some transcript text here.",
                "segments": [
                    {"id": 0, "start": 0.0, "end": 3.0, "text": "Some transcript text here."},
                ],
            }

        def summarize_boom(segments, meta):
            raise RuntimeError("LLM down")

        with self.config_patch(), mock.patch.object(
            bw.podcast_ingest.asr_client, "transcribe_audio", side_effect=transcribe_ok
        ), mock.patch.object(
            bw.podcast_ingest.asr_client, "summarize_transcript", side_effect=summarize_boom
        ):
            summary2 = bw.run_once(now=time.time())
        self.assertEqual(summary2["completed"], 1)
        edition2 = storage.load_user_edition("degraded") or {}
        card = edition2["sections"][0]["items"][0]
        self.assertEqual(card["sidecar"]["status"], "ok")
        self.assertEqual(card["sidecar"]["summary_status"], "degraded")
        self.assertTrue(card["summary"])
        sidecar2 = storage.read_podcast_sidecar(sid2) or {}
        self.assertEqual(sidecar2["digest"]["status"], "degraded")

    def test_permanent_failure_marks_edition_failed_unless_missing_or_too_large(self):
        sid = hashlib.sha256(b"always-errors").hexdigest()
        storage.save_user_edition("failmark", podcast_edition("failmark", sid))
        task_id = storage.enqueue_task({
            "type": "podcast_transcribe",
            "payload": {
                "sidecar_id": sid,
                "audio_path": str(self.audio_file),
                "title": "Episode title",
                "show_title": "Show name",
                "duration_seconds": 120,
                "canonical_url": "https://abs.example/item/x?episode=y",
                "abs": {"library_id": "lib1", "library_item_id": "li1", "episode_id": "ep1"},
                "user_ids": ["failmark"],
            },
            "user_ids": ["failmark"],
            "max_attempts": 1,
        })
        with self.config_patch(), mock.patch.object(
            bw.podcast_ingest.asr_client, "transcribe_audio",
            return_value={"status": "error", "last_error": "backend down"},
        ), mock.patch.object(
            bw.podcast_ingest.asr_client, "summarize_transcript", return_value={}
        ):
            summary = bw.run_once(now=time.time())
        self.assertEqual(summary["retried"], 1)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "failed")
        edition = storage.load_user_edition("failmark") or {}
        card = edition["sections"][0]["items"][0]
        self.assertEqual(card["sidecar"]["status"], "failed")
        self.assertEqual(edition["stats"]["podcasts_pending"], 0)

    def test_http_fallback_downloads_transcribes_and_unlinks_temp(self):
        uid = "httpfallback"
        sid = hashlib.sha256(b"http-placeholder").hexdigest()
        edition = podcast_edition(uid, sid)
        edition["sections"][0]["items"][0]["sidecar"]["status"] = "pending"
        storage.save_user_edition(uid, edition)
        task_id = storage.enqueue_task({
            "type": "podcast_transcribe",
            "payload": {
                "sidecar_id": sid,
                "user_id": uid,
                "user_ids": [uid],
                "audio_path": "",
                "abs_url": "http://abs.local",
                "library_item_id": "li1",
                "episode_id": "ep1",
                "audio_ino": "ino-worker-1",
                "remote_path": "/podcasts/Show/ep1.mp3",
                "relative_path": "Show/ep1.mp3",
                "canonical_url": "https://abs.example/item/x?episode=y",
                "title": "Episode title",
                "show_title": "Show name",
                "duration_seconds": 120,
                "audio_size_reported": 4242,
                "audio_mtime_reported": 1700000999,
                "abs": {"library_id": "lib1", "library_item_id": "li1", "episode_id": "ep1"},
            },
            "user_ids": [uid],
            "max_attempts": 3,
        })
        recorded = {}

        def fake_download(abs_url, token, library_item_id, audio_ino, dest):
            recorded["args"] = (abs_url, token, library_item_id, audio_ino, str(dest))
            Path(dest).write_bytes(b"worker-http-audio")
            return {"status": 200}

        def transcribe(path, duration_seconds=None):
            recorded["audio"] = str(path)
            return {
                "status": "ok",
                "model": "asr-http",
                "language": "en",
                "full_text": "Hello from HTTP fallback.",
                "segments": [
                    {"id": 0, "start": 0.0, "end": 4.0, "text": "Hello from HTTP fallback."},
                ],
                "timestamps_estimated": False,
                "attempts": 1,
                "last_error": None,
            }

        def summarize(segments, meta):
            return {
                "status": "ok",
                "model": "llm-http",
                "generated_at": "2026-12-14T05:42:35Z",
                "executive_summary": "Digest from HTTP audio.",
                "takeaways": ["One"],
                "highlights": [],
            }

        with self.config_patch(ABS_AUDIO_HTTP_FALLBACK=True), mock.patch.object(
            bw.auth, "resolve_user_abs_token", return_value="runtime-token"
        ) as resolve_mock, mock.patch.object(
            bw.podcast_ingest, "_download_abs_audio", side_effect=fake_download
        ), mock.patch.object(
            bw.podcast_ingest.asr_client, "transcribe_audio", side_effect=transcribe
        ), mock.patch.object(
            bw.podcast_ingest.asr_client, "summarize_transcript", side_effect=summarize
        ):
            summary = bw.run_once(now=time.time())
        self.assertEqual(summary["completed"], 1)
        resolve_mock.assert_called_once_with(uid)
        self.assertEqual(recorded["args"][1], "runtime-token")
        self.assertEqual(recorded["args"][3], "ino-worker-1")
        self.assertFalse(Path(recorded["audio"]).exists())
        self.assertFalse(Path(recorded["args"][4]).exists())
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "done")
        content_sha = hashlib.sha256(b"worker-http-audio").hexdigest()
        content_sid = storage.podcast_sidecar_id(content_sha, user_id=uid)
        sidecar = storage.read_podcast_sidecar(content_sid) or {}
        self.assertEqual(sidecar["transcription"]["status"], "ok")
        self.assertEqual(sidecar["audio"]["size_bytes"], 4242)
        self.assertEqual(sidecar["audio"]["mtime"], 1700000999)
        self.assertEqual(sidecar["audio"]["ino"], "ino-worker-1")
        updated = storage.load_user_edition(uid) or {}
        card = updated["sections"][0]["items"][0]
        self.assertEqual(card["sidecar"]["status"], "ok")
        self.assertEqual(card["summary"], "Digest from HTTP audio.")

    def test_missing_asr_module_retries_without_crashing(self):
        sid = hashlib.sha256(b"no-asr").hexdigest()
        storage.save_user_edition("noasr", podcast_edition("noasr", sid))
        task_id = self.enqueue_podcast(sid, "noasr", self.audio_file)
        with self.config_patch(), mock.patch.object(bw.podcast_ingest, "asr_client", None):
            summary = bw.run_once(now=time.time())
        self.assertEqual(summary["retried"], 1)
        task = storage.get_task(task_id) or {}
        self.assertEqual(task["status"], "pending")
        self.assertIn("asr_client unavailable", task["last_error"])


class BackgroundLoopTest(WorkerCase):
    def test_start_background_runs_and_stops_cleanly(self):
        calls = []
        with self.config_patch(WORKER_POLL_SECONDS=0.02), \
                mock.patch.object(bw, "run_once", side_effect=lambda: calls.append(1) or {}):
            event = threading.Event()
            thread = bw.start_background(event)
            self.assertTrue(thread.daemon)
            self.assertIs(vars(thread).get("stop_event"), event)
            deadline = time.time() + 2.0
            while not calls and time.time() < deadline:
                time.sleep(0.01)
            event.set()
            thread.join(1.0)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
