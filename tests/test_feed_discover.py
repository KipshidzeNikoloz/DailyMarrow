"""Tests for safe feed auto-discovery."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import feed_discover
import security


class FeedDiscoverTests(unittest.TestCase):
    def test_parse_links_resolves_relative_and_dedupes(self):
        html = b"""
        <html><head>
          <link rel="alternate" type="application/rss+xml" title="Main RSS" href="/feed.xml">
          <link rel="alternate" type="application/atom+xml" href="https://example.com/atom.xml">
          <link rel="stylesheet" href="/style.css">
          <link rel="alternate" type="text/html" href="/other">
          <link rel="alternate" type="application/rss+xml" href="javascript:alert(1)">
          <link rel="alternate" type="application/rss+xml" title="Duplicate" href="/feed.xml">
        </head></html>
        """
        links = feed_discover.parse_discovery_links(html, "https://example.com/news/")
        self.assertEqual([item["url"] for item in links],
                         ["https://example.com/feed.xml", "https://example.com/atom.xml"])
        self.assertEqual(links[0]["title"], "Main RSS")

    def test_discover_feeds_fetches_safely_and_returns_links(self):
        page = security.FetchResult(
            url="https://example.com/page",
            status=200,
            content_type="text/html; charset=utf-8",
            body=b'<link rel="alternate" type="application/rss+xml" href="/rss.xml">',
        )
        with mock.patch.object(feed_discover.security, "safe_fetch_url", return_value=page) as fetch:
            result = feed_discover.discover_feeds("https://example.com/page")
        self.assertEqual(result["url"], "https://example.com/page")
        self.assertEqual(result["feeds"][0]["url"], "https://example.com/rss.xml")
        fetch.assert_called_once()
        self.assertLessEqual(fetch.call_args.kwargs["max_bytes"], feed_discover.MAX_DISCOVER_BYTES)

    def test_xhtml_pages_still_discover_links(self):
        page = security.FetchResult(
            url="https://example.com/xhtml", status=200,
            content_type="application/xhtml+xml",
            body=b'<link rel="alternate" type="application/rss+xml" href="/rss.xml">',
        )
        with mock.patch.object(feed_discover.security, "safe_fetch_url", return_value=page):
            result = feed_discover.discover_feeds("https://example.com/xhtml")
        self.assertEqual(result["feeds"][0]["url"], "https://example.com/rss.xml")

    def test_discover_detects_feed_content_and_rejects_bad_input(self):
        xml = security.FetchResult(
            url="https://example.com/feed", status=200,
            content_type="application/rss+xml", body=b"<rss></rss>",
        )
        with mock.patch.object(feed_discover.security, "safe_fetch_url", return_value=xml):
            result = feed_discover.discover_feeds("https://example.com/feed")
        self.assertEqual(result["feeds"][0]["url"], "https://example.com/feed")
        for bad in ("", "ftp://example.com/x", "javascript:alert(1)",
                    "http://user:pass@example.com/x", "https://example.com/" + "x" * 3000):
            with self.assertRaises(ValueError, msg=bad):
                feed_discover.discover_feeds(bad)


if __name__ == "__main__":
    unittest.main()
