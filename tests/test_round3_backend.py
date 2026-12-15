"""Offline tests for Round 3 PR 1 backend foundations."""

from __future__ import annotations

import contextlib
import html
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asr_client  # noqa: E402
import auth  # noqa: E402
import backlog_worker as bw  # noqa: E402
import config  # noqa: E402
import news_fetch as nf  # noqa: E402
import news_server  # noqa: E402
import podcast_ingest  # noqa: E402
import storage  # noqa: E402


def _iso_ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _front_item(
    title: str,
    *,
    status: str = "pending",
    ts: float | None = None,
    image_url: str = "",
    url: str | None = None,
) -> dict:
    url = url or f"https://news.example/{title.lower().replace(' ', '-')}"
    return {
        "id": "art_" + storage.article_sidecar_id(url)[:12],
        "kind": "article",
        "title": title,
        "canonical_url": storage.canonicalize_url(url),
        "summary": f"Summary for {title}",
        "excerpt": f"Summary for {title}",
        "image_url": image_url,
        "reader": True,
        "ts": time.time() if ts is None else ts,
        "published_at": _iso_ago(1),
        "sidecar": {"type": "article", "id": storage.article_sidecar_id(url), "status": status},
    }


def _section(sec_id: str, *items: dict) -> dict:
    return {"id": sec_id, "title": sec_id.title(), "kind": "news", "items": list(items)}


def _rss_xml(items: list[tuple[str, str, datetime, str]]) -> bytes:
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0"><channel><title>Feed</title>',
    ]
    for title, link, when, desc in items:
        parts.append(
            "<item>"
            f"<title>{html.escape(title)}</title>"
            f"<link>{html.escape(link)}</link>"
            f"<description><![CDATA[{html.escape(desc)}]]></description>"
            f"<pubDate>{format_datetime(when)}</pubDate>"
            "</item>"
        )
    parts.append("</channel></rss>")
    return "".join(parts).encode("utf-8")


def _article_result(url: str, feed_summary: str = "") -> dict:
    body = f"Full text for {url}. " + ("word " * 130)
    sid = storage.article_sidecar_id(url)
    return {
        "schema_version": 1,
        "id": sid,
        "canonical_url": storage.canonicalize_url(url),
        "final_url": url,
        "title": "Extracted",
        "byline": "Reporter",
        "feed_summary": feed_summary,
        "body_text": body,
        "body_html": f"<p>{html.escape(body)}</p>",
        "provenance": {
            "status": "ok",
            "extractor": "fake",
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


class _TempNewsDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dm-r3-")
        self._saved_news_dir = config.NEWS_DIR
        config.NEWS_DIR = Path(self.tmp.name).resolve()

    def tearDown(self):
        config.NEWS_DIR = self._saved_news_dir
        self.tmp.cleanup()


class ReadStateStorageTests(_TempNewsDirCase):
    def test_read_urls_validation_canonicalization_recency_and_cap(self):
        urls = storage.update_user_read_urls(
            "u1", "https://Example.COM/a/?utm_source=x&b=2#frag", True
        )
        self.assertEqual(urls, ["https://example.com/a?b=2"])

        urls = storage.update_user_read_urls("u1", ["http://example.com/b", "https://example.com/a?b=2"], True)
        self.assertEqual(urls, ["http://example.com/b", "https://example.com/a?b=2"])

        with self.assertRaises(ValueError):
            storage.update_user_read_urls("u1", "ftp://example.com/file", True)
        with self.assertRaises(ValueError):
            storage.update_user_read_urls("u1", "https://example.com/" + "x" * 2048, True)

        urls = storage.update_user_read_urls("u1", "http://example.com/b", False)
        self.assertEqual(urls, ["https://example.com/a?b=2"])
        self.assertEqual(storage.load_read_urls("u1"), ["https://example.com/a?b=2"])

        many = [f"https://example.com/item/{i}" for i in range(2105)]
        capped = storage.update_user_read_urls("u1", many, True)
        self.assertEqual(len(capped), storage.READ_URLS_CAP)
        self.assertEqual(capped[0], storage.canonicalize_url(many[0]))
        self.assertEqual(len(set(capped)), len(capped))

    def test_refresh_state_update_preserves_read_urls(self):
        storage.update_user_read_urls("refreshuser", "https://news.example/read", True)
        storage.save_user_settings("refreshuser", {
            "sections": [
                {
                    "id": "world",
                    "title": "World",
                    "kind": "news",
                    "cap": 2,
                    "feeds": [{"name": "W", "url": "https://feed.example/rss", "max_age_hours": 48}],
                }
            ]
        })
        with mock.patch.object(nf, "_fetch_urls", return_value={}), mock.patch.object(
            config, "FETCH_EXTRACT_BUDGET_ITEMS", 5
        ), mock.patch.object(config, "FETCH_ASR_BUDGET_EPISODES", 0):
            nf.refresh_user("refreshuser")
        state = storage.load_user_state("refreshuser")
        self.assertEqual(state.get("read_urls"), ["https://news.example/read"])
        self.assertTrue(state.get("last_fetch"))


class FrontLayoutTests(_TempNewsDirCase):
    def test_scoring_extractability_image_desk_and_recency(self):
        now = time.time()
        sections = [
            _section(
                "world",
                _front_item("world-ok-old", status="ok", ts=now - 30 * 3600),
                _front_item("world-pending-new", status="pending", ts=now),
            ),
            _section("tech", _front_item("tech-ok", status="ok", ts=now - 3600)),
            _section("sport", _front_item("sport-ok", status="ok", ts=now - 2 * 3600)),
        ]
        settings = {"sections": [{"id": "world"}, {"id": "tech"}, {"id": "sport"}]}
        layout = nf._front_layout(sections, settings=settings, now_ts=now)
        self.assertEqual(layout["lead_story"], {"$ref": "#/sections/0/items/0"})
        self.assertEqual(
            layout["secondaries"],
            [{"$ref": "#/sections/1/items/0"}, {"$ref": "#/sections/2/items/0"}],
        )

        # Pass 1 treats uncached pending as equally extractable as ok.
        pending = _front_item("p", status="pending", ts=now)
        ok = _front_item("o", status="ok", ts=now)
        self.assertEqual(
            nf._score_front_item(pending, 0, now, pass_number=1),
            nf._score_front_item(ok, 0, now, pass_number=1),
        )
        self.assertLess(
            nf._score_front_item(pending, 0, now, pass_number=2),
            nf._score_front_item(ok, 0, now, pass_number=2),
        )

        # Image presence breaks an otherwise identical recency/desk tie.
        with_image = _front_item("img", status="ok", ts=now, image_url="https://img.example/x.jpg")
        no_image = _front_item("noimg", status="ok", ts=now)
        self.assertGreater(
            nf._score_front_item(with_image, 0, now, pass_number=2),
            nf._score_front_item(no_image, 0, now, pass_number=2),
        )

    def test_gated_items_avoided_when_readable_items_exist(self):
        now = time.time()
        sections = [
            _section(
                "world",
                _front_item("paywalled", status="paywalled", ts=now, url="https://news.example/pw"),
            ),
            _section(
                "tech",
                _front_item("readable", status="pending", ts=now - 40 * 3600, url="https://news.example/rd"),
            ),
        ]
        layout = nf._front_layout(sections, now_ts=now)
        self.assertEqual(layout["lead_story"], {"$ref": "#/sections/1/items/0"})
        self.assertEqual(layout["secondaries"], [])

        all_gated = [_section("world", _front_item("pw", status="paywalled", ts=now))]
        self.assertEqual(nf._front_layout(all_gated, now_ts=now)["lead_story"], {"$ref": "#/sections/0/items/0"})

    def test_refresh_two_pass_front_layout_and_secondaries_distinct_desks(self):
        now = datetime.now(UTC)
        feeds = {
            "https://world.example/rss": _rss_xml([
                (
                    "World story",
                    "https://news.example/world-1",
                    now - timedelta(hours=2),
                    "world summary long enough for test",
                ),
            ]),
            "https://tech.example/rss": _rss_xml([
                (
                    "Tech story",
                    "https://news.example/tech-1",
                    now - timedelta(hours=1),
                    "tech summary long enough for test",
                ),
            ]),
            "https://sport.example/rss": _rss_xml([
                (
                    "Sport story",
                    "https://news.example/sport-1",
                    now - timedelta(minutes=30),
                    "sport summary long enough for test",
                ),
            ]),
        }

        def feed_config(sec_id: str, title: str, url: str) -> dict:
            return {
                "id": sec_id,
                "title": title,
                "kind": "news",
                "cap": 5,
                "feeds": [{"name": sec_id, "url": url, "max_age_hours": 48}],
            }

        storage.save_user_settings("layoutuser", {
            "sections": [
                feed_config("world", "World", "https://world.example/rss"),
                feed_config("tech", "Tech", "https://tech.example/rss"),
                feed_config("sport", "Sport", "https://sport.example/rss"),
            ]
        })
        fake_ext = types.SimpleNamespace(
            extract_article=lambda url, feed_summary="": _article_result(url, feed_summary)
        )
        with mock.patch.object(nf, "fetch", side_effect=lambda url, timeout=25: feeds[url]), mock.patch.dict(
            sys.modules, {"extractor": fake_ext}
        ), mock.patch.object(config, "FETCH_EXTRACT_BUDGET_ITEMS", 10), mock.patch.object(
            config, "FETCH_EXTRACT_BUDGET_SECONDS", 5.0
        ), mock.patch.object(config, "FETCH_ASR_BUDGET_EPISODES", 0):
            edition = nf.refresh_user("layoutuser")
        self.assertEqual(edition["lead_story"], {"$ref": "#/sections/0/items/0"})
        self.assertEqual(set(edition["lead_story"].keys()), {"$ref"})
        refs = edition["front_layout"]["secondaries"]
        self.assertEqual(len(refs), 2)
        self.assertNotIn(edition["lead_story"], refs)
        self.assertEqual(
            {r["$ref"] for r in refs},
            {"#/sections/1/items/0", "#/sections/2/items/0"},
        )

    def test_backlog_patch_recomputes_lead_and_front_layout(self):
        uid = "patchuser"
        sid_a = storage.article_sidecar_id("https://news.example/a")
        sid_b = storage.article_sidecar_id("https://news.example/b")
        now = time.time()
        item_a = _front_item("A", status="pending", ts=now, url="https://news.example/a")
        item_a["sidecar"] = {"type": "article", "id": sid_a, "status": "pending"}
        item_b = _front_item("B", status="ok", ts=now, url="https://news.example/b")
        item_b["sidecar"] = {"type": "article", "id": sid_b, "status": "ok"}
        edition = {
            "schema_version": 2,
            "user_id": uid,
            "sections": [_section("world", item_a), _section("tech", item_b)],
            "lead_story": {"$ref": "#/sections/1/items/0"},
            "front_layout": {"secondaries": [{"$ref": "#/sections/0/items/0"}]},
            "stats": {},
            "feed_errors": [],
            "curated": {"title": "Watch & Listen", "items": []},
        }
        storage.save_user_edition(uid, edition)
        storage.save_user_settings(uid, {"sections": [{"id": "world"}, {"id": "tech"}]})
        sidecar_a = _article_result("https://news.example/a")
        storage.write_article_sidecar(sid_a, sidecar_a)

        def updater(item):
            item["sidecar"] = {"type": "article", "id": sid_a, "status": "ok"}
            return True

        bw._patch_editions(
            sid_a,
            updater,
            candidate_users=[uid],
            canonical_url="https://news.example/a",
            kind="article",
            article_status="ok",
        )
        updated = storage.load_user_edition(uid) or {}
        self.assertEqual(updated["lead_story"], {"$ref": "#/sections/0/items/0"})
        self.assertEqual(updated["front_layout"]["secondaries"], [{"$ref": "#/sections/1/items/0"}])

    def test_patch_edition_after_read_recomputes_front_layout(self):
        uid = "readpatch"
        sid_a = storage.article_sidecar_id("https://news.example/read-a")
        sid_b = storage.article_sidecar_id("https://news.example/read-b")
        now = time.time()
        item_a = _front_item("Read A", status="pending", ts=now, url="https://news.example/read-a")
        item_a["sidecar"] = {"type": "article", "id": sid_a, "status": "pending"}
        item_b = _front_item("Read B", status="ok", ts=now, url="https://news.example/read-b")
        item_b["sidecar"] = {"type": "article", "id": sid_b, "status": "ok"}
        storage.save_user_edition(uid, {
            "schema_version": 2,
            "user_id": uid,
            "sections": [_section("world", item_a), _section("tech", item_b)],
            "lead_story": {"$ref": "#/sections/1/items/0"},
            "front_layout": {"secondaries": []},
            "stats": {},
            "feed_errors": [],
            "curated": {"title": "Watch & Listen", "items": []},
        })
        sidecar_a = _article_result("https://news.example/read-a")
        news_server._patch_edition_after_read(
            uid,
            storage.load_user_edition(uid) or {},
            item_a,
            sidecar_a,
            sid_a,
            "ok",
        )
        updated = storage.load_user_edition(uid) or {}
        self.assertEqual(updated["lead_story"], {"$ref": "#/sections/0/items/0"})
        self.assertEqual(updated["front_layout"]["secondaries"], [{"$ref": "#/sections/1/items/0"}])


class TelemetryTests(_TempNewsDirCase):
    def _audio_file(self) -> Path:
        path = Path(self.tmp.name) / "episode.mp3"
        path.write_bytes(b"ID3" + b"x" * 512)
        return path

    def test_asr_single_shot_progress_and_elapsed_seconds(self):
        audio = self._audio_file()
        progress: list[tuple[str, int, int]] = []
        fake_result = {
            "status": "ok",
            "model": "m",
            "language": "en",
            "full_text": "hello",
            "segments": [{"start": 0.0, "end": 1.0, "text": "hello"}],
            "timestamps_estimated": False,
            "attempts": 1,
            "last_error": None,
            "endpoint": "http://asr/v1/audio/transcriptions",
            "api_mode": "openai",
        }
        with mock.patch.object(
            asr_client, "_transcribe_file", return_value=fake_result
        ) as transcribe, mock.patch.object(
            config, "ASR_CHUNK_SECONDS", 0
        ), mock.patch.object(config, "ASR_MAX_FILE_MB", 200):
            result = asr_client.transcribe_audio(
                audio, duration_seconds=10, progress_cb=lambda s, i, t: progress.append((s, i, t))
            )
        self.assertTrue(transcribe.called)
        self.assertEqual(progress, [("transcribing", 0, 1), ("transcribing", 1, 1)])
        self.assertIn("elapsed_seconds", result)
        self.assertGreaterEqual(result["elapsed_seconds"], 0.0)

    def test_asr_chunked_progress_and_transcribe_file_records_elapsed(self):
        audio = self._audio_file()
        chunk_a = Path(self.tmp.name) / "chunk_00000.wav"
        chunk_b = Path(self.tmp.name) / "chunk_00001.wav"
        chunk_a.write_bytes(b"A")
        chunk_b.write_bytes(b"B")
        progress: list[tuple[str, int, int]] = []
        results = [
            {
                "status": "ok", "model": "m", "language": "en", "full_text": "one",
                "segments": [{"start": 0.0, "end": 1.0, "text": "one"}],
                "timestamps_estimated": False, "attempts": 1, "last_error": None,
                "endpoint": "e", "api_mode": "openai",
            },
            {
                "status": "ok", "model": "m", "language": "en", "full_text": "two",
                "segments": [{"start": 0.0, "end": 1.0, "text": "two"}],
                "timestamps_estimated": False, "attempts": 1, "last_error": None,
                "endpoint": "e", "api_mode": "openai",
            },
        ]
        with mock.patch.object(config, "ASR_CHUNK_SECONDS", 30), mock.patch.object(
            config, "ASR_MAX_FILE_MB", 200
        ), mock.patch.object(asr_client.shutil, "which", return_value="/usr/bin/ffmpeg"), mock.patch.object(
            asr_client, "_chunk_audio_with_ffmpeg", return_value=(None, [(chunk_a, 5.0), (chunk_b, 5.0)])
        ), mock.patch.object(asr_client, "_transcribe_file", side_effect=results):
            result = asr_client.transcribe_audio(
                audio, progress_cb=lambda s, i, t: progress.append((s, i, t))
            )
        self.assertEqual(progress, [("transcribing", 0, 2), ("transcribing", 1, 2), ("transcribing", 2, 2)])
        self.assertEqual(result["full_text"], "one two")
        self.assertIn("elapsed_seconds", result)

        with mock.patch.object(asr_client, "_http_request", side_effect=TimeoutError("slow")), mock.patch.object(
            config, "ASR_BASE_URL", "http://127.0.0.1:9"
        ), mock.patch.object(config, "ASR_API_MODE", "openai"), mock.patch.object(
            config, "ASR_TIMEOUT_SECONDS", 1
        ):
            failed = asr_client._transcribe_file(
                audio,
                duration_seconds=1,
                mode="openai",
                base_url="http://127.0.0.1:9",
                timeout=1,
                model="",
                api_key="",
            )
        self.assertEqual(failed["status"], "error")
        self.assertIn("elapsed_seconds", failed)

    def test_podcast_transcribe_episode_propagates_progress_callback(self):
        audio = self._audio_file()
        sid = storage.podcast_sidecar_id("podcast-progress")
        calls: list[tuple[str, int, int]] = []

        def fake_transcribe(path, duration_seconds=None, progress_cb=None):
            if progress_cb:
                progress_cb("transcribing", 0, 1)
                progress_cb("transcribing", 1, 1)
            return {
                "status": "ok",
                "model": "asr",
                "language": "en",
                "full_text": "Hello world.",
                "segments": [{"id": 0, "start": 0.0, "end": 1.0, "text": "Hello world."}],
                "timestamps_estimated": False,
                "attempts": 1,
                "last_error": None,
                "elapsed_seconds": 1.25,
            }

        def fake_summarize(segments, meta):
            return {
                "status": "ok",
                "model": "llm",
                "generated_at": storage.now_iso(),
                "executive_summary": "Digest summary.",
                "takeaways": [],
                "highlights": [],
            }

        with mock.patch.object(asr_client, "transcribe_audio", side_effect=fake_transcribe), mock.patch.object(
            asr_client, "summarize_transcript", side_effect=fake_summarize
        ):
            sidecar = podcast_ingest.transcribe_episode(
                sid,
                audio,
                {"title": "Ep", "show_title": "Show", "duration_seconds": 10},
                user_id="poduser",
                progress_cb=lambda s, i, t: calls.append((s, i, t)),
            )
        self.assertEqual(calls, [("transcribing", 0, 1), ("transcribing", 1, 1)])
        self.assertEqual(sidecar["transcription"]["elapsed_seconds"], 1.25)

    def test_live_stages_roundtrip_and_worker_heartbeat(self):
        rec = storage.update_live_stage(
            "task_1", stage="transcribing", chunk_idx=1, chunk_total=3, elapsed_seconds=4.5
        )
        self.assertEqual(rec["stage"], "transcribing")
        stages = storage.load_live_stages()
        self.assertEqual(stages["stages"]["task_1"]["chunk_total"], 3)
        storage.clear_live_stage("task_1")
        self.assertNotIn("task_1", storage.load_live_stages().get("stages", {}))

        event = threading.Event()
        with mock.patch.object(bw, "run_once", return_value={}), mock.patch.object(
            config, "WORKER_POLL_SECONDS", 0.05
        ), mock.patch.object(bw, "HEARTBEAT_INTERVAL_SECONDS", 0.02):
            thread = bw.start_background(event)
            status = storage.read_worker_status()
            self.assertTrue(status["last_heartbeat_at"])
            self.assertEqual(status["pid"], os.getpid())
            self.assertEqual(status["mode"], "daemon")
            self.assertTrue(thread.heartbeat_thread.daemon)
            event.set()
            thread.join(1.0)
            thread.heartbeat_thread.join(1.0)
        self.assertFalse(thread.is_alive())
        self.assertFalse(thread.heartbeat_thread.is_alive())

        with mock.patch.object(bw, "run_once", return_value={}), contextlib.redirect_stdout(io.StringIO()):
            bw.main([])
        self.assertEqual(storage.read_worker_status()["mode"], "cli")

    def test_scheduler_status_zero_interval_off_and_active_cadence(self):
        stop = threading.Event()
        with mock.patch.object(news_server.backlog_worker, "start_background", return_value=types.SimpleNamespace()), \
                mock.patch.object(config, "REFRESH_INTERVAL_MINUTES", 0):
            news_server._start_background_threads(stop)
        sched = storage.read_scheduler_status()
        self.assertEqual(sched["interval_minutes"], 0)
        self.assertFalse(sched["enabled"])
        self.assertEqual(sched["status"], "off")
        self.assertIsNone(sched["next_run_at"])
        self.assertIn("last_run_at", sched)

        with mock.patch.object(news_server.backlog_worker, "start_background", return_value=types.SimpleNamespace()), \
                mock.patch.object(config, "REFRESH_INTERVAL_MINUTES", 5):
            news_server._start_background_threads(stop)
        sched2 = storage.read_scheduler_status()
        self.assertEqual(sched2["interval_minutes"], 5)
        self.assertTrue(sched2["enabled"])
        self.assertEqual(sched2["status"], "active")
        self.assertTrue(sched2["next_run_at"])
        self.assertIn("last_run_at", sched2)
        stop.set()


class Round3ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig = {
            "PBKDF2": auth.PBKDF2_ITERATIONS,
            "VAULT": auth._VAULT_ITERATIONS,
            "NEWS_DIR": config.NEWS_DIR,
            "STATIC_DIR": config.STATIC_DIR,
            "MARROW_SECRET_KEY": config.MARROW_SECRET_KEY,
            "COOKIE_SECURE": config.COOKIE_SECURE,
            "REFRESH_COOLDOWN_SECONDS": config.REFRESH_COOLDOWN_SECONDS,
            "REFRESH_INTERVAL_MINUTES": config.REFRESH_INTERVAL_MINUTES,
            "READ_RATE_PER_MINUTE": config.READ_RATE_PER_MINUTE,
            "LOGIN_RATE_PER_MINUTE": config.LOGIN_RATE_PER_MINUTE,
            "ABS_ALLOW_SHARED_DEFAULT_TOKEN": config.ABS_ALLOW_SHARED_DEFAULT_TOKEN,
        }
        auth.PBKDF2_ITERATIONS = 10_000
        auth._VAULT_ITERATIONS = 10_000
        cls.tmp = tempfile.TemporaryDirectory(prefix="dm-r3-server-")
        cls.news_dir = Path(cls.tmp.name).resolve()
        config.NEWS_DIR = cls.news_dir
        config.STATIC_DIR = ROOT
        config.MARROW_SECRET_KEY = "unit-test-secret-key-0123456789abcdef"
        config.COOKIE_SECURE = False
        config.REFRESH_COOLDOWN_SECONDS = 900
        config.REFRESH_INTERVAL_MINUTES = 0
        config.READ_RATE_PER_MINUTE = 50
        config.LOGIN_RATE_PER_MINUTE = 1000
        config.ABS_ALLOW_SHARED_DEFAULT_TOKEN = False
        os.environ["NEWS_TRUSTED_PROXIES"] = "127.0.0.1,::1"
        cls.server = news_server.ThreadingServer(("127.0.0.1", 0), news_server.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()
        auth.PBKDF2_ITERATIONS = cls._orig["PBKDF2"]
        auth._VAULT_ITERATIONS = cls._orig["VAULT"]
        config.NEWS_DIR = cls._orig["NEWS_DIR"]
        config.STATIC_DIR = cls._orig["STATIC_DIR"]
        config.MARROW_SECRET_KEY = cls._orig["MARROW_SECRET_KEY"]
        config.COOKIE_SECURE = cls._orig["COOKIE_SECURE"]
        config.REFRESH_COOLDOWN_SECONDS = cls._orig["REFRESH_COOLDOWN_SECONDS"]
        config.REFRESH_INTERVAL_MINUTES = cls._orig["REFRESH_INTERVAL_MINUTES"]
        config.READ_RATE_PER_MINUTE = cls._orig["READ_RATE_PER_MINUTE"]
        config.LOGIN_RATE_PER_MINUTE = cls._orig["LOGIN_RATE_PER_MINUTE"]
        config.ABS_ALLOW_SHARED_DEFAULT_TOKEN = cls._orig["ABS_ALLOW_SHARED_DEFAULT_TOKEN"]

    def setUp(self):
        for child in self.news_dir.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    child.unlink()
        news_server.reset_runtime_state()
        config.NEWS_DIR = self.news_dir
        config.REFRESH_INTERVAL_MINUTES = 0
        self.admin_pw = "test-admin-password-1"
        self.user_pw = "test-user-password-2"
        auth.create_user("alice", self.admin_pw, role="admin")
        auth.create_user("bob", self.user_pw, role="user")

    def _request(self, method, path, body=None, *, headers=None, cookie="", csrf=""):
        import http.client

        hdrs = dict(headers or {})
        if cookie:
            hdrs["Cookie"] = cookie
        if csrf:
            hdrs["X-CSRF-Token"] = csrf
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
            hdrs.setdefault("Content-Type", "application/json")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return _Resp(resp.status, list(resp.getheaders()), raw)
        finally:
            conn.close()

    def _login(self, username, password):
        r = self._request("POST", "/login", {"username": username, "password": password})
        self.assertEqual(r.status, 200, r.body[:300])
        cookie = r.header("Set-Cookie").split(";", 1)[0]
        return cookie, r.json["csrf"]

    def test_state_read_validation_csrf_and_edition_view(self):
        alice_cookie, alice_csrf = self._login("alice", self.admin_pw)
        bob_cookie, _ = self._login("bob", self.user_pw)
        storage.save_user_edition("alice", {
            "schema_version": 2,
            "user_id": "alice",
            "lead_story": None,
            "front_layout": {"secondaries": []},
            "sections": [],
            "curated": {"title": "Watch & Listen", "items": []},
        })

        r = self._request(
            "POST",
            "/api/state/read",
            {"url": "https://Example.com/story/?utm_source=x#frag", "read": True},
            cookie=alice_cookie,
        )
        self.assertEqual(r.status, 403)
        r = self._request(
            "POST",
            "/api/state/read",
            {"url": "https://Example.com/story/?utm_source=x#frag", "read": True},
            cookie=alice_cookie,
            csrf=alice_csrf,
        )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertTrue(r.json["ok"])
        canonical = storage.canonicalize_url("https://example.com/story")
        self.assertEqual(r.json["read_urls"], [canonical])

        r = self._request(
            "POST",
            "/api/state/read",
            {"urls": ["https://example.com/2", "https://example.com/3"], "read": True},
            cookie=alice_cookie,
            csrf=alice_csrf,
        )
        self.assertEqual(r.status, 200)
        self.assertEqual(
            r.json["read_urls"],
            ["https://example.com/2", "https://example.com/3", canonical],
        )
        r = self._request(
            "POST",
            "/api/state/read",
            {"url": "https://example.com/2", "read": False},
            cookie=alice_cookie,
            csrf=alice_csrf,
        )
        self.assertEqual(r.status, 200)
        self.assertNotIn("https://example.com/2", r.json["read_urls"])

        for bad in (
            {"url": "ftp://example.com/a", "read": True},
            {"url": "https://example.com/" + "x" * 2048, "read": True},
            {"urls": [f"https://example.com/{i}" for i in range(201)], "read": True},
            {"url": "https://example.com/a"},
        ):
            r = self._request(
                "POST", "/api/state/read", bad, cookie=alice_cookie, csrf=alice_csrf
            )
            self.assertEqual(r.status, 400, bad)

        edition = self._request("GET", "/api/edition", cookie=alice_cookie)
        self.assertEqual(edition.status, 200)
        self.assertEqual(
            edition.json["read_urls"], ["https://example.com/3", canonical]
        )
        on_disk = storage.read_json(storage.user_edition_path("alice"), {})
        self.assertNotIn("read_urls", on_disk)

        bob_ed = self._request("GET", "/api/edition", cookie=bob_cookie)
        self.assertEqual(bob_ed.status, 200)
        self.assertEqual(bob_ed.json["read_urls"], [])

    def test_tasks_api_scope_redaction_schedules_retry_and_dismiss(self):
        alice_cookie, alice_csrf = self._login("alice", self.admin_pw)
        bob_cookie, bob_csrf = self._login("bob", self.user_pw)

        def enqueue_failed(uid, title, path, error):
            tid = storage.enqueue_task({
                "type": "podcast_transcribe",
                "payload": {
                    "title": title,
                    "show_title": "Private Show",
                    "audio_path": path,
                    "relative_path": "Show/secret.mp3",
                    "endpoint": "http://secret-asr:8000/v1/audio/transcriptions",
                    "model": "secret-whisper-model",
                    "user_ids": [uid],
                },
                "user_ids": [uid],
                "max_attempts": 1,
            })
            storage.fail_task(tid, permanent=True, error=error)
            return tid

        alice_failed = enqueue_failed(
            "alice",
            "Alice Private Pod",
            "/home/alice/secret/ep.mp3",
            "TimeoutError: POST http://secret-asr:8000/home/alice/secret/ep.mp3 traceback",
        )
        bob_failed = enqueue_failed(
            "bob",
            "Bob Private Pod",
            "/home/bob/secret/ep.mp3",
            "RuntimeError: backend exploded at /home/bob/secret/ep.mp3",
        )
        bob_active = storage.enqueue_task({
            "type": "article_extract",
            "payload": {
                "title": "Bob article",
                "url": "https://news.example/bob",
                "audio_path": "/home/bob/private/file",
                "user_ids": ["bob"],
            },
            "user_ids": ["bob"],
        })
        alice_active = storage.enqueue_task({
            "type": "podcast_transcribe",
            "payload": {"title": "Alice active", "user_ids": ["alice"]},
            "user_ids": ["alice"],
        })
        done_ids = []
        for i in range(6):
            tid = storage.enqueue_task({
                "type": "podcast_transcribe",
                "payload": {"title": f"Done pod {i}", "user_ids": ["alice"]},
                "user_ids": ["alice"],
            })
            storage.complete_task(tid)
            done_ids.append(tid)
        article_done = storage.enqueue_task({
            "type": "article_extract",
            "payload": {"title": "Done article", "user_ids": ["alice"]},
            "user_ids": ["alice"],
        })
        storage.complete_task(article_done)

        storage.write_worker_status({
            "last_heartbeat_at": storage.now_iso(),
            "pid": 4242,
            "mode": "daemon",
        })
        storage.update_live_stage(
            alice_active, stage="transcribing", chunk_idx=1, chunk_total=3, elapsed_seconds=12.5
        )
        storage.write_scheduler_status({
            "interval_minutes": 0,
            "enabled": False,
            "status": "off",
            "last_run_at": "2026-12-15T00:00:00Z",
            "next_run_at": None,
        })
        with news_server._refresh_lock:
            st = news_server._refresh_state_for("alice")
            st["last_started"] = time.time()

        r = self._request("GET", "/api/tasks", cookie=alice_cookie)
        self.assertEqual(r.status, 200, r.body[:400])
        data = r.json
        self.assertTrue(data["ok"])
        self.assertTrue(data["worker"]["alive"])
        self.assertFalse(data["worker"]["stale"])
        self.assertEqual(data["worker"]["pid"], 4242)
        self.assertEqual(data["worker"]["mode"], "daemon")
        self.assertGreater(data["refresh"]["cooldown_remaining"], 0)
        by_label = {s["label"]: s for s in data["schedules"]}
        self.assertEqual(by_label["Edition print"]["cadence"], "off")
        self.assertEqual(by_label["Edition print"]["status"], "off")
        self.assertIn("Post-print retention", by_label)
        self.assertIn("after auto-print", by_label["Post-print retention"]["trigger"].lower())
        self.assertNotIn("03:00", json.dumps(data))
        self.assertIn(alice_active, data["live_stages"])
        stage = data["live_stages"][alice_active]
        self.assertEqual(stage["stage"], "transcribing")
        self.assertEqual(stage["chunk_idx"], 1)
        self.assertEqual(stage["chunk_total"], 3)
        self.assertEqual(stage["elapsed_seconds"], 12.5)
        self.assertGreaterEqual(data["done_count"], 7)
        self.assertLessEqual(len(data["recent"]), 5)
        all_ids = {t["id"] for t in data["tasks"]}
        self.assertIn(alice_failed, all_ids)
        self.assertNotIn(bob_failed, all_ids)
        self.assertNotIn(bob_active, all_ids)
        alice_failed_view = next(t for t in data["tasks"] if t["id"] == alice_failed)
        self.assertIn("secret-asr", str(alice_failed_view.get("last_error")))
        self.assertIn("endpoint", alice_failed_view)
        self.assertEqual(alice_failed_view.get("model"), "secret-whisper-model")

        r_bob = self._request("GET", "/api/tasks", cookie=bob_cookie)
        self.assertEqual(r_bob.status, 200)
        bob_data = r_bob.json
        bob_ids = {t["id"] for t in bob_data["tasks"]}
        self.assertIn(bob_failed, bob_ids)
        self.assertIn(bob_active, bob_ids)
        self.assertNotIn(alice_failed, bob_ids)
        self.assertNotIn(alice_active, bob_ids)
        raw_bob = json.dumps(bob_data)
        self.assertNotIn("secret-asr", raw_bob)
        self.assertNotIn("secret-whisper-model", raw_bob)
        self.assertNotIn("/home/bob/secret/ep.mp3", raw_bob)
        self.assertNotIn("/home/bob/private/file", raw_bob)
        self.assertNotIn("diagnostic", raw_bob)
        bob_failed_view = next(t for t in bob_data["tasks"] if t["id"] == bob_failed)
        self.assertEqual(
            bob_failed_view["last_error"],
            "Audio transcription failed — contact admin",
        )
        for forbidden in ("endpoint", "model", "payload", "audio_path", "diagnostic"):
            self.assertNotIn(forbidden, bob_failed_view)
            self.assertNotIn(forbidden, next(t for t in bob_data["tasks"] if t["id"] == bob_active))

        storage.write_worker_status({
            "last_heartbeat_at": "2000-01-01T00:00:00Z",
            "pid": 1,
            "mode": "daemon",
        })
        stale = self._request("GET", "/api/tasks", cookie=bob_cookie).json["worker"]
        self.assertTrue(stale["stale"])
        self.assertFalse(stale["alive"])

        # retry/dismiss permissions, CSRF, state transitions
        r = self._request(
            "POST", "/api/tasks/retry", {"task_id": alice_failed}, cookie=bob_cookie, csrf=bob_csrf
        )
        self.assertEqual(r.status, 403)
        r = self._request(
            "POST", "/api/tasks/retry", {"task_id": alice_failed}, cookie=alice_cookie
        )
        self.assertEqual(r.status, 403)
        before = time.time()
        r = self._request(
            "POST", "/api/tasks/retry", {"task_id": alice_failed}, cookie=alice_cookie, csrf=alice_csrf
        )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertEqual(r.json["task"]["status"], "pending")
        requeued = storage.get_task(alice_failed) or {}
        self.assertEqual(requeued["status"], "pending")
        self.assertEqual(requeued["attempts"], 0)
        self.assertIsNone(requeued["last_error"])
        self.assertLessEqual(float(requeued["next_attempt_at"]), time.time() + 1)
        self.assertGreaterEqual(float(requeued["next_attempt_at"]), before - 1)

        dismiss_failed = enqueue_failed("alice", "Dismiss me", "/tmp/x.mp3", "boom")
        r = self._request("POST", "/api/tasks/dismiss", {"task_id": dismiss_failed}, cookie=bob_cookie, csrf=bob_csrf)
        self.assertEqual(r.status, 403)
        r = self._request(
            "POST", "/api/tasks/dismiss", {"task_id": dismiss_failed}, cookie=alice_cookie, csrf=alice_csrf
        )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertIsNone(storage.get_task(dismiss_failed))
        r = self._request("POST", "/api/tasks/retry", {"task_id": "missing"}, cookie=alice_cookie, csrf=alice_csrf)
        self.assertEqual(r.status, 404)
        r = self._request("POST", "/api/tasks/retry", {"task_id": done_ids[0]}, cookie=alice_cookie, csrf=alice_csrf)
        self.assertEqual(r.status, 409)

    def test_podcast_resummarize_endpoint_auth_csrf_errors_and_edition_sync(self):
        alice_cookie, alice_csrf = self._login("alice", self.admin_pw)
        bob_cookie, bob_csrf = self._login("bob", self.user_pw)
        sid = "d" * 64
        sidecar = {
            "schema_version": 1,
            "id": sid,
            "canonical_url": "https://abs.local/item/ep1",
            "title": "Episode One",
            "source": "Show One",
            "abs": {"episode_title": "Episode One", "show_title": "Show One", "duration_seconds": 600},
            "audio": {"duration_seconds": 600, "sha256": "deadbeef"},
            "transcription": {
                "status": "ok",
                "model": "cohere-asr2",
                "segments": [
                    {"start": 5.0, "end": 18.0, "text": "Key announcement about European grid storage."}
                ],
                "full_text": "Key announcement about European grid storage.",
            },
            "digest": {
                "status": "degraded",
                "model": "extractive",
                "executive_summary": "Intro greeting.",
                "takeaways": ["Intro greeting."],
                "highlights": [],
            },
        }
        storage.write_podcast_sidecar(sid, sidecar)
        storage.save_user_edition(
            "alice",
            {
                "schema_version": 2,
                "sections": [
                    {
                        "id": "podcasts",
                        "kind": "podcasts",
                        "title": "Podcasts",
                        "items": [
                            {
                                "id": "ep1",
                                "kind": "podcast",
                                "title": "Episode One",
                                "source": "Show One",
                                "canonical_url": "https://abs.local/item/ep1",
                                "summary": "Intro greeting.",
                                "takeaways": ["Intro greeting."],
                                "sidecar": {"type": "podcast", "id": sid, "status": "ok"},
                            }
                        ],
                    }
                ],
            },
        )
        storage.save_user_edition("bob", {"schema_version": 2, "sections": []})

        # Unauthenticated, invalid sidecar id, missing CSRF, and cross-user access rejected.
        self.assertEqual(self._request("POST", f"/api/podcast/{sid}/resummarize", {}).status, 401)
        self.assertEqual(
            self._request("POST", "/api/podcast/bad-id/resummarize", {}, cookie=alice_cookie, csrf=alice_csrf).status,
            404,
        )
        self.assertEqual(
            self._request("POST", f"/api/podcast/{sid}/resummarize", {}, cookie=alice_cookie).status,
            403,
        )
        self.assertEqual(
            self._request("POST", f"/api/podcast/{sid}/resummarize", {}, cookie=bob_cookie, csrf=bob_csrf).status,
            403,
        )

        # Unconfigured LLM returns clear 400 error without overwriting existing digest.
        with mock.patch.object(config, "LLM_BASE_URL", ""), mock.patch.object(config, "sync_ai_runtime"):
            r = self._request(
                "POST", f"/api/podcast/{sid}/resummarize", {}, cookie=alice_cookie, csrf=alice_csrf
            )
            self.assertEqual(r.status, 400)
            self.assertEqual(r.json["reason"], "llm_unconfigured")
            self.assertIn("LLM_BASE_URL", r.json["error"])

        # raise_on_error=True surfaces LLM failures cleanly; default degrades silently.
        with (
            mock.patch.object(config, "LLM_BASE_URL", "http://llm.local:8080"),
            mock.patch.object(config, "sync_ai_runtime"),
            mock.patch.object(asr_client, "_call_llm", side_effect=RuntimeError("LLM HTTP 502 Bad Gateway: /v1")),
        ):
            degraded = asr_client.summarize_transcript(
                sidecar["transcription"]["segments"], {"episode_title": "Episode One"}
            )
            self.assertEqual(degraded["status"], "degraded")
            with self.assertRaises(RuntimeError):
                asr_client.summarize_transcript(
                    sidecar["transcription"]["segments"],
                    {"episode_title": "Episode One"},
                    raise_on_error=True,
                )

        # Happy path updates sidecar digest + edition card while preserving transcript segments.
        fresh_digest = {
            "status": "ok",
            "model": "local-qwen",
            "generated_at": "2026-12-15T12:00:00Z",
            "executive_summary": "Deep dive on European grid battery expansion.",
            "takeaways": ["Battery capacity doubled year-over-year."],
            "highlights": [
                {
                    "start_sec": 5.0,
                    "end_sec": 18.0,
                    "title": "Grid storage",
                    "summary": "Storage rollout.",
                    "quote": "Key announcement.",
                }
            ],
        }
        with (
            mock.patch.object(config, "LLM_BASE_URL", "http://llm.local:8080"),
            mock.patch.object(config, "sync_ai_runtime"),
            mock.patch.object(asr_client, "summarize_transcript", return_value=fresh_digest) as m_sum,
        ):
            r = self._request(
                "POST", f"/api/podcast/{sid}/resummarize", {}, cookie=alice_cookie, csrf=alice_csrf
            )
            self.assertEqual(r.status, 200, r.body[:300])
            self.assertTrue(m_sum.called)
            self.assertTrue(m_sum.call_args.kwargs.get("raise_on_error"))
            self.assertEqual(r.json["sidecar"]["digest"]["status"], "ok")
            self.assertEqual(
                r.json["sidecar"]["digest"]["executive_summary"],
                "Deep dive on European grid battery expansion.",
            )
            self.assertEqual(
                r.json["sidecar"]["transcription"]["segments"],
                sidecar["transcription"]["segments"],
            )
        ed = storage.load_user_edition("alice") or {}
        pod_item = ed["sections"][0]["items"][0]
        self.assertEqual(pod_item["summary"], "Deep dive on European grid battery expansion.")
        self.assertEqual(pod_item["takeaways"], ["Battery capacity doubled year-over-year."])



class _Resp:
    def __init__(self, status: int, headers: list[tuple[str, str]], body: bytes):
        self.status = status
        self.headers = headers
        self.body = body
        self.json = None
        try:
            self.json = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.json = None

    def header(self, name: str, default: str = "") -> str:
        for k, v in self.headers:
            if k.lower() == name.lower():
                return v
        return default


if __name__ == "__main__":
    unittest.main()
