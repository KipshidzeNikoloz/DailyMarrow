"""Offline tests for the multi-user news fetcher."""

import contextlib
import hashlib
import html
import io
import json
import os
import sys
import tempfile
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

import auth  # noqa: E402
import config  # noqa: E402
import news_fetch as nf  # noqa: E402
import storage  # noqa: E402


def rss_xml(items, title="Feed"):
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f"<rss version=\"2.0\"><channel><title>{html.escape(title)}</title>",
    ]
    for title_text, link, when, desc in items:
        date = format_datetime(when) if when is not None else ""
        desc_html = html.escape(desc)
        parts.append(
            "<item>"
            f"<title>{html.escape(title_text)}</title>"
            f"<link>{html.escape(link)}</link>"
            "<description><![CDATA[%s]]></description>"
            "%s"
            "</item>" % (desc_html, f"<pubDate>{date}</pubDate>" if date else "")
        )
    parts.append("</channel></rss>")
    return "".join(parts).encode("utf-8")


def recent(hours=1.0):
    return datetime.now(UTC) - timedelta(hours=hours)


def article_result(url, feed_summary="", status="ok", extractor="fake", fetched_at=None, words=130):
    body = f"Full text for {url}. " + ("word " * words)
    sid = storage.article_sidecar_id(url)
    return {
        "schema_version": 1,
        "id": sid,
        "canonical_url": storage.canonicalize_url(url),
        "final_url": url,
        "title": "Extracted title",
        "byline": "Reporter",
        "feed_summary": feed_summary,
        "body_text": body,
        "body_html": f"<p>{html.escape(body)}</p>",
        "provenance": {
            "status": status,
            "extractor": extractor,
            "fallback_chain_tried": ["fake"],
            "http_status": 200,
            "content_type": "text/html",
            "fetched_at": fetched_at or storage.now_iso(),
            "word_count": len(body.split()),
            "char_count": len(body),
            "paywall_detected": status == "paywalled",
            "robots_allowed": status != "blocked",
            "attempts": 1,
            "next_retry_at": None,
            "last_error": None,
        },
    }


class FakeFeedFetcher:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def __call__(self, url, timeout=25):
        self.calls.append(url)
        value = self.mapping.get(url)
        if value is None:
            raise ValueError("HTTP Error 404: Not Found")
        if isinstance(value, Exception):
            raise value
        return value


class NewsFetchCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_news_dir = config.NEWS_DIR
        config.NEWS_DIR = Path(self.tmp.name).resolve()

    def tearDown(self):
        config.NEWS_DIR = self.old_news_dir
        self.tmp.cleanup()

    def write_users(self, *uids):
        data = {
            "schema_version": 1,
            "users": {
                uid: {"username": uid, "role": "user", "created_at": storage.now_iso()}
                for uid in uids
            },
        }
        storage.users_db_path().parent.mkdir(parents=True, exist_ok=True)
        storage.atomic_write_json(storage.users_db_path(), data)

    def config_patch(self, **kwargs):
        defaults = {
            "FETCH_EXTRACT_BUDGET_ITEMS": 20,
            "FETCH_EXTRACT_BUDGET_SECONDS": 5.0,
            "EXTRACT_WORKERS": 2,
            "ARTICLE_CACHE_TTL_HOURS": 168,
            "FETCH_ASR_BUDGET_EPISODES": 0,
            "EXTRACT_MAX_RETRIES": 3,
        }
        defaults.update(kwargs)
        stack = contextlib.ExitStack()
        for name, value in defaults.items():
            stack.enter_context(mock.patch.object(config, name, value))
        return stack

    def fake_extractor(self, fn):
        module = types.SimpleNamespace(extract_article=fn)
        return mock.patch.dict(sys.modules, {"extractor": module})


class DefaultTemplateTest(NewsFetchCase):
    def test_default_template_matches_builtin_sections(self):
        self.assertEqual(nf.default_sections_template(), nf.sections_to_json(nf.DEFAULT_SECTIONS))

    def test_new_user_without_settings_uses_template(self):
        sections = nf.load_user_sections("brand_new_user")
        expected = nf.sections_from_json(nf.sections_to_json(nf.DEFAULT_SECTIONS))
        self.assertEqual([s[0] for s in sections], [s[0] for s in expected])
        self.assertEqual(sections[0][3][0][1], expected[0][3][0][1])


class MultiUserTest(NewsFetchCase):
    def test_cross_user_feed_fetch_dedup_isolation_and_max_age(self):
        self.write_users("alice", "bob")
        shared_url = "https://shared.example/rss"
        alice_url = "https://alice.example/rss"
        bob_url = "https://bob.example/rss"
        shared = rss_xml([
            ("Shared recent", "https://news.example/shared-recent", recent(1),
             "shared recent summary long enough for the test"),
            ("Shared old", "https://news.example/shared-old", recent(10),
             "shared old summary long enough for the test"),
        ])
        alice_feed = rss_xml([
            ("Alice only", "https://news.example/alice-only", recent(2), "alice only summary long enough for the test"),
        ])
        bob_feed = rss_xml([
            ("Bob only", "https://news.example/bob-only", recent(2), "bob only summary long enough for the test"),
        ])
        storage.save_user_settings("alice", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "Shared", "url": shared_url, "max_age_hours": 48},
                {"name": "Alice Feed", "url": alice_url, "max_age_hours": 48},
            ]},
        ]})
        storage.save_user_settings("bob", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "Shared", "url": shared_url, "max_age_hours": 2},
                {"name": "Bob Feed", "url": bob_url, "max_age_hours": 48},
            ]},
        ]})
        fetcher = FakeFeedFetcher({shared_url: shared, alice_url: alice_feed, bob_url: bob_feed})

        def fake_extract(url, feed_summary=""):
            return article_result(url, feed_summary)

        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=fetcher), \
                self.fake_extractor(fake_extract):
            result = nf.refresh_all_users()

        self.assertEqual(set(result["editions"]), {"alice", "bob"})
        # Every unique URL was fetched exactly once across both accounts.
        self.assertEqual(fetcher.calls.count(shared_url), 1)
        self.assertEqual(fetcher.calls.count(alice_url), 1)
        self.assertEqual(fetcher.calls.count(bob_url), 1)

        alice_ed = json.loads(storage.user_edition_path("alice").read_text("utf-8"))
        bob_ed = json.loads(storage.user_edition_path("bob").read_text("utf-8"))
        alice_links = [it["canonical_url"] for it in alice_ed["sections"][0]["items"]]
        bob_links = [it["canonical_url"] for it in bob_ed["sections"][0]["items"]]
        self.assertIn("https://news.example/shared-old", alice_links)
        self.assertIn("https://news.example/shared-recent", alice_links)
        self.assertIn("https://news.example/alice-only", alice_links)
        self.assertNotIn("https://news.example/bob-only", alice_links)
        self.assertIn("https://news.example/shared-recent", bob_links)
        self.assertIn("https://news.example/bob-only", bob_links)
        self.assertNotIn("https://news.example/shared-old", bob_links)
        self.assertNotIn("https://news.example/alice-only", bob_links)

        for uid, ed in (("alice", alice_ed), ("bob", bob_ed)):
            self.assertEqual(ed["schema_version"], 2)
            self.assertEqual(ed["user_id"], uid)
            self.assertTrue(ed["edition_id"])
            self.assertTrue(ed["generated_at"].endswith("Z"))
            self.assertTrue(ed["generated"])
            self.assertTrue(ed["generated_human"])
            self.assertTrue(ed["masthead_date"])
            self.assertIn("feed_errors", ed)
            self.assertIn("stats", ed)
            self.assertTrue(ed["lead_story"]["$ref"].startswith("#/sections/"))
            for item in ed["sections"][0]["items"]:
                self.assertEqual(item["kind"], "article")
                self.assertIn("published_at", item)
                self.assertNotIn("link", item)
                self.assertNotIn("published", item)
                self.assertIn("source_feed_url", item)
                self.assertIn("read_time_minutes", item)
                self.assertIn("excerpt", item)
                self.assertEqual(item["sidecar"]["type"], "article")
                self.assertEqual(item["sidecar"]["status"], "ok")
                self.assertTrue(item["canonical_url"].startswith("https://"))
        self.assertEqual(alice_ed["stats"]["articles_total"], 3)
        self.assertEqual(alice_ed["stats"]["articles_fulltext_ok"], 3)
        self.assertEqual(bob_ed["stats"]["articles_total"], 2)

        alice_state = storage.load_user_state("alice")
        self.assertTrue(alice_state["last_fetch"])
        self.assertTrue(alice_state["feed_health"][shared_url]["ok"])
        bob_state = storage.load_user_state("bob")
        self.assertIn(shared_url, bob_state["feed_health"])


class DedupeInterleaveFailureTest(NewsFetchCase):
    def test_dedupe_fair_interleave_and_feed_failure_isolation(self):
        feed_a = "https://a.example/rss"
        feed_b = "https://b.example/rss"
        broken = "https://broken.example/rss"
        a_xml = rss_xml([
            ("A1", "https://news.example/a1", recent(1), "a1 summary long enough for the test to keep"),
            ("A2", "https://news.example/a2", recent(2), "a2 summary long enough for the test to keep"),
            ("A3", "https://news.example/a3", recent(3), "a3 summary long enough for the test to keep"),
        ])
        b_xml = rss_xml([
            ("B1", "https://news.example/b1", recent(1.5), "b1 summary long enough for the test to keep"),
            ("B2", "https://news.example/b2", recent(3.5), "b2 summary long enough for the test to keep"),
            ("Duplicate", "https://news.example/a1?utm_source=mirror", recent(2.5),
             "dup summary long enough for the test"),
        ])
        storage.save_user_settings("carol", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 4, "feeds": [
                {"name": "Source A", "url": feed_a, "max_age_hours": 48},
                {"name": "Source B", "url": feed_b, "max_age_hours": 48},
                {"name": "Broken", "url": broken, "max_age_hours": 48},
            ]},
        ]})
        fetcher = FakeFeedFetcher({
            feed_a: a_xml,
            feed_b: b_xml,
            broken: ValueError("HTTP Error 404: Not Found"),
        })

        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=fetcher), \
                self.fake_extractor(lambda url, s="": article_result(url, s)):
            edition = nf.refresh_user("carol")

        items = edition["sections"][0]["items"]
        self.assertEqual([it["title"] for it in items], ["A1", "B1", "A2", "B2"])
        self.assertEqual([it["source"] for it in items], ["Source A", "Source B", "Source A", "Source B"])
        self.assertEqual(len(edition["feed_errors"]), 1)
        err = edition["feed_errors"][0]
        self.assertEqual(err["feed_url"], broken)
        self.assertIn("404", err["error"])
        self.assertTrue(err["at"])
        self.assertEqual(edition["stats"]["feeds_failed"], 1)
        self.assertEqual(edition["stats"]["articles_total"], 4)
        state = storage.load_user_state("carol")
        self.assertFalse(state["feed_health"][broken]["ok"])
        self.assertTrue(state["feed_health"][feed_a]["ok"])


class ReadingRulesFetchTest(NewsFetchCase):
    def test_reading_rules_filter_include_exclude_and_muted_feeds(self):
        feed_url = "https://rules.example/rss"
        muted_url = "https://muted.example/rss"
        xml = rss_xml([
            ("Climate win", "https://news.example/climate", recent(1),
             "climate summary long enough for the rules test"),
            ("Sponsored junk", "https://news.example/ad", recent(2),
             "sponsored summary long enough for the rules test"),
            ("Local sport", "https://news.example/sport", recent(3),
             "sport summary long enough for the rules test"),
        ])
        muted_xml = rss_xml([
            ("Climate but muted", "https://news.example/muted", recent(1),
             "climate summary long enough for the rules test"),
        ])
        storage.save_user_settings("erin", {
            "sections": [{
                "id": "world", "title": "World", "kind": "news", "cap": 10,
                "feeds": [
                    {"name": "Rules", "url": feed_url, "max_age_hours": 48},
                    {"name": "Muted", "url": muted_url, "max_age_hours": 48},
                ],
            }],
            "reading_rules": {
                "include": ["climate"],
                "exclude": ["sponsored"],
                "muted_feeds": [muted_url],
            },
        })
        fetcher = FakeFeedFetcher({feed_url: xml, muted_url: muted_xml})
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=fetcher), \
                self.fake_extractor(lambda url, s="": article_result(url, s)):
            edition = nf.refresh_user("erin")
        items = edition["sections"][0]["items"]
        self.assertEqual([it["title"] for it in items], ["Climate win"])


class ExtractionBudgetTest(NewsFetchCase):
    def test_hybrid_budget_prioritizes_lead_and_top_per_section(self):
        world_url = "https://world.example/rss"
        tech_url = "https://tech.example/rss"
        world_xml = rss_xml([
            ("W1", "https://news.example/w1", recent(1), "world one summary long enough for the test"),
            ("W2", "https://news.example/w2", recent(2), "world two summary long enough for the test"),
        ])
        tech_xml = rss_xml([
            ("T1", "https://news.example/t1", recent(1.5), "tech one summary long enough for the test"),
            ("T2", "https://news.example/t3", recent(3), "tech two summary long enough for the test"),
        ])
        storage.save_user_settings("dave", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "W", "url": world_url, "max_age_hours": 48}]},
            {"id": "tech", "title": "Tech", "kind": "news", "cap": 5, "feeds": [
                {"name": "T", "url": tech_url, "max_age_hours": 48}]},
        ]})
        calls = []

        def fake_extract(url, feed_summary=""):
            calls.append(url)
            return article_result(url, feed_summary)

        feed_map = {world_url: world_xml, tech_url: tech_xml}
        with self.config_patch(FETCH_EXTRACT_BUDGET_ITEMS=2, FETCH_EXTRACT_BUDGET_SECONDS=5), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher(feed_map)), \
                self.fake_extractor(fake_extract):
            edition = nf.refresh_user("dave")

        self.assertEqual(set(calls), {"https://news.example/w1", "https://news.example/t1"})
        self.assertEqual(len(calls), 2)
        by_title = {}
        for sec in edition["sections"]:
            for item in sec["items"]:
                by_title[item["title"]] = item
        self.assertEqual(by_title["W1"]["sidecar"]["status"], "ok")
        self.assertEqual(by_title["T1"]["sidecar"]["status"], "ok")
        self.assertEqual(by_title["W2"]["sidecar"]["status"], "pending")
        self.assertEqual(by_title["T2"]["sidecar"]["status"], "pending")
        self.assertEqual(by_title["W2"]["excerpt"], by_title["W2"]["summary"])
        self.assertEqual(edition["stats"]["articles_total"], 4)
        self.assertEqual(edition["stats"]["articles_fulltext_ok"], 2)
        self.assertEqual(edition["stats"]["articles_pending"], 2)

        tasks = storage.list_tasks("pending")
        self.assertEqual(len(tasks), 2)
        payloads = {t["payload"]["url"]: t for t in tasks}
        self.assertEqual(set(payloads), {"https://news.example/w2", "https://news.example/t3"})
        for url, task in payloads.items():
            self.assertEqual(task["type"], "article_extract")
            payload = task["payload"]
            self.assertEqual(payload["sidecar_id"], storage.article_sidecar_id(url))
            self.assertEqual(payload["title"], "W2" if "w2" in url else "T2")
            self.assertTrue(payload["feed_summary"])
            self.assertEqual(payload["user_ids"], ["dave"])
            self.assertEqual(task["user_ids"], ["dave"])
            sidecar = storage.read_article_sidecar(payload["sidecar_id"]) or {}
            self.assertEqual(sidecar["provenance"]["status"], "pending")

    def test_transient_extraction_error_becomes_pending_and_enqueued(self):
        feed_url = "https://err.example/rss"
        xml = rss_xml([
            ("E1", "https://news.example/e1", recent(1), "error summary long enough for the test"),
            ("E2", "https://news.example/e2", recent(2), "ok summary long enough for the test"),
        ])
        storage.save_user_settings("erin", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "E", "url": feed_url, "max_age_hours": 48}]},
        ]})

        def fake_extract(url, feed_summary=""):
            if "e1" in url:
                raise RuntimeError("upstream timeout")
            return article_result(url, feed_summary)

        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(fake_extract):
            edition = nf.refresh_user("erin")

        items = {it["title"]: it for it in edition["sections"][0]["items"]}
        self.assertEqual(items["E1"]["sidecar"]["status"], "pending")
        self.assertEqual(items["E2"]["sidecar"]["status"], "ok")
        self.assertEqual(edition["stats"]["articles_pending"], 1)
        self.assertEqual(edition["stats"]["articles_fulltext_ok"], 1)
        tasks = storage.list_tasks("pending")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["payload"]["url"], "https://news.example/e1")

    def test_cache_hit_reuses_fresh_ok_sidecar_without_extracting(self):
        feed_url = "https://cache.example/rss"
        url = "https://news.example/cached"
        xml = rss_xml([("Cached", url, recent(1), "cached summary long enough for the test")])
        storage.save_user_settings("frank", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "C", "url": feed_url, "max_age_hours": 48}]},
        ]})
        sid = storage.article_sidecar_id(url)
        storage.write_article_sidecar(sid, article_result(url, "original summary", extractor="cached"))
        called = []

        def fake_extract(url, feed_summary=""):
            called.append(url)
            raise AssertionError("cache hit should not extract")

        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(fake_extract):
            edition = nf.refresh_user("frank")

        self.assertEqual(called, [])
        item = edition["sections"][0]["items"][0]
        self.assertEqual(item["sidecar"]["status"], "ok")
        self.assertEqual(item["sidecar"]["extractor"], "cached")
        self.assertEqual(edition["stats"]["articles_fulltext_ok"], 1)


class FilteringAndBackfillTest(NewsFetchCase):
    def test_excluded_statuses_defaults_and_flags(self):
        self.assertEqual(
            nf.excluded_statuses({}),
            {"paywalled", "blocked", "degraded"},
        )
        self.assertEqual(
            nf.excluded_statuses({"require_full_text": False}),
            {"paywalled", "blocked"},
        )
        self.assertEqual(
            nf.excluded_statuses(
                {"hide_unreadable_articles": False, "require_full_text": False}
            ),
            set(),
        )
        self.assertEqual(
            nf.excluded_statuses({"hide_unreadable_articles": False}),
            {"paywalled", "blocked", "degraded"},
        )

    def test_reader_false_links_are_exempt_and_not_filtered(self):
        feed_url = "https://exempt.example/rss"
        yt = "https://www.youtube.com/watch?v=exempt123"
        news = "https://news.example/exempt-story"
        xml = rss_xml([
            ("Video item", yt, recent(1), "video summary long enough for the test"),
            ("News item", news, recent(2), "news summary long enough for the test"),
        ])
        sid_yt = storage.article_sidecar_id(yt)
        storage.write_article_sidecar(
            sid_yt, article_result(yt, "blocked cache", status="blocked", extractor="cached")
        )
        storage.save_user_settings("exempt", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "Wire", "url": feed_url, "max_age_hours": 48}]},
        ]})
        calls = []

        def fake_extract(url, feed_summary=""):
            calls.append(url)
            return article_result(url, feed_summary)

        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(fake_extract):
            edition = nf.refresh_user("exempt")

        self.assertEqual(calls, [news])
        items = {it["canonical_url"]: it for it in edition["sections"][0]["items"]}
        self.assertIn(nf.storage.canonicalize_url(yt), items)
        self.assertIn(nf.storage.canonicalize_url(news), items)
        video = items[nf.storage.canonicalize_url(yt)]
        self.assertIs(video["reader"], False)
        status = (video.get("sidecar") or {}).get("status")
        self.assertNotIn(status, ("degraded", "blocked", "paywalled"))
        tasks = storage.list_tasks("pending")
        self.assertFalse(
            [t for t in tasks if (t.get("payload") or {}).get("url") == yt]
        )

    def test_cached_excluded_candidate_is_skipped_without_extraction(self):
        feed_url = "https://skipcache.example/rss"
        item1 = "https://news.example/skip1"
        item2 = "https://news.example/skip2"
        item3 = "https://news.example/skip3"
        xml = rss_xml([
            ("Item 1", item1, recent(1), "first summary long enough for the test"),
            ("Item 2", item2, recent(2), "second summary long enough for the test"),
            ("Item 3", item3, recent(3), "third summary long enough for the test"),
        ])
        sid1 = storage.article_sidecar_id(item1)
        storage.write_article_sidecar(
            sid1, article_result(item1, "paywall cache", status="paywalled")
        )
        storage.save_user_settings("skipcache", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 1, "feeds": [
                {"name": "Wire", "url": feed_url, "max_age_hours": 48}]},
        ]})
        calls = []

        def fake_extract(url, feed_summary=""):
            calls.append(url)
            return article_result(url, feed_summary)

        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(fake_extract):
            edition = nf.refresh_user("skipcache")

        self.assertEqual(calls, [item2])
        items = edition["sections"][0]["items"]
        self.assertEqual([it["canonical_url"] for it in items], [item2])
        self.assertEqual(edition["stats"]["articles_filtered"], 1)
        self.assertEqual(edition["stats"]["articles_total"], 1)
        reserve = storage.load_user_reserve("skipcache")
        self.assertEqual(
            [it["canonical_url"] for it in reserve.get("world", [])],
            [item3],
        )

    def test_multi_wave_backfill_shares_budget_and_preserves_reserve(self):
        feed_url = "https://waves.example/rss"
        urls = [f"https://news.example/wave-{i}" for i in range(1, 7)]
        statuses = {
            urls[0]: "paywalled",
            urls[1]: "blocked",
            urls[2]: "degraded",
            urls[3]: "ok",
            urls[4]: "ok",
            urls[5]: "ok",
        }
        xml = rss_xml([
            (f"Item {i}", url, recent(float(i)), f"wave summary {i} long enough for the test")
            for i, url in enumerate(urls, 1)
        ])
        storage.save_user_settings("waves", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 2, "feeds": [
                {"name": "Wire", "url": feed_url, "max_age_hours": 48}]},
        ]})
        calls = []

        def fake_extract(url, feed_summary=""):
            calls.append(url)
            return article_result(
                url, feed_summary, status=statuses[url], extractor="fake"
            )

        with self.config_patch(FETCH_EXTRACT_BUDGET_ITEMS=5, FETCH_EXTRACT_BUDGET_SECONDS=5.0), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(fake_extract):
            edition = nf.refresh_user("waves")

        self.assertEqual(calls, urls[:5])
        items = edition["sections"][0]["items"]
        self.assertEqual(
            [it["canonical_url"] for it in items],
            [urls[3], urls[4]],
        )
        self.assertTrue(all(it["sidecar"]["status"] == "ok" for it in items))
        self.assertEqual(edition["stats"]["articles_total"], 2)
        self.assertEqual(edition["stats"]["articles_fulltext_ok"], 2)
        self.assertEqual(edition["stats"]["articles_pending"], 0)
        self.assertEqual(edition["stats"]["articles_filtered"], 3)
        # Excluded sidecars are still cached for future refreshes.
        for url, expected in ((urls[0], "paywalled"), (urls[1], "blocked"), (urls[2], "degraded")):
            sc = storage.read_article_sidecar(storage.article_sidecar_id(url)) or {}
            self.assertEqual(sc["provenance"]["status"], expected)
        reserve = storage.load_user_reserve("waves")
        self.assertEqual(
            [it["canonical_url"] for it in reserve.get("world", [])],
            [urls[5]],
        )

    def test_all_filtered_news_section_is_dropped(self):
        feed_url = "https://drop.example/rss"
        url = "https://news.example/only-paywalled"
        xml = rss_xml([
            ("Only story", url, recent(1), "only summary long enough for the test"),
        ])
        storage.save_user_settings("dropsec", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 2, "feeds": [
                {"name": "Wire", "url": feed_url, "max_age_hours": 48}]},
        ]})
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(
                    lambda u, s="": article_result(u, s, status="paywalled")
                ):
            edition = nf.refresh_user("dropsec")
        self.assertEqual(edition["sections"], [])
        self.assertIsNone(edition["lead_story"])
        self.assertEqual(edition["stats"]["articles_filtered"], 1)

    def test_require_full_text_false_keeps_degraded_items(self):
        feed_url = "https://degraded.example/rss"
        u_deg = "https://news.example/deg-keep"
        u_pay = "https://news.example/pay-drop"
        u_ok = "https://news.example/ok-keep"
        xml = rss_xml([
            ("Degraded", u_deg, recent(1), "degraded summary long enough for test"),
            ("Paywalled", u_pay, recent(2), "paywalled summary long enough for test"),
            ("Full", u_ok, recent(3), "full summary long enough for test"),
        ])
        storage.save_user_settings("degraded_user", {
            "require_full_text": False,
            "hide_unreadable_articles": True,
            "sections": [
                {"id": "world", "title": "World", "kind": "news", "cap": 3, "feeds": [
                    {"name": "Wire", "url": feed_url, "max_age_hours": 48}]},
            ],
        })
        status_by_url = {u_deg: "degraded", u_pay: "paywalled", u_ok: "ok"}

        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(
                    lambda u, s="": article_result(
                        u, s, status=status_by_url[u]
                    )
                ):
            edition = nf.refresh_user("degraded_user")
        items = edition["sections"][0]["items"]
        self.assertEqual(
            {it["canonical_url"] for it in items}, {u_deg, u_ok}
        )
        self.assertEqual(edition["stats"]["articles_degraded"], 1)
        self.assertEqual(edition["stats"]["articles_filtered"], 1)

    def test_budget_zero_keeps_and_enqueues_pending_items(self):
        feed_url = "https://zero.example/rss"
        urls = ["https://news.example/zero1", "https://news.example/zero2"]
        xml = rss_xml([
            ("Zero one", urls[0], recent(1), "zero summary one long enough for test"),
            ("Zero two", urls[1], recent(2), "zero summary two long enough for test"),
        ])
        storage.save_user_settings("zerobudget", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 2, "feeds": [
                {"name": "Wire", "url": feed_url, "max_age_hours": 48}]},
        ]})
        calls = []

        def fake_extract(url, feed_summary=""):
            calls.append(url)
            return article_result(url, feed_summary)

        with self.config_patch(FETCH_EXTRACT_BUDGET_ITEMS=0), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(fake_extract):
            edition = nf.refresh_user("zerobudget")
        self.assertEqual(calls, [])
        items = edition["sections"][0]["items"]
        self.assertEqual(len(items), 2)
        self.assertTrue(all(it["sidecar"]["status"] == "pending" for it in items))
        tasks = storage.list_tasks("pending")
        self.assertEqual(
            {t["payload"]["url"] for t in tasks}, set(urls)
        )
        self.assertEqual(edition["stats"]["articles_pending"], 2)


class PodcastTest(NewsFetchCase):
    def test_compute_stats_excludes_reader_false_articles_from_pending(self):
        section = {
            "id": "tech",
            "kind": "news",
            "items": [
                {"kind": "article", "reader": False, "canonical_url": "https://github.com/x"},
                {"kind": "article", "reader": True, "sidecar": {"status": "ok"}},
                {"kind": "article", "reader": True, "sidecar": {"status": "pending"}},
            ],
        }
        stats = nf._compute_stats([section], [])
        self.assertEqual(stats["articles_total"], 3)
        self.assertEqual(stats["articles_fulltext_ok"], 1)
        self.assertEqual(stats["articles_pending"], 1)

    def test_compute_stats_podcasts_pending_only_for_configured_asr(self):
        def section(status, **extra):
            sidecar = {"type": "podcast", "id": "x", "status": status}
            sidecar.update(extra)
            return {
                "id": "podcasts",
                "kind": "podcasts",
                "items": [{"kind": "podcast", "sidecar": sidecar}],
            }

        for status, extra in (
            ("pending", {"asr_configured": False}),
            ("error", {"asr_configured": False}),
            ("missing_audio", {}),
            ("too_large", {}),
            ("unconfigured", {"asr_configured": False}),
            ("failed", {"asr_configured": False}),
        ):
            stats = nf._compute_stats([section(status, **extra)], [])
            self.assertEqual(stats["podcasts_pending"], 0, status)
            self.assertEqual(stats["podcasts_total"], 1)
        stats = nf._compute_stats(
            [section("pending", asr_configured=True), section("error")], []
        )
        self.assertEqual(stats["podcasts_pending"], 2)

    def test_podcast_section_dedupe_interleave_and_stats(self):
        feed_url = "https://news.example/rss"
        xml = rss_xml([("Story", "https://news.example/story", recent(1), "story summary long enough for the test")])
        storage.save_user_settings("grace", {
            "abs_url": "http://abs.local",
            "sections": [{"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "Wire", "url": feed_url, "max_age_hours": 48}]}],
        })
        sid1 = hashlib.sha256(b"show-a-ep1").hexdigest()
        sid2 = hashlib.sha256(b"show-a-ep2").hexdigest()
        sid3 = hashlib.sha256(b"show-b-ep1").hexdigest()
        cards = [
            {"id": "pod_a1", "kind": "podcast", "source": "Show A", "title": "A1",
             "canonical_url": "https://abs.example/item/x?episode=a1",
             "abs": {"episode_id": "a1"},
             "sidecar": {"type": "podcast", "id": sid1, "status": "ok"}},
            {"id": "pod_a2", "kind": "podcast", "source": "Show A", "title": "A2",
             "canonical_url": "https://abs.example/item/x?episode=a2",
             "abs": {"episode_id": "a2"},
             "sidecar": {"type": "podcast", "id": sid2, "status": "pending"}},
            {"id": "pod_b1", "kind": "podcast", "source": "Show B", "title": "B1",
             "canonical_url": "https://abs.example/item/x?episode=b1",
             "abs": {"episode_id": "b1"},
             "sidecar": {"type": "podcast", "id": sid3, "status": "ok"}},
            {"id": "pod_b1", "kind": "podcast", "source": "Show B", "title": "B1 dup",
             "canonical_url": "https://abs.example/item/x?episode=b1",
             "abs": {"episode_id": "b1"},
             "sidecar": {"type": "podcast", "id": sid3, "status": "ok"}},
        ]
        calls = {}

        def discover(user_id, settings, token, budget=None):
            calls["args"] = (user_id, settings, token, budget)
            return cards

        fake_podcast = types.SimpleNamespace(discover_user_podcasts=discover)
        with self.config_patch(FETCH_ASR_BUDGET_EPISODES=2), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(lambda url, s="": article_result(url, s)), \
                mock.patch.object(auth, "resolve_user_abs_token", return_value="abs-token"), \
                mock.patch.dict(sys.modules, {"podcast_ingest": fake_podcast}), \
                contextlib.redirect_stdout(io.StringIO()):
            edition = nf.refresh_user("grace")

        self.assertEqual(calls["args"][0], "grace")
        self.assertEqual(calls["args"][2], "abs-token")
        self.assertEqual(calls["args"][3], 2)
        self.assertEqual(edition["sections"][-1]["id"], "podcasts")
        podcast_sec = edition["sections"][-1]
        self.assertEqual(podcast_sec["kind"], "podcasts")
        self.assertEqual([it["id"] for it in podcast_sec["items"]], ["pod_a1", "pod_b1", "pod_a2"])
        self.assertEqual(edition["stats"]["podcasts_total"], 3)
        self.assertEqual(edition["stats"]["podcasts_transcribed"], 2)
        self.assertEqual(edition["stats"]["podcasts_pending"], 1)
        self.assertEqual(edition["stats"]["articles_total"], 1)
        state = storage.load_user_state("grace")
        self.assertIn("last_fetch", state)

    def test_podcast_failure_isolation_and_missing_module(self):
        feed_url = "https://news.example/rss"
        xml = rss_xml([("Story", "https://news.example/story", recent(1), "story summary long enough for the test")])
        storage.save_user_settings("heidi", {
            "abs_url": "http://abs.local",
            "sections": [{"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "Wire", "url": feed_url, "max_age_hours": 48}]}],
        })
        fake_podcast = types.SimpleNamespace(
            discover_user_podcasts=lambda *a, **k: (_ for _ in ()).throw(ConnectionError("ABS down"))
        )
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(lambda url, s="": article_result(url, s)), \
                mock.patch.object(auth, "resolve_user_abs_token", return_value="tok"), \
                mock.patch.dict(sys.modules, {"podcast_ingest": fake_podcast}):
            edition = nf.refresh_user("heidi")
        self.assertEqual([s["id"] for s in edition["sections"]], ["world"])
        self.assertEqual(len(edition["feed_errors"]), 1)
        self.assertEqual(edition["feed_errors"][0]["feed_url"], "http://abs.local")
        self.assertIn("ABS down", edition["feed_errors"][0]["error"])
        self.assertEqual(edition["stats"]["articles_fulltext_ok"], 1)

        storage.save_user_settings("ivan", {
            "abs_url": "http://abs.local",
            "sections": [{"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "Wire", "url": feed_url, "max_age_hours": 48}]}],
        })
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(lambda url, s="": article_result(url, s)), \
                mock.patch.object(auth, "resolve_user_abs_token", return_value="tok"), \
                mock.patch.dict(sys.modules, {"podcast_ingest": None}):
            edition2 = nf.refresh_user("ivan")
        self.assertEqual(edition2["schema_version"], 2)
        self.assertTrue(edition2["feed_errors"])
        self.assertIn("podcast_ingest", edition2["feed_errors"][0]["error"])

    def test_no_token_skips_podcast_discovery(self):
        feed_url = "https://news.example/rss"
        xml = rss_xml([("Story", "https://news.example/story", recent(1), "story summary long enough for the test")])
        storage.save_user_settings("judy", {
            "abs_url": "http://abs.local",
            "sections": [{"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "Wire", "url": feed_url, "max_age_hours": 48}]}],
        })
        called = []
        fake_podcast = types.SimpleNamespace(
            discover_user_podcasts=lambda *a, **k: called.append(True) or []
        )
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(lambda url, s="": article_result(url, s)), \
                mock.patch.object(auth, "resolve_user_abs_token", return_value=None), \
                mock.patch.dict(sys.modules, {"podcast_ingest": fake_podcast}):
            edition = nf.refresh_user("judy")
        self.assertEqual(called, [])
        self.assertEqual(edition["feed_errors"], [])


class ResilienceTest(NewsFetchCase):
    def test_malformed_settings_fall_back_to_default_template(self):
        user_dir = storage.user_dir("mallory")
        user_dir.mkdir(parents=True, exist_ok=True)
        storage.user_settings_path("mallory").write_text('{"sections": [{"nope": 1}]}', "utf-8")
        empty_feed = b"<rss><channel></channel></rss>"
        calls = []

        def fake_fetch(url, timeout=25):
            calls.append(url)
            return empty_feed

        with self.config_patch(FETCH_EXTRACT_BUDGET_ITEMS=0), \
                mock.patch.object(nf, "fetch", side_effect=fake_fetch):
            edition = nf.refresh_user("mallory")

        self.assertEqual(edition["schema_version"], 2)
        self.assertEqual(edition["user_id"], "mallory")
        self.assertEqual(edition["sections"], [])
        self.assertEqual(edition["stats"]["articles_total"], 0)
        self.assertTrue(calls)
        self.assertGreaterEqual(len(calls), 5)

    def test_cli_main_without_users_is_a_noop(self):
        with contextlib.redirect_stdout(io.StringIO()):
            rc = nf.main([])
        self.assertEqual(rc, 0)
        self.assertFalse((config.NEWS_DIR / "edition.json").exists())

    def test_cli_main_user_flag_writes_user_edition(self):
        feed_url = "https://ok.example/rss"
        xml = rss_xml([("User story", "https://news.example/u", recent(1), "user summary long enough for the test")])
        storage.save_user_settings("nina", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "Wire", "url": feed_url, "max_age_hours": 48}]},
        ]})
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(lambda url, s="": article_result(url, s)), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = nf.main(["--user", "nina"])
        self.assertEqual(rc, 0)
        ed = storage.load_user_edition("nina") or {}
        self.assertEqual(ed["schema_version"], 2)
        self.assertEqual(ed["sections"][0]["items"][0]["title"], "User story")


class BatchOneFetchTests(NewsFetchCase):
    def test_edition_uses_user_timezone_and_curated_items_are_article_shaped(self):
        from zoneinfo import ZoneInfo

        world_url = "https://world.example/rss"
        watch_url = "https://watch.example/rss"
        world_xml = rss_xml([
            ("World story", "https://news.example/world", recent(1), "world summary long enough for the test")
        ])
        watch_xml = rss_xml([
            ("Watch story", "https://news.example/watch", recent(1), "watch summary long enough for the test")
        ])
        storage.save_user_settings("tzoe", {
            "timezone": "Australia/Brisbane",
            "sections": [
                {"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                    {"name": "World", "url": world_url, "max_age_hours": 48}]},
                {"id": "watch", "title": "Watch & Listen", "kind": "curated", "cap": 5, "feeds": [
                    {"name": "Watch", "url": watch_url, "max_age_hours": 48}]},
            ],
        })
        feed_map = {world_url: world_xml, watch_url: watch_xml}
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher(feed_map)), \
                self.fake_extractor(lambda url, s="": article_result(url, s)):
            edition = nf.refresh_user("tzoe")

        utc = datetime.strptime(edition["generated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        local = utc.astimezone(ZoneInfo("Australia/Brisbane"))
        self.assertEqual(edition["generated_human"], local.strftime("%A %d %B %Y, %H:%M"))
        self.assertEqual(edition["masthead_date"], local.strftime("%A, %d %B %Y").upper())
        self.assertTrue(edition["generated"].endswith("+10:00"))

        curated = edition["curated"]
        self.assertEqual(curated["title"], "Watch & Listen")
        self.assertEqual(len(curated["items"]), 1)
        item = curated["items"][0]
        self.assertEqual(item["kind"], "article")
        self.assertEqual(item["canonical_url"], "https://news.example/watch")
        self.assertNotIn("link", item)
        self.assertEqual(item["sidecar"]["type"], "article")
        self.assertEqual(item["sidecar"]["status"], "ok")

    def test_configured_podcasts_section_order_and_cap(self):
        world_url = "https://world.example/rss"
        tech_url = "https://tech.example/rss"
        world_xml = rss_xml([
            ("World story", "https://news.example/world2", recent(1), "world summary long enough for the test")
        ])
        tech_xml = rss_xml([
            ("Tech story", "https://news.example/tech2", recent(1), "tech summary long enough for the test")
        ])
        storage.save_user_settings("podcap", {
            "abs_url": "http://abs.local",
            "sections": [
                {"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                    {"name": "World", "url": world_url, "max_age_hours": 48}]},
                {"id": "podcasts", "title": "Podcasts", "kind": "podcast", "cap": 1, "feeds": []},
                {"id": "tech", "title": "Tech", "kind": "news", "cap": 5, "feeds": [
                    {"name": "Tech", "url": tech_url, "max_age_hours": 48}]},
            ],
        })
        cards = [
            {"id": "pod_1", "kind": "podcast", "source": "A", "title": "One",
             "canonical_url": "https://abs.example/item/x?episode=1",
             "sidecar": {"type": "podcast", "id": "a" * 64, "status": "ok"}},
            {"id": "pod_2", "kind": "podcast", "source": "A", "title": "Two",
             "canonical_url": "https://abs.example/item/x?episode=2",
             "sidecar": {"type": "podcast", "id": "b" * 64, "status": "ok"}},
        ]
        fake_podcast = types.SimpleNamespace(discover_user_podcasts=lambda *a, **k: cards)
        feed_map = {world_url: world_xml, tech_url: tech_xml}
        with self.config_patch(FETCH_ASR_BUDGET_EPISODES=0), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher(feed_map)), \
                self.fake_extractor(lambda url, s="": article_result(url, s)), \
                mock.patch.object(auth, "resolve_user_abs_token", return_value="tok"), \
                mock.patch.dict(sys.modules, {"podcast_ingest": fake_podcast}):
            edition = nf.refresh_user("podcap")
        self.assertEqual([s["id"] for s in edition["sections"]], ["world", "podcasts", "tech"])
        pod_sec = [s for s in edition["sections"] if s["id"] == "podcasts"][0]
        self.assertEqual(pod_sec["title"], "Podcasts")
        self.assertEqual(len(pod_sec["items"]), 1)
        self.assertEqual(pod_sec["kind"], "podcasts")

    def test_structured_podcast_discovery_errors_are_recorded(self):
        feed_url = "https://news.example/rss"
        xml = rss_xml([("Story", "https://news.example/story2", recent(1), "story summary long enough for the test")])
        storage.save_user_settings("abserr", {
            "abs_url": "http://abs.local",
            "sections": [{"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "Wire", "url": feed_url, "max_age_hours": 48}]}],
        })

        class Result(list):
            pass

        result = Result()
        result.errors = [{
            "feed_url": "http://abs.local",
            "error": "libraries: Audiobookshelf HTTP 500",
            "source": "audiobookshelf",
        }]
        fake_podcast = types.SimpleNamespace(discover_user_podcasts=lambda *a, **k: result)
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(lambda url, s="": article_result(url, s)), \
                mock.patch.object(auth, "resolve_user_abs_token", return_value="tok"), \
                mock.patch.dict(sys.modules, {"podcast_ingest": fake_podcast}):
            edition = nf.refresh_user("abserr")
        self.assertEqual(len(edition["feed_errors"]), 1)
        err = edition["feed_errors"][0]
        self.assertEqual(err["feed_url"], "http://abs.local")
        self.assertEqual(err["source"], "audiobookshelf")
        self.assertIn("HTTP 500", err["error"])
        self.assertEqual(edition["stats"]["feeds_failed"], 1)


class ArchiveFlowTests(NewsFetchCase):
    def test_archives_all_fetched_items_from_enabled_feeds_and_seeds_edition(self):
        feed_url = "https://archive.example/rss"
        disabled_url = "https://noarchive.example/rss"
        xml = rss_xml([
            ("Keep one", "https://news.example/keep-1", recent(1), "summary one long enough for the test"),
            ("Keep two", "https://news.example/keep-2", recent(2), "summary two long enough for the test"),
            ("Keep three", "https://news.example/keep-3", recent(3), "summary three long enough for the test"),
        ])
        disabled_xml = rss_xml([
            ("No archive", "https://news.example/no-archive", recent(1), "summary no archive long enough for the test"),
        ])
        storage.save_user_settings("alice", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 1, "feeds": [
                {"name": "Keep", "url": feed_url, "max_age_hours": 48, "archive": True},
                {"name": "No archive", "url": disabled_url, "max_age_hours": 48, "archive": False},
            ]},
        ]})
        fetcher = FakeFeedFetcher({feed_url: xml, disabled_url: disabled_xml})
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=fetcher), \
                self.fake_extractor(lambda url, s="": article_result(url, s)):
            edition = nf.refresh_user("alice")
        # Only the cap-sized edition makes it into the section...
        self.assertEqual(len(edition["sections"][0]["items"]), 1)
        # ...but every reader article from the archive-enabled feed is archived.
        archive = storage.load_user_archive("alice")
        self.assertEqual(len(archive), 3)
        archived_urls = {entry["url"] for entry in archive.values()}
        self.assertIn("https://news.example/keep-1", archived_urls)
        self.assertIn("https://news.example/keep-2", archived_urls)
        self.assertIn("https://news.example/keep-3", archived_urls)
        self.assertNotIn("https://news.example/no-archive", archived_urls)
        for entry in archive.values():
            self.assertEqual(entry["feed_url"], feed_url)
            self.assertEqual(entry["source"], "Keep")
            self.assertTrue(entry["published_at"])

        # A later refresh seeds an older edition entry that predates archiving.
        old_url = "https://news.example/from-old-edition"
        old_sid = storage.article_sidecar_id(old_url)
        storage.write_article_sidecar(old_sid, article_result(old_url))
        old_edition = {
            "sections": [{"id": "world", "kind": "news", "items": [{
                "kind": "article", "title": "Old story", "source": "Keep",
                "source_feed_url": feed_url, "canonical_url": old_url,
                "reader": True, "sidecar": {"type": "article", "id": old_sid, "status": "ok"},
            }]}],
            "curated": {"title": "Watch & Listen", "items": []},
        }
        storage.save_user_edition("alice", old_edition)
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({
                    feed_url: xml, disabled_url: disabled_xml})), \
                self.fake_extractor(lambda url, s="": article_result(url, s)):
            nf.refresh_user("alice")
        self.assertIn(old_sid, storage.load_user_archive("alice"))

    def test_archive_disabled_feed_does_not_archive_old_or_new_items(self):
        feed_url = "https://noarchive.example/rss"
        old_url = "https://news.example/old-disabled"
        old_sid = storage.article_sidecar_id(old_url)
        storage.write_article_sidecar(old_sid, article_result(old_url))
        storage.save_user_edition("alice", {
            "sections": [{"id": "world", "kind": "news", "items": [{
                "kind": "article", "title": "Old disabled", "source": "No archive",
                "source_feed_url": feed_url, "canonical_url": old_url, "reader": True,
                "sidecar": {"type": "article", "id": old_sid, "status": "ok"},
            }]}],
            "curated": {"title": "Watch & Listen", "items": []},
        })
        storage.save_user_settings("alice", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 5, "feeds": [
                {"name": "No archive", "url": feed_url, "max_age_hours": 48, "archive": False},
            ]},
        ]})
        xml = rss_xml([
            ("Fresh disabled", "https://news.example/fresh-disabled", recent(1),
             "summary for disabled feed long enough for the test"),
        ])
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=FakeFeedFetcher({feed_url: xml})), \
                self.fake_extractor(lambda url, s="": article_result(url, s)):
            nf.refresh_user("alice")
        self.assertEqual(storage.load_user_archive("alice"), {})

    def test_pruning_preserves_archived_and_saved_sidecars(self):
        self.write_users("alice")
        storage.save_user_settings("alice", {"sections": [
            {"id": "world", "title": "World", "kind": "news", "cap": 1, "feeds": [
                {"name": "Keep", "url": "https://archive.example/rss", "max_age_hours": 48},
            ]},
        ]})
        old_ts = time.time() - 90 * 86400
        ids = {}
        for label in ("archived", "saved", "plain"):
            url = f"https://news.example/{label}"
            sid = storage.article_sidecar_id(url)
            storage.write_article_sidecar(sid, article_result(url))
            path = storage.article_sidecar_path(sid)
            os.utime(path, (old_ts, old_ts))
            ids[label] = (sid, path)
        storage.merge_user_archive("alice", {ids["archived"][0]: {"url": "https://news.example/archived"}})
        storage.set_user_saved("alice", ids["saved"][0], {"url": "https://news.example/saved"}, saved=True)
        fetcher = FakeFeedFetcher({"https://archive.example/rss": rss_xml([
            ("Archive reload", "https://news.example/keep-1", recent(1), "summary long enough for the test"),
        ])})
        with self.config_patch(), \
                mock.patch.object(nf, "fetch", side_effect=fetcher), \
                self.fake_extractor(lambda url, s="": article_result(url, s)):
            nf.refresh_all_users()
        self.assertTrue(ids["archived"][1].is_file())
        self.assertTrue(ids["saved"][1].is_file())
        self.assertFalse(ids["plain"][1].is_file())


if __name__ == "__main__":
    unittest.main()

