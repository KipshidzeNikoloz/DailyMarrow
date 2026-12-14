# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportArgumentType=false, reportOptionalCall=false, reportAttributeAccessIssue=false
"""Diversions: the daily sudoku and word game, sky tonight, the comic and
Wikipedia pieces (network mocked), the endpoints, settings and backup."""

import base64
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import _support as T
from test_http import H, ServerTest, setUpModule, tearDownModule  # noqa: F401  (shared server)

s = T.server
dv = s.diversions
DAY = date(2026, 12, 3)
BRISBANE = {"name": "Brisbane, Queensland, Australia", "latitude": -27.4679,
            "longitude": 153.0281, "unit": "celsius"}
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x02\x02\x00\x00\x02T" + b"\x00" * 40


class Sudoku(unittest.TestCase):
    def test_one_solution_and_the_same_all_day(self):
        for i in range(7):
            d = DAY + timedelta(days=i)
            p = dv.sudoku(d)
            self.assertEqual(p, dv.sudoku(d))
            self.assertEqual(dv._solve([int(c) for c in p["puzzle"]]), 1, d)
            self.assertTrue(all(a in ("0", b) for a, b in zip(p["puzzle"], p["solution"])))
            sol = [int(c) for c in p["solution"]]
            for k in range(9):
                self.assertEqual(set(sol[k * 9:k * 9 + 9]), set(range(1, 10)))
                self.assertEqual(set(sol[k::9]), set(range(1, 10)))

    def test_harder_through_the_week(self):
        monday = date(2026, 12, 7)
        clues = [81 - dv.sudoku(monday + timedelta(days=i))["puzzle"].count("0") for i in range(7)]
        self.assertEqual(clues, dv.CLUES)
        self.assertEqual(dv.sudoku(monday)["level"], "Gentle")
        self.assertEqual(dv.sudoku(monday + timedelta(days=6))["level"], "Fiendish")

    def test_a_new_puzzle_each_day(self):
        self.assertNotEqual(dv.sudoku(DAY)["puzzle"], dv.sudoku(DAY + timedelta(days=1))["puzzle"])


class WordGame(unittest.TestCase):
    def word(self, d):
        return base64.b64decode(dv.word_game(d)["code"]).decode()[::-1]

    def test_daily_word(self):
        valid = set(dv.valid_words().split())
        words = [self.word(DAY + timedelta(days=i)) for i in range(60)]
        self.assertTrue(all(len(w) == 5 and w in valid for w in words))
        self.assertEqual(len(set(words)), 60)  # no repeats in two months
        self.assertEqual(self.word(DAY), self.word(DAY))
        self.assertEqual(dv.word_game(DAY)["no"], (DAY - dv.EPOCH).days + 1)

    def test_lists(self):
        answers = dv._word_file("words-answers.txt")
        self.assertGreater(len(answers), 800)
        self.assertEqual(len(answers), len(set(answers)))
        self.assertGreater(len(dv.valid_words().split()), 8000)


class Dates(unittest.TestCase):
    def test_reader_date_within_a_day(self):
        now = datetime(2026, 12, 3, 20, tzinfo=timezone.utc)
        self.assertEqual(dv.pick_date("2026-12-04", now), date(2026, 12, 4))  # already tomorrow in Brisbane
        self.assertEqual(dv.pick_date("2026-12-02", now), date(2026, 12, 2))
        self.assertEqual(dv.pick_date("2026-12-09", now), date(2026, 12, 3))  # no peeking ahead
        self.assertEqual(dv.pick_date("junk", now), date(2026, 12, 3))


class Sky(unittest.TestCase):
    def test_brisbane(self):
        out = dv.sky(DAY, BRISBANE)
        aest = timezone(timedelta(hours=10))
        sunset = datetime.fromtimestamp(out["sunset"], aest)
        sunrise = datetime.fromtimestamp(out["sunrise"], aest)
        self.assertEqual((sunset.date(), sunset.hour), (DAY, 18))
        self.assertTrue(25 <= sunset.minute <= 35, sunset)
        self.assertEqual((sunrise.date(), sunrise.hour), (DAY + timedelta(days=1), 4))
        self.assertTrue(abs(out["daylight"] - 825) <= 5)
        self.assertTrue(out["south"])
        self.assertEqual(out["place"], "Brisbane")

    def test_moons_match_published_times(self):
        # full moon 5 Nov 2025 13:19 UTC, new moon 20 Nov 2025 06:47 UTC
        nxt = dv._next_moons(datetime(2025, 11, 1, tzinfo=timezone.utc).timestamp())
        self.assertLess(abs(nxt["full"] - datetime(2025, 11, 5, 13, 19, tzinfo=timezone.utc).timestamp()), 300)
        self.assertLess(abs(nxt["new"] - datetime(2025, 11, 20, 6, 47, tzinfo=timezone.utc).timestamp()), 300)
        full = dv._moon_phase(datetime(2025, 11, 5, 13, tzinfo=timezone.utc).timestamp())
        self.assertEqual(full["name"], "Full moon")
        self.assertGreaterEqual(full["lit"], 99)

    def test_midnight_sun_and_polar_night(self):
        tromso = {"name": "Tromsø", "latitude": 69.65, "longitude": 18.96}
        self.assertEqual(dv.sky(date(2026, 6, 21), tromso)["polar"], "day")
        self.assertEqual(dv.sky(date(2026, 12, 21), tromso)["polar"], "night")

    def test_moon_only_without_a_place(self):
        out = dv.sky(DAY, None)
        self.assertIsNone(out["place"])
        self.assertIn("name", out["moon"])


class Images(unittest.TestCase):
    def test_kinds_and_sizes(self):
        self.assertEqual(dv._image_kind(PNG), ("png", 514, 596))
        self.assertEqual(dv._image_kind(b"GIF89a\x10\x00\x20\x00" + b"\x00" * 10), ("gif", 16, 32))
        jpg = b"\xff\xd8\xff\xe0\x00\x04ab\xff\xc0\x00\x11\x08\x01\x2c\x02\x58" + b"\x00" * 20
        self.assertEqual(dv._image_kind(jpg), ("jpg", 600, 300))
        self.assertIsNone(dv._image_kind(b"<html>not a picture</html>"))

    def test_only_known_hosts(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dv, "_get") as get:
            for url in ("https://evil.example/x.png", "http://imgs.xkcd.com/x.png", "file:///etc/passwd"):
                with self.assertRaises(ValueError):
                    dv.save_image(url, Path(tmp))
            get.assert_not_called()

    def test_saved_once(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dv, "_get", return_value=PNG) as get:
            a = dv.save_image("https://imgs.xkcd.com/comics/a.png", Path(tmp))
            b = dv.save_image("https://imgs.xkcd.com/comics/a.png", Path(tmp))
            self.assertEqual(a, b)
            self.assertRegex(a["src"], r"^/diversions/img/[0-9a-f]{40}\.png$")
            self.assertEqual(get.call_count, 1)
            with mock.patch.object(dv, "_get", return_value=b"<html>"):
                with self.assertRaises(ValueError):
                    dv.save_image("https://imgs.xkcd.com/comics/b.png", Path(tmp))


class Settings(unittest.TestCase):
    def test_defaults_and_validation(self):
        self.assertEqual(dv.settings_from({}), dv.DEFAULT)
        val, errs = dv.validate({"comic": "sandra", "show": {"sky": False}})
        self.assertEqual(errs, [])
        self.assertEqual(val["comic"], "sandra")
        self.assertFalse(val["show"]["sky"])
        self.assertTrue(val["show"]["sudoku"])
        self.assertTrue(dv.validate({"comic": "garfield"})[1])
        self.assertTrue(dv.validate({"show": {"sky": "no"}})[1])
        self.assertTrue(dv.validate("xkcd")[1])

    def test_rotation(self):
        seen = {dv.comic_source("rotate", DAY + timedelta(days=i)) for i in range(4)}
        self.assertEqual(seen, {"xkcd", "sandra", "mft", "vintage"})
        self.assertEqual(dv.comic_source("mft", DAY), "mft")


def fake_comic(d, img_dir):
    return {"title": "A strip", "note": None, "alt": None, "link": "https://xkcd.com/1/",
            "image": {"src": "/diversions/img/" + "a" * 40 + ".png", "w": 1, "h": 1},
            "credit": dv._credit("Someone", "CC BY-NC 2.5", None, "https://xkcd.com/", "xkcd")}


def fake_day(d):
    return {"date": "3 December", "events": [{"year": 1910, "text": "Something", "url": None}], "credit": {}}


class Endpoints(ServerTest):
    def setUp(self):
        super().setUp()
        dv._cache.clear()
        self.patches = [mock.patch.dict(dv.COMIC_FETCH, {k: fake_comic for k in dv.COMIC_FETCH}),
                        mock.patch.object(dv, "on_this_day", side_effect=fake_day),
                        mock.patch.object(dv, "picture", side_effect=RuntimeError("offline")),
                        mock.patch.object(dv.sys, "stderr")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        dv._cache.clear()
        super().tearDown()

    def test_the_day(self):
        r, _, d = self.request("/diversions.json?date=" + datetime.now(timezone.utc).date().isoformat())
        self.assertEqual(r.status, 200)
        # the picture's feed is down: the rest still comes
        self.assertEqual(d["order"], ["comic", "sudoku", "words", "onthisday", "sky"])
        self.assertEqual(d["comic"]["source"], "xkcd")
        self.assertEqual(len(d["sudoku"]["puzzle"]), 81)
        self.assertIsNone(d["sky"]["place"])  # no weather location set

    def test_failure_is_not_retried_at_once(self):
        self.request("/diversions.json")
        self.request("/diversions.json")
        self.assertEqual(dv.picture.call_count, 1)

    def test_all_off(self):
        (T.NEWS_DIR / "settings.json").write_text(json.dumps(
            {"diversions": {"comic": "xkcd", "show": {p: False for p in dv.PIECES}}}), "utf-8")
        try:
            _, _, d = self.request("/diversions.json")
            self.assertEqual(d, {"enabled": False})
        finally:
            T.clear_news_dir()

    def test_words(self):
        r, _, d = self.request("/diversions/words.json")
        self.assertEqual(r.status, 200)
        self.assertIn("max-age", r.headers["Cache-Control"])
        self.assertIn("inner", d["words"].split())

    def test_images(self):
        img = T.NEWS_DIR / "diversions" / "img"
        img.mkdir(parents=True, exist_ok=True)
        name = "b" * 40 + ".png"
        (img / name).write_bytes(PNG)
        try:
            r, data, _ = self.request("/diversions/img/" + name)
            self.assertEqual((r.status, data), (200, PNG))
            self.assertEqual(r.headers["Content-Type"], "image/png")
            for bad in ("../settings.json", "%2e%2e/settings.json", "b.png", name + ".html"):
                r, _, _ = self.request("/diversions/img/" + bad)
                self.assertEqual(r.status, 404, bad)
        finally:
            T.clear_news_dir()


class SettingsAndBackup(ServerTest):
    def setUp(self):
        super().setUp()
        with mock.patch("builtins.print"):
            s._ensure_setup_code()
        r, _, _ = self.request("/api/settings/login", "POST", {
            "setup_code": s._setup_code["code"], "new_password": "correct horse"}, H)
        self.assertEqual(r.status, 200)

    def save(self, **extra):
        body = dict({"fetch_ttl_seconds": 1800, "refresh_cooldown_seconds": 600}, **extra)
        return self.request("/api/settings", "POST", body, H)

    def test_saved_and_shown(self):
        _, _, view = self.request("/api/settings")
        self.assertEqual(view["diversions"], dv.DEFAULT)
        self.assertEqual([c[0] for c in view["diversions_options"]["comics"]], list(dv.COMICS))
        r, _, view = self.save(diversions={"comic": "vintage", "show": {"sky": False}})
        self.assertEqual(r.status, 200, view)
        self.assertEqual(view["diversions"]["comic"], "vintage")
        self.assertFalse(view["diversions"]["show"]["sky"])
        # absent: left as it is
        r, _, view = self.save()
        self.assertEqual(view["diversions"]["comic"], "vintage")
        r, _, view = self.save(diversions={"comic": "nope"})
        self.assertEqual(r.status, 400)
        self.assertIn("Choose a comic strip from the list.", view["errors"])

    def test_backup_round_trip(self):
        self.save(diversions={"comic": "mft", "show": {"picture": False, "words": False}})
        _, data, _ = self.request("/api/settings/export")
        self.assertIn(b'comic="mft"', data)
        self.assertIn(b'show="comic sudoku onthisday sky"', data)
        r, _, d = self.request("/api/settings/import", "POST", data,
                               {"X-Daily-Marrow": "1", "Content-Type": "application/xml"})
        self.assertEqual(r.status, 200, d)
        self.assertEqual(d["draft"]["diversions"], {"comic": "mft", "show": {
            "comic": True, "sudoku": True, "words": False, "onthisday": True, "sky": True, "picture": False}})


if __name__ == "__main__":
    unittest.main()
