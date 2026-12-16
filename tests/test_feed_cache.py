"""Tests for persistent conditional-GET feed cache."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import feed_cache
import news_fetch as nf
import security


class FeedCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-feed-cache-test-")
        self._saved = config.NEWS_DIR
        config.NEWS_DIR = Path(self.tmp.name)

    def tearDown(self):
        config.NEWS_DIR = self._saved
        self.tmp.cleanup()

    def test_save_load_discard_and_permissions(self):
        url = "https://feed.example/rss"
        self.assertFalse(feed_cache.save(url, etag="e1", body=b""))
        self.assertTrue(feed_cache.save(url, etag="e1", last_modified="Wed, 01 Jan 2026 00:00:00 GMT", body=b"<rss/>"))
        cached = feed_cache.load(url)
        self.assertEqual(cached["etag"], "e1")
        self.assertEqual(cached["last_modified"], "Wed, 01 Jan 2026 00:00:00 GMT")
        self.assertEqual(cached["body"], b"<rss/>")
        for path in feed_cache.cache_dir().iterdir():
            if path.is_file():
                self.assertEqual(path.stat().st_mode & 0o777, 0o600, path.name)
        meta_path, body_path = feed_cache._paths(url)
        body_path.write_bytes(b"tampered")
        self.assertIsNone(feed_cache.load(url))
        feed_cache.save(url, etag="e1", body=b"<rss/>")
        feed_cache.discard(url)
        self.assertIsNone(feed_cache.load(url))
        self.assertEqual(os.stat(feed_cache.cache_dir()).st_mode & 0o777, 0o700)

    def test_concurrent_saves_and_loads_never_mismatch_pairs(self):
        url = "https://feed.example/rss"
        pairs = {f"e{i}": f"<rss>{i}</rss>".encode() for i in range(4)}
        errors = []

        def writer(idx):
            for n in range(10):
                key = f"e{(idx + n) % 4}"
                feed_cache.save(url, etag=key, body=pairs[key])

        def reader():
            for _ in range(30):
                cached = feed_cache.load(url)
                if cached and cached["body"] != pairs.get(cached["etag"]):
                    errors.append(cached)
                    return

        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(writer, i) for i in range(3)]
            futures.append(pool.submit(reader))
            for fut in futures:
                fut.result()
        self.assertEqual(errors, [])
        self.assertIsNotNone(feed_cache.load(url))

    def test_fetch_sends_validators_and_uses_cached_body_on_304(self):
        url = "https://feed.example/rss"
        first = security.FetchResult(
            url=url, status=200, headers={"ETag": '"v1"'}, body=b"<rss><channel/></rss>"
        )
        not_modified = security.FetchResult(url=url, status=304, body=b"")
        with mock.patch.object(nf.security, "safe_fetch_url", side_effect=[first, not_modified]) as fetch:
            self.assertEqual(nf.fetch(url), b"<rss><channel/></rss>")
            self.assertNotIn("If-None-Match", fetch.call_args_list[0].kwargs["headers"])
            self.assertEqual(nf.fetch(url), b"<rss><channel/></rss>")
            self.assertEqual(fetch.call_args_list[1].kwargs["headers"]["If-None-Match"], '"v1"')

    def test_fetch_last_modified_and_304_without_cache_errors(self):
        url = "https://feed.example/rss"
        first = security.FetchResult(
            url=url, status=200, headers={"Last-Modified": "Wed, 01 Jan 2026 00:00:00 GMT"},
            body=b"<rss/>",
        )
        not_modified = security.FetchResult(url=url, status=304, body=b"")
        with mock.patch.object(nf.security, "safe_fetch_url", side_effect=[first, not_modified]) as fetch:
            nf.fetch(url)
            nf.fetch(url)
            self.assertEqual(
                fetch.call_args_list[1].kwargs["headers"]["If-Modified-Since"],
                "Wed, 01 Jan 2026 00:00:00 GMT",
            )
        with mock.patch.object(nf.security, "safe_fetch_url", return_value=security.FetchResult(
            url="https://other.example/rss", status=304, body=b""
        )), self.assertRaisesRegex(ValueError, "304"):
            nf.fetch("https://other.example/rss")


if __name__ == "__main__":
    unittest.main()
