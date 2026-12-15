"""Offline unit tests for the multi-tier article extractor."""

from __future__ import annotations

import http.server
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from unittest import mock

import config
import extractor
import security
import storage

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "extractor"
STORY_URL = "https://example.com/news/story-123"


def fixture(name: str) -> str:
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


class FakeResult:
    def __init__(
        self,
        body: str | bytes,
        *,
        status: int = 200,
        url: str = "",
        content_type: str = "text/html; charset=utf-8",
    ):
        self.body = body.encode("utf-8") if isinstance(body, str) else body
        self.status = status
        self.url = url
        self.content_type = content_type
        self.headers = {"Content-Type": content_type}

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class FakeFetcher:
    def __init__(self, response):
        self.response = response
        self.calls: list[tuple] = []

    def __call__(self, url, timeout=None, max_bytes=None):
        self.calls.append((url, timeout, max_bytes))
        if isinstance(self.response, BaseException):
            raise self.response
        if callable(self.response):
            return self.response(url, timeout=timeout, max_bytes=max_bytes)
        return self.response


class FakeRobots:
    def __init__(self, allowed: bool):
        self.allowed = allowed

    def can_fetch(self, url: str) -> bool:
        return self.allowed


class TestBase(unittest.TestCase):
    def setUp(self):
        self._old_env_news_dir = os.environ.get("NEWS_DIR")
        self._old_config_news_dir = config.NEWS_DIR
        self._tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-extractor-test-")
        os.environ["NEWS_DIR"] = self._tmp.name
        config.NEWS_DIR = Path(self._tmp.name)
        self._saved_config: dict[str, object] = {}
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if self._old_env_news_dir is None:
            os.environ.pop("NEWS_DIR", None)
        else:
            os.environ["NEWS_DIR"] = self._old_env_news_dir
        config.NEWS_DIR = self._old_config_news_dir
        for name, value in self._saved_config.items():
            setattr(config, name, value)
        self._tmp.cleanup()

    def set_config(self, name: str, value) -> None:
        if name not in self._saved_config:
            self._saved_config[name] = getattr(config, name)
        setattr(config, name, value)


class DocumentScannerEntitiesTest(unittest.TestCase):
    def test_document_scanner_preserves_html_entities(self):
        parser = extractor._DocumentScanner()
        parser.feed(
            "<html><head><title>Tom &amp; Jerry</title></head>"
            "<body><h1>AT&amp;T&#39;s Plan</h1>"
            '<script type="application/ld+json">{"x":"&amp;"}</script>'
            "</body></html>"
        )
        parser.close()
        self.assertEqual("".join(parser.title_parts), "Tom & Jerry")
        self.assertEqual("".join(parser.h1_parts), "AT&T's Plan")
        self.assertEqual(parser.blocks, ['{"x":"&amp;"}'])


class JsonLdExtraction(TestBase):
    def test_jsonld_sidecar_provenance(self):
        url = f"{STORY_URL}?utm_source=feed#top"
        feed = "Original RSS summary with <b>markup</b> preserved."
        fetcher = FakeFetcher(
            FakeResult(fixture("jsonld_article.html"), url=STORY_URL)
        )
        sidecar = extractor.extract_article(url, feed, fetcher=fetcher)

        self.assertEqual(sidecar["schema_version"], 1)
        self.assertEqual(sidecar["id"], storage.article_sidecar_id(url))
        self.assertEqual(sidecar["canonical_url"], storage.canonicalize_url(url))
        self.assertNotIn("utm_source", sidecar["canonical_url"])
        self.assertNotIn("#", sidecar["canonical_url"])
        self.assertEqual(sidecar["final_url"], STORY_URL)
        self.assertEqual(sidecar["title"], "JSON-LD Headline & Signal")
        self.assertEqual(sidecar["byline"], "J. Structured")
        self.assertEqual(sidecar["feed_summary"], feed)
        self.assertIn("first JSON-LD body paragraph", sidecar["body_text"])
        self.assertIn("\n\n", sidecar["body_text"])
        self.assertIn("<p>", sidecar["body_html"])
        self.assertNotIn("jsonld-script-should-be-dropped", sidecar["body_html"])
        self.assertNotIn("<script", sidecar["body_html"].lower())

        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "ok")
        self.assertEqual(prov["extractor"], "jsonld")
        self.assertEqual(prov["fallback_chain_tried"], ["jsonld"])
        self.assertEqual(prov["http_status"], 200)
        self.assertEqual(prov["content_type"], "text/html; charset=utf-8")
        self.assertTrue(str(prov["fetched_at"]).endswith("Z"))
        self.assertEqual(prov["word_count"], len(sidecar["body_text"].split()))
        self.assertEqual(prov["char_count"], len(sidecar["body_text"]))
        self.assertFalse(prov["paywall_detected"])
        self.assertTrue(prov["robots_allowed"])
        self.assertEqual(prov["attempts"], 1)
        self.assertIsNone(prov["next_retry_at"])
        self.assertIsNone(prov["last_error"])
        self.assertEqual(len(fetcher.calls), 1)
        self.assertEqual(fetcher.calls[0][0], url)


class TruncatedJsonLdTest(TestBase):
    def _jsonld_page(self, obj: dict, body_html: str = "") -> str:
        import json

        return (
            "<!doctype html><html><head>"
            "<title>Truncated preview</title>"
            '<script type="application/ld+json">'
            + json.dumps(obj)
            + "</script></head><body>"
            + body_html
            + "</body></html>"
        )

    def test_looks_truncated_jsonld_suffixes_and_punctuation(self):
        obj = {"@type": "NewsArticle"}
        for body in (
            "This preview simply stops...",
            "This preview simply stops\u2026",
            "This preview simply stops [...]",
            "This preview simply stops (more)",
            "This preview lacks terminal punctuation",
        ):
            self.assertTrue(extractor._looks_truncated_jsonld(obj, body), body)
        self.assertFalse(
            extractor._looks_truncated_jsonld(obj, "A complete sentence.")
        )

    def test_liveblog_type_short_body_is_truncated_but_long_is_not(self):
        short_body = ("update " * 180) + "end."
        long_body = ("update " * 420) + "end."
        self.assertTrue(
            extractor._looks_truncated_jsonld(
                {"@type": "LiveBlogPosting"}, short_body
            )
        )
        self.assertFalse(
            extractor._looks_truncated_jsonld(
                {"@type": ["NewsArticle", "LiveBlogPosting"]}, long_body
            )
        )

    def test_liveblog_update_headlines_and_bodies_are_assembled(self):
        import json

        obj = {
            "@context": "https://schema.org",
            "@type": "LiveBlogPosting",
            "headline": "Live updates",
            "author": {"@type": "Person", "name": "L. Blogger"},
            "articleBody": "Very short live stub.",
            "liveBlogUpdate": [
                {
                    "headline": "First update",
                    "articleBody": "The first update body has enough detail to survive.",
                },
                {
                    "headline": "Second update",
                    "articleBody": "The second update body continues the live coverage.",
                },
            ],
        }
        html_text = (
            '<html><head><script type="application/ld+json">'
            + json.dumps(obj)
            + "</script></head><body></body></html>"
        )
        result = extractor._extract_jsonld(html_text)
        self.assertIsNotNone(result)
        self.assertEqual(result["title"], "Live updates")
        self.assertEqual(result["byline"], "L. Blogger")
        self.assertIn("First update", result["body_text"])
        self.assertIn("first update body", result["body_text"])
        self.assertIn("Second update", result["body_text"])
        self.assertIn("second update body", result["body_text"])
        self.assertNotIn("Very short live stub", result["body_text"])

    def test_truncated_jsonld_falls_through_to_full_readability_body(self):
        preview = ("Truncated preview sentence with words. " * 25).strip()
        preview = preview[: -1] + "..."
        obj = {
            "@context": "https://schema.org",
            "@type": "NewsArticle",
            "headline": "Guardian style preview",
            "articleBody": preview,
        }
        html_text = self._jsonld_page(
            obj, fixture("readability_article.html").split("<body>", 1)[1]
        )
        fetcher = FakeFetcher(FakeResult(html_text, url=STORY_URL))
        sidecar = extractor.extract_article(
            STORY_URL, "RSS summary for truncated JSON-LD.", fetcher=fetcher
        )
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "ok", sidecar)
        self.assertEqual(prov["extractor"], "readability_stdlib")
        self.assertEqual(prov["fallback_chain_tried"], ["jsonld", "readability_stdlib"])
        self.assertIn("late-night bus network", sidecar["body_text"])
        self.assertNotIn("Truncated preview sentence", sidecar["body_text"])

    def test_truncated_jsonld_remains_fallback_when_later_tiers_fail(self):
        preview = ("JSON-LD truncated fallback body sentence here. " * 22).strip()
        preview = preview[: -1] + "..."
        obj = {
            "@context": "https://schema.org",
            "@type": "NewsArticle",
            "headline": "Fallback preview",
            "articleBody": preview,
        }
        html_text = self._jsonld_page(obj, "<main><p>Too tiny.</p></main>")
        fetcher = FakeFetcher(FakeResult(html_text, url=STORY_URL))
        sidecar = extractor.extract_article(
            STORY_URL, "RSS fallback summary.", fetcher=fetcher
        )
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "ok", sidecar)
        self.assertEqual(prov["extractor"], "jsonld")
        self.assertIn("JSON-LD truncated fallback", sidecar["body_text"])
        self.assertIn("readability_stdlib", prov["fallback_chain_tried"])


class ReadabilityExtraction(TestBase):
    def test_readability_strips_chrome_and_resolves_links(self):
        fetch_url = STORY_URL
        fetcher = FakeFetcher(
            FakeResult(
                fixture("readability_article.html"),
                url=fetch_url,
            )
        )
        sidecar = extractor.extract_article(
            fetch_url,
            "RSS summary for readability article.",
            fetcher=fetcher,
        )
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "ok", sidecar)
        self.assertEqual(prov["extractor"], "readability_stdlib")
        self.assertEqual(prov["fallback_chain_tried"], ["jsonld", "readability_stdlib"])
        self.assertEqual(sidecar["title"], "Readability headline")
        self.assertEqual(sidecar["byline"], "R. Scorer")
        body_text = sidecar["body_text"]
        self.assertIn("late-night bus network", body_text)
        self.assertIn("What changed", body_text)
        self.assertIn("twenty minutes", body_text)
        self.assertIn("We want every shift worker", body_text)
        for junk in (
            "Sign up for our daily newsletter",
            "Sponsored link one",
            "Related: other transit stories",
            "Copyright Example News",
            "Live updates",
        ):
            self.assertNotIn(junk, body_text)
            self.assertNotIn(junk, sidecar["body_html"])
        body_html = sidecar["body_html"]
        self.assertIn("<h2>What changed</h2>", body_html)
        self.assertIn("<blockquote>", body_html)
        self.assertIn("<figcaption>The revised night network map</figcaption>", body_html)
        self.assertIn(
            'href="https://example.com/reports/transit-plan"', body_html
        )
        self.assertIn('src="https://example.com/images/bus-map.jpg"', body_html)
        self.assertNotIn("<script", body_html.lower())
        self.assertNotIn("inline-script-should-be-dropped", body_html)
        self.assertGreaterEqual(prov["word_count"], config.ARTICLE_MIN_WORDS)


class PaywallHandling(TestBase):
    def test_dom_paywall_marker_with_short_text_degrades(self):
        feed = "RSS lede survives the paywall."
        html_text = fixture("paywall_dom.html")
        self.assertTrue(extractor._has_paywall_marker(html_text))

        fetcher = FakeFetcher(FakeResult(html_text, url=STORY_URL))
        sidecar = extractor.extract_article(STORY_URL, feed, fetcher=fetcher)
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "paywalled")
        self.assertTrue(prov["paywall_detected"])
        self.assertEqual(prov["extractor"], "rss_summary")
        self.assertIn("rss_summary", prov["fallback_chain_tried"])
        self.assertEqual(sidecar["feed_summary"], feed)
        self.assertEqual(sidecar["body_text"], feed)
        self.assertIn("<p>RSS lede survives the paywall.</p>", sidecar["body_html"])
        self.assertIsNone(prov["next_retry_at"])

    def test_jsonld_not_free_marks_paywall(self):
        feed = "Summary for locked dispatch."
        fetcher = FakeFetcher(FakeResult(fixture("paywall_jsonld.html"), url=STORY_URL))
        sidecar = extractor.extract_article(STORY_URL, feed, fetcher=fetcher)
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "paywalled", sidecar)
        self.assertTrue(prov["paywall_detected"])
        self.assertEqual(prov["extractor"], "rss_summary")
        self.assertIn("rss_summary", prov["fallback_chain_tried"])
        self.assertEqual(sidecar["feed_summary"], feed)
        self.assertEqual(sidecar["body_text"], feed)
        self.assertEqual(sidecar["title"], "Members-only dispatch")
        self.assertEqual(sidecar["byline"], "M. Member")

    def test_http_paywall_and_block_statuses(self):
        cases = [
            (402, "paywalled", True),
            (403, "paywalled", True),
            (401, "blocked", False),
            (451, "blocked", False),
        ]
        for status, expected_status, expected_paywall in cases:
            with self.subTest(status=status):
                feed = f"Feed summary for {status}."
                fetcher = FakeFetcher(FakeResult("", status=status, url=STORY_URL))
                sidecar = extractor.extract_article(STORY_URL, feed, fetcher=fetcher)
                prov = sidecar["provenance"]
                self.assertEqual(prov["status"], expected_status)
                self.assertEqual(prov["http_status"], status)
                self.assertEqual(prov["paywall_detected"], expected_paywall)
                self.assertEqual(prov["extractor"], "rss_summary")
                self.assertEqual(sidecar["feed_summary"], feed)
                self.assertEqual(sidecar["body_text"], feed)
                self.assertIsNone(prov["next_retry_at"])


class RobotsAndPolicy(TestBase):
    def test_robots_disallow_blocks_before_fetch(self):
        article_fetcher = FakeFetcher(
            FakeResult(fixture("jsonld_article.html"), url=STORY_URL)
        )
        robots_cache = security.RobotsCache(
            fetcher=lambda _url: (200, "User-agent: *\nDisallow: /\n"),
            respect=True,
            allow_loopback=True,
        )
        sidecar = extractor.extract_article(
            STORY_URL,
            "Feed summary kept on robots block.",
            fetcher=article_fetcher,
            robots=robots_cache,
        )
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "blocked")
        self.assertFalse(prov["robots_allowed"])
        self.assertEqual(prov["extractor"], "rss_summary")
        self.assertIn("robots", prov["last_error"])
        self.assertEqual(sidecar["feed_summary"], "Feed summary kept on robots block.")
        self.assertEqual(sidecar["body_text"], "Feed summary kept on robots block.")
        self.assertEqual(article_fetcher.calls, [])

    def test_robots_allow_still_extracts(self):
        fetcher = FakeFetcher(FakeResult(fixture("jsonld_article.html"), url=STORY_URL))
        robots_cache = security.RobotsCache(
            fetcher=lambda _url: (200, "User-agent: *\nAllow: /\n"),
            respect=True,
            allow_loopback=True,
        )
        sidecar = extractor.extract_article(
            STORY_URL,
            "Feed summary.",
            fetcher=fetcher,
            robots=robots_cache,
        )
        self.assertEqual(sidecar["provenance"]["status"], "ok")
        self.assertTrue(sidecar["provenance"]["robots_allowed"])
        self.assertEqual(len(fetcher.calls), 1)

    def test_ssrf_and_scheme_blocks(self):
        cases = [
            ("http://127.0.0.1:9/story", "blocked"),
            ("http://10.0.0.5/story", "blocked"),
            ("file:///etc/passwd", "blocked"),
            ("https://user:pass@example.com/story", "blocked"),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                sidecar = extractor.extract_article(url, "Feed fallback.")
                self.assertEqual(sidecar["provenance"]["status"], expected)
                self.assertIsNotNone(sidecar["provenance"]["last_error"])
                self.assertEqual(sidecar["body_text"], "Feed fallback.")
                self.assertEqual(sidecar["feed_summary"], "Feed fallback.")

    def test_injected_fetcher_still_checks_literal_loopback(self):
        fetcher = FakeFetcher(FakeResult("<html><body><p>nope</p></body></html>"))
        sidecar = extractor.extract_article(
            "http://127.0.0.1:9/story",
            "Feed fallback.",
            fetcher=fetcher,
            allow_loopback=False,
        )
        self.assertEqual(sidecar["provenance"]["status"], "blocked")
        self.assertEqual(fetcher.calls, [])


class FallbackTiers(TestBase):
    def test_legacy_fallback(self):
        fetcher = FakeFetcher(
            FakeResult(fixture("legacy_article.html"), url=STORY_URL)
        )
        sidecar = extractor.extract_article(
            STORY_URL,
            "Legacy feed summary.",
            chain=["dailymarrow_legacy"],
            fetcher=fetcher,
        )
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "ok", sidecar)
        self.assertEqual(prov["extractor"], "dailymarrow_legacy")
        self.assertEqual(prov["fallback_chain_tried"], ["dailymarrow_legacy"])
        self.assertEqual(sidecar["title"], "Legacy Heuristic Article")
        self.assertEqual(sidecar["byline"], "L. Legacy")
        self.assertIn("harbour ferry resumed", sidecar["body_text"])
        self.assertNotIn("ferry fares explained", sidecar["body_text"])
        self.assertNotIn("Copyright Legacy News", sidecar["body_text"])
        self.assertIn("<p>", sidecar["body_html"])

    def test_rss_summary_fallback(self):
        html_text = (
            "<html><head><title>Tiny</title></head><body><main>"
            "<p>Tiny teaser only.</p></main></body></html>"
        )
        feed = (
            "The complete RSS summary text that should be used when no "
            "extractor can find enough body words."
        )
        fetcher = FakeFetcher(FakeResult(html_text, url=STORY_URL))
        sidecar = extractor.extract_article(STORY_URL, feed, fetcher=fetcher)
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "degraded")
        self.assertEqual(prov["extractor"], "rss_summary")
        self.assertIn("rss_summary", prov["fallback_chain_tried"])
        self.assertEqual(sidecar["feed_summary"], feed)
        self.assertEqual(sidecar["body_text"], feed)
        self.assertIn(feed, sidecar["body_html"])
        self.assertIsNone(prov["last_error"])

    def test_trafilatura_soft_import_skips_cleanly(self):
        fetcher = FakeFetcher(
            FakeResult(fixture("readability_article.html"), url=STORY_URL)
        )
        with mock.patch.dict(sys.modules, {"trafilatura": None}):
            sidecar = extractor.extract_article(
                STORY_URL,
                "Trafilatura missing feed summary.",
                chain=["trafilatura", "readability_stdlib"],
                fetcher=fetcher,
            )
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "ok", sidecar)
        self.assertEqual(prov["extractor"], "readability_stdlib")
        self.assertEqual(prov["fallback_chain_tried"], ["trafilatura", "readability_stdlib"])

    def test_trafilatura_optional_module_used_when_present(self):
        fake_module = types.SimpleNamespace(
            extract=lambda html_text, url=None, include_comments=False, include_tables=False: (
                "Trafilatura body paragraph with plenty of words. " * 25
            )
        )
        fetcher = FakeFetcher(FakeResult("<html><body></body></html>", url=STORY_URL))
        with mock.patch.dict(sys.modules, {"trafilatura": fake_module}):
            sidecar = extractor.extract_article(
                STORY_URL,
                "Feed summary.",
                chain=["trafilatura"],
                fetcher=fetcher,
            )
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "ok", sidecar)
        self.assertEqual(prov["extractor"], "trafilatura")
        self.assertEqual(prov["fallback_chain_tried"], ["trafilatura"])
        self.assertIn("Trafilatura body paragraph", sidecar["body_text"])

    def test_short_article_with_feed_summary_degrades_to_summary(self):
        short_html = (
            "<html><head><meta property=\"og:title\" content=\"Short piece\">"
            "</head><body><article><div class=\"article-body\">"
            "<p>Only a couple of words here.</p>"
            "</div></article></body></html>"
        )
        fetcher = FakeFetcher(FakeResult(short_html, url=STORY_URL))
        feed = "Short article feed summary."
        sidecar = extractor.extract_article(
            STORY_URL,
            feed,
            chain=["jsonld", "readability_stdlib"],
            fetcher=fetcher,
        )
        self.assertEqual(sidecar["provenance"]["status"], "degraded")
        self.assertEqual(sidecar["provenance"]["extractor"], "rss_summary")
        self.assertEqual(sidecar["body_text"], feed)


class ErrorHandling(TestBase):
    def test_transient_errors_are_retryable(self):
        feed = "Feed summary on transient error."
        cases = [
            TimeoutError("timed out"),
            security.FetchError("network down"),
            OSError("connection reset"),
            ValueError("unexpected fetcher bug"),
            FakeResult("", status=500, url=STORY_URL),
            FakeResult("", status=503, url=STORY_URL),
            FakeResult("", status=429, url=STORY_URL),
        ]
        for problem in cases:
            with self.subTest(problem=repr(problem)):
                fetcher = FakeFetcher(problem)
                sidecar = extractor.extract_article(STORY_URL, feed, fetcher=fetcher)
                prov = sidecar["provenance"]
                self.assertEqual(prov["status"], "error")
                self.assertEqual(prov["extractor"], "rss_summary")
                self.assertIsNotNone(prov["next_retry_at"])
                self.assertTrue(str(prov["next_retry_at"]).endswith("Z"))
                self.assertIsNotNone(prov["last_error"])
                self.assertEqual(sidecar["feed_summary"], feed)
                self.assertEqual(sidecar["body_text"], feed)
                self.assertIn("rss_summary", prov["fallback_chain_tried"])

    def test_content_too_large_degrades_without_retry(self):
        feed = "Feed summary for too-large response."
        fetcher = FakeFetcher(security.ContentTooLarge("response larger than cap"))
        sidecar = extractor.extract_article(STORY_URL, feed, fetcher=fetcher)
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "degraded")
        self.assertIsNone(prov["next_retry_at"])
        self.assertIn("ContentTooLarge", prov["last_error"])
        self.assertEqual(prov["extractor"], "rss_summary")
        self.assertEqual(sidecar["body_text"], feed)

    def test_non_html_content_degrades(self):
        feed = "Feed summary for binary response."
        fetcher = FakeFetcher(
            FakeResult(b"%PDF-1.4 binary", url=STORY_URL, content_type="application/pdf")
        )
        sidecar = extractor.extract_article(STORY_URL, feed, fetcher=fetcher)
        prov = sidecar["provenance"]
        self.assertEqual(prov["status"], "degraded")
        self.assertEqual(prov["extractor"], "rss_summary")
        self.assertEqual(sidecar["body_text"], feed)


class LoopbackInjection(TestBase):
    def _start_server(self, routes):
        recorded: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                recorded.append(self.path)
                entry = routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    return
                status, body, ctype = entry
                data = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format, *args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(stop)
        port = server.server_address[1]
        return f"http://127.0.0.1:{port}", recorded

    def test_real_loopback_fetch_robots_and_paywall(self):
        readability_html = fixture("readability_article.html")
        routes = {
            "/robots.txt": (
                200,
                "User-agent: *\nDisallow: /blocked\nAllow: /\n",
                "text/plain",
            ),
            "/article": (200, readability_html, "text/html; charset=utf-8"),
            "/blocked": (200, readability_html, "text/html; charset=utf-8"),
            "/paywalled": (403, "Forbidden", "text/html; charset=utf-8"),
        }
        base_url, recorded = self._start_server(routes)

        sidecar = extractor.extract_article(
            f"{base_url}/article",
            "Loopback feed summary.",
            allow_loopback=True,
        )
        self.assertEqual(sidecar["provenance"]["status"], "ok", sidecar)
        self.assertEqual(sidecar["provenance"]["extractor"], "readability_stdlib")
        self.assertEqual(sidecar["final_url"], f"{base_url}/article")
        self.assertIn("/article", recorded)

        blocked = extractor.extract_article(
            f"{base_url}/blocked",
            "Blocked loopback summary.",
            allow_loopback=True,
        )
        self.assertEqual(blocked["provenance"]["status"], "blocked")
        self.assertFalse(blocked["provenance"]["robots_allowed"])
        self.assertEqual(blocked["body_text"], "Blocked loopback summary.")
        self.assertNotIn("/blocked", recorded)

        paywalled = extractor.extract_article(
            f"{base_url}/paywalled",
            "Paywalled loopback summary.",
            allow_loopback=True,
        )
        self.assertEqual(paywalled["provenance"]["status"], "paywalled")
        self.assertTrue(paywalled["provenance"]["paywall_detected"])
        self.assertEqual(paywalled["body_text"], "Paywalled loopback summary.")

        denied = extractor.extract_article(
            f"{base_url}/article",
            "Denied loopback summary.",
            allow_loopback=False,
        )
        self.assertEqual(denied["provenance"]["status"], "blocked")
        self.assertEqual(denied["body_text"], "Denied loopback summary.")

    def test_fake_fetcher_with_loopback_allowed(self):
        fetcher = FakeFetcher(
            FakeResult(fixture("jsonld_article.html"), url="http://127.0.0.1:9/story")
        )
        sidecar = extractor.extract_article(
            "http://127.0.0.1:9/story",
            "Fake loopback summary.",
            fetcher=fetcher,
            allow_loopback=True,
        )
        self.assertEqual(sidecar["provenance"]["status"], "ok", sidecar)
        self.assertEqual(sidecar["provenance"]["extractor"], "jsonld")


if __name__ == "__main__":
    unittest.main()
