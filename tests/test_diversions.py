"""Offline tests for diversions.py: dates, puzzles, sky, images and settings."""

from __future__ import annotations

import base64
import hashlib
import sys
import tempfile
import unittest
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import diversions


def png_bytes(width: int = 320, height: int = 200) -> bytes:
    header = b"\x89PNG\r\n\x1a\n"
    ihdr = (
        (13).to_bytes(4, "big")
        + b"IHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x06\x00\x00\x00"
    )
    return header + ihdr + b"\x00" * 16


class DiversionsDateTests(unittest.TestCase):
    def test_pick_date_accepts_only_nearby_iso_dates(self):
        now = datetime(2026, 3, 15, 12, 0, tzinfo=UTC)
        today = date(2026, 3, 15)
        self.assertEqual(diversions.pick_date("2026-03-14", now), date(2026, 3, 14))
        self.assertEqual(diversions.pick_date("2026-03-15", now), today)
        self.assertEqual(diversions.pick_date("2026-03-16", now), date(2026, 3, 16))
        self.assertEqual(diversions.pick_date("2026-03-17", now), today)
        self.assertEqual(diversions.pick_date("2026-03-13", now), today)
        self.assertEqual(diversions.pick_date("not-a-date", now), today)
        self.assertEqual(diversions.pick_date(None, now), today)


class DiversionsPuzzleTests(unittest.TestCase):
    def test_sudoku_is_deterministic_valid_and_matches_weekday_level(self):
        monday = date(2026, 1, 5)
        first = diversions.sudoku(monday)
        again = diversions.sudoku(monday)
        sunday = diversions.sudoku(date(2026, 1, 11))
        self.assertEqual(first, again)
        self.assertEqual(first["level"], "Gentle")
        self.assertEqual(sunday["level"], "Fiendish")
        self.assertEqual(len(first["puzzle"]), 81)
        self.assertEqual(len(first["solution"]), 81)

        solution = [int(c) for c in first["solution"]]
        puzzle = first["puzzle"]
        for idx, ch in enumerate(puzzle):
            self.assertIn(ch, "0123456789")
            if ch != "0":
                self.assertEqual(int(ch), solution[idx])
        for row in range(9):
            self.assertEqual(
                {solution[row * 9 + col] for col in range(9)}, set(range(1, 10))
            )
        for col in range(9):
            self.assertEqual(
                {solution[row * 9 + col] for row in range(9)}, set(range(1, 10))
            )
        for box_row in range(3):
            for box_col in range(3):
                cells = [
                    solution[(box_row * 3 + r) * 9 + box_col * 3 + c]
                    for r in range(3)
                    for c in range(3)
                ]
                self.assertEqual(set(cells), set(range(1, 10)))

    def test_word_game_is_deterministic_and_uses_valid_answer(self):
        day = date(2026, 1, 5)
        first = diversions.word_game(day)
        self.assertEqual(first, diversions.word_game(day))
        self.assertGreaterEqual(first["no"], 1)
        word = base64.b64decode(first["code"]).decode("utf-8")[::-1]
        self.assertRegex(word, r"^[a-z]{5}$")
        self.assertIn(word, set(diversions.valid_words().split()))

    def test_sky_computes_sun_and_moon_for_location(self):
        day = date(2026, 6, 21)
        loc = {
            "name": "London, England, United Kingdom",
            "latitude": 51.5074,
            "longitude": -0.1278,
            "unit": "celsius",
        }
        out = diversions.sky(day, loc)
        self.assertEqual(out["place"], "London")
        self.assertFalse(out["south"])
        self.assertIsInstance(out["sunset"], int)
        self.assertIsInstance(out["sunrise"], int)
        self.assertGreater(out["sunrise"], out["sunset"])
        self.assertGreater(out["daylight"], 0)
        self.assertIsNone(out["polar"])
        moon = out["moon"]
        self.assertTrue(moon["name"])
        self.assertIsInstance(moon["next_full"], int)
        self.assertIsInstance(moon["next_new"], int)
        self.assertGreaterEqual(moon["lit"], 0)
        self.assertLessEqual(moon["lit"], 100)

        no_location = diversions.sky(day, None)
        self.assertIsNone(no_location["place"])
        self.assertIn("moon", no_location)


class DiversionsImageTests(unittest.TestCase):
    def test_img_re_accepts_sha256_and_legacy_hash_names(self):
        name64 = hashlib.sha256(b"https://imgs.xkcd.com/1.png").hexdigest() + ".png"
        name40 = "a" * 40 + ".jpg"
        self.assertTrue(diversions.IMG_RE.match(name64))
        self.assertTrue(diversions.IMG_RE.fullmatch(name64))
        self.assertTrue(diversions.IMG_RE.match(name40))
        self.assertTrue(
            diversions.IMG_RE.fullmatch(
                hashlib.sha256(b"https://imgs.xkcd.com/2.webp").hexdigest() + ".webp"
            )
        )
        self.assertFalse(diversions.IMG_RE.match("a" * 64 + ".svg"))
        self.assertFalse(diversions.IMG_RE.match("a" * 65 + ".png"))
        self.assertFalse(diversions.IMG_RE.match("../" + name64))

    def test_save_image_reuses_existing_file_and_reads_only_prefix(self):
        url = "https://imgs.xkcd.com/comics/test.png"
        name = hashlib.sha256(url.encode()).hexdigest() + ".png"
        original_open = open
        reads: list[int] = []

        class TrackingFile:
            def __init__(self, *args, **kwargs):
                self._fh = original_open(*args, **kwargs)

            def read(self, size=-1):
                reads.append(size)
                return self._fh.read(size)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self._fh.close()
                return False

        with tempfile.TemporaryDirectory() as td:
            img_dir = Path(td)
            (img_dir / name).write_bytes(png_bytes(123, 45) + b"x" * 200000)
            with mock.patch.object(
                diversions, "_get", side_effect=AssertionError("fetch not needed")
            ), mock.patch(
                "builtins.open", side_effect=lambda *a, **k: TrackingFile(*a, **k)
            ):
                result = diversions.save_image(url, img_dir)
        self.assertEqual(result["src"], "/diversions/img/" + name)
        self.assertEqual((result["w"], result["h"]), (123, 45))
        self.assertEqual(reads, [65536])

    def test_save_image_writes_unique_temp_and_validates_image_redirects(self):
        url = "https://imgs.xkcd.com/comics/new.png"
        payload = png_bytes(640, 480)
        captured = {}

        def fake_get(target, limit, validate_redirect=None):
            captured["target"] = target
            captured["limit"] = limit
            captured["validator"] = validate_redirect
            return payload

        with tempfile.TemporaryDirectory() as td:
            img_dir = Path(td)
            with mock.patch.object(diversions, "_get", side_effect=fake_get):
                result = diversions.save_image(url, img_dir)
            name = Path(result["src"]).name
            self.assertRegex(name, r"^[0-9a-f]{64}\.png$")
            self.assertEqual((result["w"], result["h"]), (640, 480))
            self.assertTrue((img_dir / name).is_file())
            self.assertEqual([p.name for p in img_dir.iterdir()], [name])

        validator = captured["validator"]
        self.assertIsNotNone(validator)
        self.assertTrue(validator("https://imgs.xkcd.com/other.png"))
        self.assertFalse(validator("http://imgs.xkcd.com/other.png"))
        self.assertFalse(validator("https://evil.example/other.png"))

    def test_save_image_rejects_disallowed_redirects_and_urls(self):
        handler = diversions._ValidatingRedirectHandler(
            lambda target: target.startswith("https://imgs.xkcd.com/")
        )
        req = urllib.request.Request("https://imgs.xkcd.com/start.png")
        with self.assertRaises(ValueError):
            handler.redirect_request(
                req, None, 302, "Found", {}, "https://evil.example/steal.png"
            )
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                diversions.save_image("http://imgs.xkcd.com/a.png", Path(td))
            with self.assertRaises(ValueError):
                diversions.save_image("https://evil.example/a.png", Path(td))


if __name__ == "__main__":
    unittest.main()
