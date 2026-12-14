# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportArgumentType=false, reportOptionalCall=false, reportAttributeAccessIssue=false
"""Settings backup and import (OPML with Daily Marrow extras), the on/off
switches for categories and feeds, and large feed lists."""

import contextlib
import io
import json
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

import _support as T
from test_http import H, ServerTest, setUpModule, tearDownModule  # noqa: F401  (shared server)

s = T.server
nf = T.fetcher
DM = "{urn:daily-marrow:settings:1}"
XML_H = {"X-Daily-Marrow": "1", "Content-Type": "application/xml"}
BRISBANE = {"name": "Brisbane, Queensland, Australia", "latitude": -27.4679,
            "longitude": 153.0281, "unit": "celsius"}


def sec(sid, title, feeds, enabled=True, kind="news", cap=10):
    return {"id": sid, "title": title, "kind": kind, "cap": cap, "enabled": enabled, "feeds": feeds}


def feed(name, url, age=48, enabled=True):
    return {"name": name, "url": url, "max_age_hours": age, "enabled": enabled}


MINE = [
    sec("world", "World", [feed("BBC", "https://bbc.example/rss", 36),
                           feed("Wire & Co <AP>", "https://wire.example/rss?a=1&b=2", 12.5, enabled=False)]),
    sec("science", "Science", [feed("Nature", "https://nature.example/rss")], enabled=False, cap=7),
    sec("empty", "Empty for now", []),
    sec("watch", "Watch", [feed("Channel", "https://yt.example/feed", 504)], kind="curated", cap=18),
]

FOREIGN = b"""<?xml version="1.0" encoding="UTF-8"?>
<opml version="1.0">
  <head><title>My reader subscriptions</title></head>
  <body>
    <outline text="Loose feed" type="rss" xmlUrl="https://loose.example/rss"/>
    <outline text="Science">
      <outline text="Physics" type="rss" xmlUrl="https://phys.example/rss"/>
      <outline text="Deep folder">
        <outline title="Space" text="ignored" type="rss" xmlUrl="https://space.example/atom"/>
      </outline>
      <outline text="Physics" type="rss" xmlUrl="https://phys2.example/rss"/>
      <outline text="Duplicate" type="rss" xmlUrl="https://phys.example/rss"/>
      <outline text="Not a web feed" type="rss" xmlUrl="ftp://files.example/feed"/>
    </outline>
    <outline text="Nothing here"/>
  </body>
</opml>
"""


class BackupTest(ServerTest):
    def setUp(self):
        super().setUp()
        with mock.patch("builtins.print"):
            s._ensure_setup_code()
        r, _, _ = self.request("/api/settings/login", "POST", {
            "setup_code": s._setup_code["code"], "new_password": "correct horse"}, H)
        self.assertEqual(r.status, 200)

    def save(self, sections=MINE, **extra):
        body = dict({"fetch_ttl_seconds": 1800, "refresh_cooldown_seconds": 600, "sections": sections}, **extra)
        r, _, view = self.request("/api/settings", "POST", body, H)
        self.assertEqual(r.status, 200, view)
        return view

    def export(self):
        r, data, _ = self.request("/api/settings/export")
        self.assertEqual(r.status, 200)
        return r, data

    def import_xml(self, data):
        return self.request("/api/settings/import", "POST", data, XML_H)

    def settings_file(self):
        return (T.NEWS_DIR / "settings.json").read_text("utf-8")


class Export(BackupTest):
    def test_needs_sign_in(self):
        self.cookie = ""
        r, _, _ = self.request("/api/settings/export")
        self.assertEqual(r.status, 401)

    def test_downloads_as_opml(self):
        self.save(weather=BRISBANE)
        r, data = self.export()
        self.assertTrue(r.headers["Content-Type"].startswith("application/xml"))
        self.assertRegex(r.headers["Content-Disposition"],
                         r'^attachment; filename="daily-marrow-settings-\d{4}-\d{2}-\d{2}\.xml"$')
        root = ET.fromstring(data)
        self.assertEqual((root.tag, root.get("version")), ("opml", "2.0"))
        head = root.find("head")
        self.assertEqual(head.find(DM + "settings").attrib,
                         {"fetchTtlSeconds": "1800", "refreshCooldownSeconds": "600"})
        self.assertEqual(head.find(DM + "weather").get("name"), BRISBANE["name"])
        cats = root.find("body").findall("outline")
        self.assertEqual([c.get("text") for c in cats], ["World", "Science", "Empty for now", "Watch"])
        self.assertEqual(cats[1].get(DM + "enabled"), "false")
        self.assertEqual(cats[3].get(DM + "kind"), "curated")
        wire = cats[0].findall("outline")[1]
        self.assertEqual((wire.get("text"), wire.get("xmlUrl"), wire.get(DM + "maxAgeHours"), wire.get(DM + "enabled")),
                         ("Wire & Co <AP>", "https://wire.example/rss?a=1&b=2", "12.5", "false"))
        self.assertEqual(wire.get("type"), "rss")

    def test_password_never_included(self):
        r, data = self.export()
        stored = json.loads(self.settings_file())["admin"]
        self.assertNotIn(stored["hash"].encode(), data)
        self.assertNotIn(stored["salt"].encode(), data)
        self.assertNotIn(b"admin", data.lower().replace(b"daily marrow", b""))

    def test_built_in_feeds_when_none_saved(self):
        _, data = self.export()
        cats = ET.fromstring(data).find("body").findall("outline")
        self.assertEqual([c.get(DM + "id") for c in cats], [x[0] for x in nf.DEFAULT_SECTIONS])
        self.assertIsNone(ET.fromstring(data).find("head").find(DM + "weather"))


class Import(BackupTest):
    def test_round_trip(self):
        self.save(weather=BRISBANE)
        _, data = self.export()
        r, _, d = self.import_xml(data)
        self.assertEqual(r.status, 200, d)
        self.assertEqual(d["draft"]["sections"], MINE)
        self.assertEqual(d["draft"]["weather"], BRISBANE)
        self.assertEqual((d["draft"]["fetch_ttl_seconds"], d["draft"]["refresh_cooldown_seconds"]), (1800, 600))
        self.assertEqual(d["summary"], {"categories": 4, "feeds": 4})

    def test_backup_with_weather_off_turns_it_off(self):
        self.save()
        _, data = self.export()
        _, _, d = self.import_xml(data)
        self.assertIn("weather", d["draft"])
        self.assertIsNone(d["draft"]["weather"])

    def test_nothing_is_saved(self):
        self.save()
        before = self.settings_file()
        r, _, _ = self.import_xml(FOREIGN)
        self.assertEqual(r.status, 200)
        self.assertEqual(self.settings_file(), before)

    def test_other_readers_opml(self):
        r, _, d = self.import_xml(FOREIGN)
        self.assertEqual(r.status, 200, d)
        draft = d["draft"]
        self.assertNotIn("weather", draft)
        self.assertNotIn("fetch_ttl_seconds", draft)
        by_id = {c["id"]: c for c in draft["sections"]}
        self.assertEqual(list(by_id), ["imported", "science", "nothing-here"])
        self.assertEqual([f["name"] for f in by_id["science"]["feeds"]], ["Physics", "Space", "Physics (2)"])
        self.assertEqual(by_id["science"]["feeds"][1]["url"], "https://space.example/atom")
        self.assertEqual(by_id["imported"]["feeds"], [feed("Loose feed", "https://loose.example/rss")])
        self.assertEqual(by_id["nothing-here"]["feeds"], [])
        self.assertTrue(all(c["enabled"] and c["cap"] == 10 and c["kind"] == "news" for c in draft["sections"]))
        self.assertEqual(d["notes"], ["1 entry without an http(s) address was skipped."])

    def test_refused(self):
        cases = {
            b"not xml at all": "not valid XML",
            b"<rss><channel/></rss>": "not an OPML",
            b"<opml><body><outline text='Folder'/></body></opml>": "no RSS or Atom feeds",
            (b'<?xml version="1.0"?><!DOCTYPE opml [<!ENTITY a "aaaa">]>'
             b"<opml><body><outline xmlUrl='https://x.example/&a;'/></body></opml>"): "DOCTYPE",
            (b"<opml xmlns:dm='urn:daily-marrow:settings:1'><body><outline text='A' dm:cap='999'>"
             b"<outline text='x' xmlUrl='https://x.example/rss'/></outline></body></opml>"): "between 1 and 60",
            (b"<opml xmlns:dm='urn:daily-marrow:settings:1'><head><dm:settings fetchTtlSeconds='5'/></head>"
             b"<body><outline text='x' xmlUrl='https://x.example/rss'/></body></opml>"): "Edition max age",
        }
        for data, fragment in cases.items():
            with self.subTest(fragment=fragment):
                r, _, d = self.import_xml(data)
                self.assertEqual(r.status, 400)
                self.assertFalse(d["ok"])
                self.assertTrue(any(fragment in e for e in d["errors"]), d["errors"])

    def test_needs_sign_in_and_header(self):
        r, _, _ = self.request("/api/settings/import", "POST", FOREIGN, {"Content-Type": "application/xml"})
        self.assertEqual(r.status, 403)
        self.cookie = ""
        r, _, _ = self.import_xml(FOREIGN)
        self.assertEqual(r.status, 401)

    def test_size_limit(self):
        # announce a body over the limit but send a short one: the server must
        # refuse on Content-Length alone (sending 4 MB for real would outrun
        # the lingering close and make the test flaky on a reset)
        hdrs = dict(XML_H, **{"Content-Length": str(s.SETTINGS_BODY_MAX + 1)})
        r, _, d = self.request("/api/settings/import", "POST", FOREIGN, hdrs)
        self.assertEqual(r.status, 400)
        self.assertFalse(d["ok"])
        r, _, d = self.import_xml(FOREIGN)   # the same file at its real size is fine
        self.assertEqual(r.status, 200)
        big = b"<opml><body>" + b" " * s.SETTINGS_BODY_MAX + b"</body></opml>"
        with self.assertRaisesRegex(s._ImportError, "larger than 4 MB"):
            s._parse_settings_xml(big)


class LargeLists(BackupTest):
    def test_a_thousand_feeds_save(self):
        sections = [sec("c%d" % i, "Category %d" % i,
                        [feed("Feed %d" % j, "https://feeds%d.example/%d/%s/rss" % (i, j, "p" * 500))
                         for j in range(100)])
                    for i in range(10)]
        # bigger than the 512 KB every other request is held to
        self.assertGreater(len(json.dumps({"sections": sections})), 512 * 1024)
        view = self.save(sections)
        self.assertEqual(sum(len(c["feeds"]) for c in view["sections"]), 1000)

    def test_big_bodies_need_sign_in(self):
        self.cookie = ""
        body = json.dumps({"x": "a" * (600 * 1024)})
        r, _, _ = self.request("/api/settings", "POST", body, H)
        self.assertEqual(r.status, 400)


class SwitchedOff(unittest.TestCase):
    def tearDown(self):
        T.clear_news_dir()

    def test_fetcher_leaves_out_what_is_off(self):
        out = nf.sections_from_json(MINE)
        self.assertEqual([x[0] for x in out], ["world", "watch"])   # science off, empty has no feeds
        self.assertEqual([f[0] for f in out[0][3]], ["BBC"])          # the switched-off feed is left out

    def test_everything_off_falls_back_to_built_in(self):
        off = [sec("a", "A", [feed("x", "https://x.example/rss")], enabled=False)]
        (T.NEWS_DIR / "settings.json").write_text(json.dumps({"sections": off}), "utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIs(nf.load_sections(), nf.DEFAULT_SECTIONS)


if __name__ == "__main__":
    unittest.main()
