"""Tests for keyword include/exclude and per-feed mute rules."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import reading_rules


class ReadingRulesTests(unittest.TestCase):
    def test_validate_normalizes_terms_and_feed_urls(self):
        rules = reading_rules.validate({
            "include": [" Climate ", "climate", "AI"],
            "exclude": ["Sponsored", "\n"],
            "muted_feeds": ["https://a.example/rss", " https://a.example/rss "],
        })
        self.assertEqual(rules["include"], ["climate", "ai"])
        self.assertEqual(rules["exclude"], ["sponsored"])
        self.assertEqual(rules["muted_feeds"], ["https://a.example/rss"])
        for bad in ("nope", {"include": "climate"}, {"include": [123]},
                    {"include": ["x" * 81]}, {"muted_feeds": ["ftp://x/y"]},
                    {"muted_feeds": ["https://user:pass@x/y"]}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                reading_rules.validate(bad)
        self.assertEqual(reading_rules.normalize({"include": [123]}),
                         {"include": [], "exclude": [], "muted_feeds": []})

    def test_item_matching_include_exclude_and_mute(self):
        rules = reading_rules.validate({
            "include": ["climate", "energy"],
            "exclude": ["horoscope"],
            "muted_feeds": ["https://muted.example/rss"],
        })
        self.assertTrue(reading_rules.item_allowed(rules, "https://a/rss", "Climate summit", "Details"))
        self.assertTrue(reading_rules.item_allowed(rules, "https://a/rss", "Grid", "Clean energy plan"))
        self.assertFalse(reading_rules.item_allowed(rules, "https://a/rss", "Local weather", "Rain"))
        self.assertFalse(reading_rules.item_allowed(rules, "https://a/rss", "Climate horoscope", ""))
        self.assertFalse(reading_rules.item_allowed(rules, "https://muted.example/rss", "Climate", ""))
        no_include = {"include": [], "exclude": ["mute me"], "muted_feeds": []}
        self.assertTrue(reading_rules.item_allowed(no_include, "u", "Anything", ""))
        self.assertFalse(reading_rules.item_allowed(no_include, "u", "Please MUTE ME", ""))


if __name__ == "__main__":
    unittest.main()
