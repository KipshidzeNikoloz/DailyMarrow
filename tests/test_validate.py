"""_validate_sections: what the settings page may save."""

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import _support as T

s = T.server

GOOD = {"id": "world", "title": "World", "kind": "news", "cap": 10, "enabled": True, "feeds": [
    {"name": "BBC", "url": "https://feeds.example/rss", "max_age_hours": 36, "enabled": True, "archive": True}]}


def section(**changes):
    sec = copy.deepcopy(GOOD)
    sec.update(changes)
    return sec


def feed(**changes):
    f = copy.deepcopy(GOOD["feeds"][0])
    f.update(changes)
    return f


class ValidateSections(unittest.TestCase):
    def assertValid(self, raw):
        out, errors = s._validate_sections(raw)
        self.assertEqual(errors, [])
        return out

    def assertInvalid(self, raw, fragment):
        out, errors = s._validate_sections(raw)
        self.assertIsNone(out)
        self.assertTrue(any(fragment in e for e in errors), errors)

    def test_built_in_feeds_are_valid(self):
        self.assertValid(T.fetcher.sections_to_json(T.fetcher.DEFAULT_SECTIONS))

    def test_every_catalog_pick_is_valid(self):
        # every country desk and the Sport desk with every sport ticked
        nf = T.fetcher
        everything = ([nf.sections_to_json(nf.DEFAULT_SECTIONS)[0]]
                      + nf.sections_to_json(nf._country_desks([c[0] for c in nf.COUNTRIES]))
                      + nf.sections_to_json([nf._sport_desk([sp[0] for sp in nf.SPORTS])]))
        self.assertValid(everything)

    def test_good_section(self):
        self.assertEqual(self.assertValid([section()]), [GOOD])

    def test_id_from_title(self):
        out = self.assertValid([section(id="", title="Middle East & Africa")])
        self.assertEqual(out[0]["id"], "middle-east-africa")

    def test_whole_list(self):
        self.assertInvalid([], "at least one category")
        self.assertInvalid("nope", "at least one category")
        self.assertInvalid([section(id=f"s{i}") for i in range(101)], "At most 100")
        self.assertValid([section(id=f"s{i}") for i in range(100)])
        many = [
            section(id=f"s{i}", feeds=[feed(name=f"f{j}") for j in range(101)])
            for i in range(10)
        ]
        self.assertInvalid(many, "At most 1000 feeds")
        self.assertValid([section(id=f"s{i}", feeds=[feed(name=f"f{j}") for j in range(100)])
                          for i in range(10)])

    def test_section_fields(self):
        self.assertInvalid(["x"], "malformed")
        self.assertInvalid([section(title="")], "needs a title")
        self.assertInvalid([section(id="Bad Id!")], "a-z, 0-9")
        self.assertInvalid([section(), section(title="Other")], "used twice")
        self.assertInvalid([section(kind="video")], "unknown kind")
        self.assertInvalid([section(feeds=[])], "at least one category that has a feed")
        self.assertInvalid([section(feeds="x")], "feed list is malformed")

    def test_on_and_off(self):
        # older settings have no flags: everything counts as on
        old = section()
        del old["enabled"]
        del old["feeds"][0]["enabled"]
        self.assertEqual(self.assertValid([old]), [GOOD])
        # empty and switched-off categories are kept, so long as something is on
        out = self.assertValid([section(), section(id="new", title="New", feeds=[]),
                                section(id="off", title="Off", enabled=False),
                                section(id="half", title="Half", feeds=[feed(), feed(name="B", enabled=False)])])
        self.assertEqual([s_["enabled"] for s_ in out], [True, True, False, True])
        self.assertEqual([f["enabled"] for f in out[3]["feeds"]], [True, False])
        self.assertInvalid([section(enabled=False)], "Turn on at least one")
        self.assertInvalid([section(feeds=[feed(enabled=False)])], "Turn on at least one")
        self.assertInvalid([section(enabled="yes")], "true or false")
        self.assertInvalid([section(feeds=[feed(enabled=1)])], "true or false")

    def test_cap(self):
        for bad in (0, 61, "10", True, 5.5, None):
            self.assertInvalid([section(cap=bad)], "between 1 and 60")
        self.assertEqual(self.assertValid([section(cap=5.0)])[0]["cap"], 5)

    def test_feed_fields(self):
        self.assertInvalid([section(feeds=["x"])], "malformed")
        self.assertInvalid([section(feeds=[feed(name="")])], "needs a name")
        for url in ("ftp://x/rss", "javascript:alert(1)", "https://", "feeds.example/rss",
                    "https://x/" + "a" * 2000):
            self.assertInvalid([section(feeds=[feed(url=url)])], "must start with http")
        for age in (0, 8761, "48", True):
            self.assertInvalid([section(feeds=[feed(max_age_hours=age)])], "max age")

    def test_feed_archive_default_and_validation(self):
        old = copy.deepcopy(GOOD)
        del old["feeds"][0]["archive"]
        out = self.assertValid([old])
        self.assertTrue(out[0]["feeds"][0]["archive"])
        out = self.assertValid([section(feeds=[feed(archive=False)])])
        self.assertFalse(out[0]["feeds"][0]["archive"])
        for bad in ("yes", 1, None):
            self.assertInvalid([section(feeds=[feed(archive=bad)])], "archive must be true or false")

    def test_archive_opml_roundtrip(self):
        xml = s._settings_xml({"sections": [
            section(feeds=[feed(archive=False), feed(name="Wire", url="https://wire.example/rss", archive=True)])
        ]})
        draft, notes = s._parse_settings_xml(xml)
        clean, errors = s._check_import(draft)
        self.assertEqual(errors, [])
        self.assertIsNotNone(clean)
        flags = {f["name"]: f["archive"] for f in clean["sections"][0]["feeds"]}
        self.assertEqual(flags, {"BBC": False, "Wire": True})
        legacy = (
            b'<?xml version="1.0"?><opml version="2.0"><body>'
            b'<outline text="World"><outline type="rss" text="Old" xmlUrl="https://old.example/rss"/>'
            b'</outline></body></opml>'
        )
        draft, _notes = s._parse_settings_xml(legacy)
        clean, errors = s._check_import(draft)
        self.assertEqual(errors, [])
        self.assertTrue(clean["sections"][0]["feeds"][0]["archive"])

    def test_block_remote_images_opml_roundtrip(self):
        xml = s._settings_xml({"sections": [section()], "block_remote_images": True})
        self.assertIn(b'blockRemoteImages="true"', xml)
        draft, _notes = s._parse_settings_xml(xml)
        clean, errors = s._check_import(draft)
        self.assertEqual(errors, [])
        self.assertTrue(clean["block_remote_images"])
        legacy = (
            b'<?xml version="1.0"?><opml version="2.0"><body>'
            b'<outline text="World"><outline type="rss" text="Old" xmlUrl="https://old.example/rss"/>'
            b'</outline></body></opml>'
        )
        draft, _notes = s._parse_settings_xml(legacy)
        clean, errors = s._check_import(draft)
        self.assertEqual(errors, [])
        self.assertNotIn("block_remote_images", clean)

    def test_duplicate_feed_names(self):
        self.assertInvalid([section(feeds=[feed(name="Wire"), feed(name="wire")])], "share that name")
        # the same name in different sections is fine
        self.assertValid([section(), section(id="other")])

    def test_text_is_trimmed_and_capped(self):
        out = self.assertValid([section(title="  " + "T" * 80, feeds=[feed(name=" n ")])])
        self.assertEqual(len(out[0]["title"]), 60)
        self.assertEqual(out[0]["feeds"][0]["name"], "n")


if __name__ == "__main__":
    unittest.main()
