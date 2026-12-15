"""Daily Marrow -- Diversions: the comic, puzzles and features at the foot of
the front page.

Everything here is made for one calendar day. The puzzles (sudoku and the
five-letter word game) are worked out from the date alone, so every reader
gets the same ones. The comic, "On this day" and the picture of the day come
from their publishers' own feeds, fetched by the server and shared, with
images saved under NEWS_DIR so readers' browsers only ever talk to this
server. "Sky tonight" is calculated here, from the weather location.

Pure stdlib.
"""

import base64
import hashlib
import html
import json
import math
import os
import random
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from datetime import date as Date
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "assets" / "words"

UA = "DailyMarrow/1.0 (self-hosted news reader; python-urllib)"
TIMEOUT = 15
MAX_JSON = 2 * 1024 * 1024
MAX_PAGE = 2 * 1024 * 1024
MAX_IMAGE = 8 * 1024 * 1024
RETRY = 5 * 60            # after a failed fetch, wait this long before trying again
IMG_KEEP_DAYS = 21        # saved images older than this are deleted
EPOCH = Date(2026, 1, 1)  # day 0 for the puzzles' numbering

PIECES = ("comic", "sudoku", "words", "onthisday", "sky", "picture")
PIECE_NAMES = {"comic": "Comic strip", "sudoku": "Sudoku", "words": "Five-letter word",
               "onthisday": "On this day", "sky": "Sky tonight", "picture": "Picture of the day"}
COMICS = ("xkcd", "sandra", "mft", "vintage", "rotate")
COMIC_NAMES = {"xkcd": "xkcd", "sandra": "Sandra and Woo", "mft": "Mini Fantasy Theater",
               "vintage": "Vintage funnies", "rotate": "A different one each day"}
DEFAULT = {"comic": "xkcd", "show": dict.fromkeys(PIECES, True)}

# images are only ever fetched from these hosts, over https
IMAGE_HOSTS = ("imgs.xkcd.com", "www.sandraandwoo.com", "www.peppercarrot.com",
               "upload.wikimedia.org", "thumb.wikimedia.org")


# ------------------------------------------------------------------ settings

def settings_from(data):
    """settings.json -> the Diversions choices, defaults filled in."""
    raw = data.get("diversions") if isinstance(data, dict) else None
    out = {"comic": DEFAULT["comic"], "show": dict(DEFAULT["show"])}
    if isinstance(raw, dict):
        if raw.get("comic") in COMICS:
            out["comic"] = raw["comic"]
        show = raw.get("show")
        if isinstance(show, dict):
            for p in PIECES:
                if isinstance(show.get(p), bool):
                    out["show"][p] = show[p]
    return out


def validate(raw):
    """Settings-page choice -> (value to save, errors)."""
    if not isinstance(raw, dict):
        return None, ["Diversions settings are not valid."]
    errors = []
    if raw.get("comic", DEFAULT["comic"]) not in COMICS:
        errors.append("Choose a comic strip from the list.")
    show = raw.get("show", {})
    if not isinstance(show, dict) or any(not isinstance(show.get(p, True), bool) for p in PIECES):
        errors.append("Diversions on/off switches are not valid.")
    if errors:
        return None, errors
    return settings_from({"diversions": raw}), []


# --------------------------------------------------------------------- dates

def pick_date(q, now=None):
    """The reader's own date (?date=YYYY-MM-DD), so puzzles turn over at their
    midnight. Only dates within a day of UTC's are taken: that covers every
    time zone, and nobody can ask for next week's answers."""
    today = (now or datetime.now(UTC)).date()
    try:
        d = Date.fromisoformat(q)
    except (TypeError, ValueError):
        return today
    return d if abs((d - today).days) <= 1 else today


def day_number(d):
    return (d - EPOCH).days


def _rng(kind, d):
    return random.Random(f"{kind}:{d.isoformat()}")


# -------------------------------------------------------------------- sudoku

_BOX = [(i // 27) * 3 + (i % 9) // 3 for i in range(81)]
LEVELS = ["Gentle", "Easy", "Moderate", "Moderate", "Tricky", "Hard", "Fiendish"]  # Mon..Sun
CLUES = [38, 35, 32, 30, 28, 26, 25]


def _solve(grid, limit=2, rng=None):
    """Count solutions of an 81-cell grid (0 = empty), stopping at `limit`.
    With `rng`, fills `grid` in place with one random solution."""
    rows, cols, boxes = [0] * 9, [0] * 9, [0] * 9
    for i, v in enumerate(grid):
        if v:
            b = 1 << v
            rows[i // 9] |= b
            cols[i % 9] |= b
            boxes[_BOX[i]] |= b
    empties = [i for i, v in enumerate(grid) if not v]
    found = [0]

    def rec():
        best, best_m, best_n = -1, 0, 10
        for i in empties:
            if grid[i]:
                continue
            m = ~(rows[i // 9] | cols[i % 9] | boxes[_BOX[i]]) & 0x3FE
            n = (m).bit_count()
            if n < best_n:
                best, best_m, best_n = i, m, n
                if n <= 1:
                    break
        if best < 0:
            found[0] += 1
            return found[0] >= limit
        if best_n == 0:
            return False
        vals = [v for v in range(1, 10) if best_m >> v & 1]
        if rng:
            rng.shuffle(vals)
        r, c, x = best // 9, best % 9, _BOX[best]
        for v in vals:
            b = 1 << v
            grid[best] = v
            rows[r] |= b
            cols[c] |= b
            boxes[x] |= b
            if rec():
                if rng:
                    return True  # keep the filled grid
                grid[best] = 0
                rows[r] &= ~b
                cols[c] &= ~b
                boxes[x] &= ~b
                return True
            grid[best] = 0
            rows[r] &= ~b
            cols[c] &= ~b
            boxes[x] &= ~b
        return False

    rec()
    return found[0]


def sudoku(d):
    """The day's puzzle: one solution, harder as the week goes on."""
    rng = _rng("sudoku", d)
    solution = [0] * 81
    _solve(solution, limit=1, rng=rng)
    puzzle = list(solution)
    target = CLUES[d.weekday()]
    cells = list(range(41))  # with its mirror cell, so the pattern is symmetric
    rng.shuffle(cells)
    clues = 81
    for i in cells:
        j = 80 - i
        if clues - (1 if i == j else 2) < target:
            continue
        a, b = puzzle[i], puzzle[j]
        puzzle[i] = puzzle[j] = 0
        if _solve(list(puzzle)) != 1:
            puzzle[i], puzzle[j] = a, b
        else:
            clues -= 1 if i == j else 2
    # the hardest days need more taken out than mirrored pairs allow
    singles = [i for i in range(81) if puzzle[i]]
    rng.shuffle(singles)
    for i in singles:
        if clues <= target:
            break
        a, puzzle[i] = puzzle[i], 0
        if _solve(list(puzzle)) != 1:
            puzzle[i] = a
        else:
            clues -= 1
    return {"level": LEVELS[d.weekday()], "puzzle": "".join(map(str, puzzle)),
            "solution": "".join(map(str, solution))}


# ---------------------------------------------------------------- word game

def _word_file(name):
    lines = (DATA_DIR / name).read_text("utf-8").split("\n")
    return [w.strip() for w in lines if w.strip() and not w.startswith("#")]


_words_lock = threading.Lock()
_words = {}


def _word_lists():
    with _words_lock:
        if not _words:
            answers = _word_file("words-answers.txt")
            rng = random.Random("daily-marrow-words")
            rng.shuffle(answers)
            _words["answers"] = answers
            _words["valid"] = sorted(set(_word_file("words-valid.txt")) | set(answers))
        return _words


def word_game(d):
    lists = _word_lists()
    n = day_number(d)
    word = lists["answers"][n % len(lists["answers"])]
    # not secret, just not readable at a glance in the page's network log
    return {"no": n + 1, "code": base64.b64encode(word[::-1].encode()).decode()}


def valid_words():
    """Every word the game accepts, as one space-separated string."""
    return " ".join(_word_lists()["valid"])


# ---------------------------------------------------------------- sky tonight

def _jd(ts):
    return ts / 86400.0 + 2440587.5


def _ts(jd):
    return (jd - 2440587.5) * 86400.0


def _sun(d, lat, lon):
    """Sunrise and sunset (unix time) on local date d at lat/lon, from the
    standard sunrise equation (good to a minute or two). Returns
    (rise, set, None), or (None, None, "day"|"night") when the sun does
    not rise or set."""
    rad = math.radians
    n = (d - Date(2000, 1, 1)).days
    jstar = n - lon / 360.0
    m = (357.5291 + 0.98560028 * jstar) % 360
    c = 1.9148 * math.sin(rad(m)) + 0.02 * math.sin(rad(2 * m)) + 0.0003 * math.sin(rad(3 * m))
    lam = (m + c + 180 + 102.9372) % 360
    transit = 2451545.0 + jstar + 0.0053 * math.sin(rad(m)) - 0.0069 * math.sin(rad(2 * lam))
    sin_d = math.sin(rad(lam)) * math.sin(rad(23.4397))
    cos_d = math.cos(math.asin(sin_d))
    cos_w = (math.sin(rad(-0.833)) - math.sin(rad(lat)) * sin_d) / (math.cos(rad(lat)) * cos_d)
    if cos_w < -1:
        return None, None, "day"
    if cos_w > 1:
        return None, None, "night"
    w = math.degrees(math.acos(cos_w))
    return _ts(transit - w / 360.0), _ts(transit + w / 360.0), None


SYNODIC = 29.530588861


def _moon_event(k):
    """Meeus, Astronomical Algorithms ch. 49: the instant (JDE) of new moon
    (k whole) or full moon (k + 0.5), with the main periodic terms."""
    rad = math.radians
    t = k / 1236.85
    jde = (2451550.09766 + SYNODIC * k + 0.00015437 * t * t - 0.00000015 * t ** 3
           + 0.00000000073 * t ** 4)
    e = 1 - 0.002516 * t - 0.0000074 * t * t
    m = rad(2.5534 + 29.10535670 * k - 0.0000014 * t * t)
    mp = rad(201.5643 + 385.81693528 * k + 0.0107582 * t * t)
    f = rad(160.7108 + 390.67050284 * k - 0.0016118 * t * t)
    om = rad(124.7746 - 1.56375588 * k + 0.0020672 * t * t)
    full = abs(k - math.floor(k) - 0.5) < 1e-6
    if full:
        terms = [(-0.40614, mp), (0.17302 * e, m), (0.01614, 2 * mp), (0.01043, 2 * f),
                 (0.00734 * e, mp - m), (-0.00515 * e, mp + m), (0.00209 * e * e, 2 * m),
                 (-0.00111, mp - 2 * f), (-0.00057, mp + 2 * f), (0.00056 * e, 2 * mp + m),
                 (-0.00042, 3 * mp), (0.00042 * e, m + 2 * f), (0.00038 * e, m - 2 * f),
                 (-0.00024 * e, 2 * mp - m), (-0.00017, om)]
    else:
        terms = [(-0.40720, mp), (0.17241 * e, m), (0.01608, 2 * mp), (0.01039, 2 * f),
                 (0.00739 * e, mp - m), (-0.00514 * e, mp + m), (0.00208 * e * e, 2 * m),
                 (-0.00111, mp - 2 * f), (-0.00057, mp + 2 * f), (0.00056 * e, 2 * mp + m),
                 (-0.00042, 3 * mp), (0.00042 * e, m + 2 * f), (0.00038 * e, m - 2 * f),
                 (-0.00024 * e, 2 * mp - m), (-0.00017, om)]
    return jde + sum(a * math.sin(x) for a, x in terms)


def _next_moons(ts):
    """The next new and full moons after unix time ts (TT ~ UTC to a minute)."""
    k0 = math.floor((_jd(ts) - 2451550.09766) / SYNODIC) - 1
    out = {}
    for i in range(8):
        k = k0 + i * 0.5
        when = _ts(_moon_event(k))
        name = "full" if i % 2 else "new"
        if when > ts and name not in out:
            out[name] = when
    return out


def _moon_phase(ts):
    """Age (days since new), lit fraction and a name, at unix time ts."""
    k = math.floor((_jd(ts) - 2451550.09766) / SYNODIC) + 1
    while _ts(_moon_event(k)) > ts:
        k -= 1
    age = (ts - _ts(_moon_event(k))) / 86400.0
    lit = (1 - math.cos(2 * math.pi * age / SYNODIC)) / 2
    if age < 1 or age > SYNODIC - 1:
        name = "New moon"
    elif abs(age - SYNODIC / 4) <= 1:
        name = "First quarter"
    elif abs(age - SYNODIC / 2) <= 1:
        name = "Full moon"
    elif abs(age - 3 * SYNODIC / 4) <= 1:
        name = "Last quarter"
    elif age < SYNODIC / 4:
        name = "Waxing crescent"
    elif age < SYNODIC / 2:
        name = "Waxing gibbous"
    elif age < 3 * SYNODIC / 4:
        name = "Waning gibbous"
    else:
        name = "Waning crescent"
    return {"name": name, "age": round(age, 1), "lit": round(lit * 100),
            "waxing": age < SYNODIC / 2}


def sky(d, loc):
    """Sunset tonight, sunrise tomorrow and the moon, for the weather
    location (moon only without one). Times are unix seconds: the page
    shows them in the reader's own time zone."""
    out: dict = {"place": None}
    lon = loc["longitude"] if loc else 0.0
    # "tonight" is about 9 pm local mean time at the place
    evening = datetime(d.year, d.month, d.day, 21, tzinfo=UTC).timestamp() - lon / 15.0 * 3600
    if loc:
        lat = loc["latitude"]
        rise, sset, polar = _sun(d, lat, lon)
        rise2, _, polar2 = _sun(d + timedelta(days=1), lat, lon)
        out.update(place=loc["name"].split(",")[0].strip(), south=lat < 0,
                   sunset=round(sset) if sset else None,
                   sunrise=round(rise2) if rise2 else None,
                   polar=polar or polar2,
                   daylight=round((sset - rise) / 60) if rise and sset else None)
    moon = _moon_phase(evening)
    nxt = _next_moons(evening - 12 * 3600)
    moon["next_full"] = round(nxt["full"])
    moon["next_new"] = round(nxt["new"])
    out["moon"] = moon
    return out


# ------------------------------------------------------------------- network

class _ValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that validates every hop before following it."""

    def __init__(self, validator):
        super().__init__()
        self._validator = validator

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if self._validator is not None and not self._validator(target):
            raise ValueError(f"redirect target not allowed: {target}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _get(url, limit, validate_redirect=None):
    def _default_validator(target):
        parts = urllib.parse.urlparse(target)
        return parts.scheme in ("http", "https") and bool(parts.hostname)

    validator = validate_redirect or _default_validator
    opener = urllib.request.build_opener(_ValidatingRedirectHandler(validator))
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})  # noqa: S310
    with opener.open(req, timeout=TIMEOUT) as r:  # noqa: S310
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("response too large")
    return data


def _get_json(url):
    try:
        return json.loads(_get(url, MAX_JSON).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid JSON from {url}: {exc}") from exc


def _get_page(url):
    return _get(url, MAX_PAGE).decode("utf-8", "replace")


def _text(s, limit=400):
    s = html.unescape(re.sub(r"<[^>]+>", "", s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"


# --------------------------------------------------------------- image store

IMG_RE = re.compile(r"^[0-9a-f]{40,64}\.(png|jpg|gif|webp)$")
_img_lock = threading.Lock()
_pruned = [None]


def _image_kind(b):
    """(extension, width, height) from the file's own header; None if it is
    not a picture we serve."""
    if b[:8] == b"\x89PNG\r\n\x1a\n" and len(b) > 24:
        return "png", int.from_bytes(b[16:20], "big"), int.from_bytes(b[20:24], "big")
    if b[:6] in (b"GIF87a", b"GIF89a") and len(b) > 10:
        return "gif", int.from_bytes(b[6:8], "little"), int.from_bytes(b[8:10], "little")
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp", None, None
    if b[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(b):
            if b[i] != 0xFF:
                i += 1
                continue
            mark = b[i + 1]
            if mark in (0xD8, 0x01) or 0xD0 <= mark <= 0xD7:
                i += 2
                continue
            seg = int.from_bytes(b[i + 2:i + 4], "big")
            if 0xC0 <= mark <= 0xCF and mark not in (0xC4, 0xC8, 0xCC):
                return "jpg", int.from_bytes(b[i + 7:i + 9], "big"), int.from_bytes(b[i + 5:i + 7], "big")
            i += 2 + seg
        return "jpg", None, None
    return None


def save_image(url, img_dir):
    """Fetch a picture from one of IMAGE_HOSTS into img_dir (once) ->
    {"src", "w", "h"} for the page."""
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or u.hostname not in IMAGE_HOSTS:
        raise ValueError(f"image host not allowed: {u.hostname}")
    name = hashlib.sha256(url.encode()).hexdigest()
    with _img_lock:
        for ext in ("png", "jpg", "gif", "webp"):
            p = img_dir / (f"{name}.{ext}")
            if p.is_file():
                with open(p, "rb") as fh:
                    kind = _image_kind(fh.read(65536))
                return {"src": "/diversions/img/" + p.name,
                        "w": kind[1] if kind else None, "h": kind[2] if kind else None}

    def _image_redirect_ok(target):
        parts = urllib.parse.urlparse(target)
        return parts.scheme == "https" and parts.hostname in IMAGE_HOSTS

    data = _get(url, MAX_IMAGE, validate_redirect=_image_redirect_ok)
    kind = _image_kind(data)
    if not kind:
        raise ValueError(f"not a picture: {url}")
    img_dir.mkdir(parents=True, exist_ok=True)
    p = img_dir / (f"{name}.{kind[0]}")
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    tmp.write_bytes(data)
    tmp.replace(p)
    return {"src": "/diversions/img/" + p.name, "w": kind[1], "h": kind[2]}


def prune_images(img_dir, today):
    """Once a day, delete saved pictures nobody has needed for a while."""
    with _img_lock:
        if _pruned[0] == today or not img_dir.is_dir():
            return
        _pruned[0] = today
        cutoff = time.time() - IMG_KEEP_DAYS * 86400
        for p in img_dir.iterdir():
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass


# -------------------------------------------------------------------- comics

def _credit(by, licence, licence_url, home, home_name):
    return {"by": by, "licence": licence, "licence_url": licence_url,
            "home": home, "home_name": home_name}


def comic_xkcd(d, img_dir):
    info = _get_json("https://xkcd.com/info.0.json")
    num = int(info["num"])
    return {"title": _text(info.get("safe_title") or info.get("title"), 120),
            "note": _text(info.get("alt"), 600), "alt": _text(info.get("transcript"), 1500) or None,
            "link": f"https://xkcd.com/{num}/", "image": save_image(info["img"], img_dir),
            "credit": _credit("Randall Munroe", "CC BY-NC 2.5",
                              "https://creativecommons.org/licenses/by-nc/2.5/", "https://xkcd.com/", "xkcd")}


_SANDRA_STRIP = re.compile(r'href="(https://www\.sandraandwoo\.com/\d{4}/\d\d/\d\d/(\d{4})-[^"]+/)"')


def _sandra_archive():
    page = _get_page("https://www.sandraandwoo.com/archive/")
    seen, out = set(), []
    for url, num in _SANDRA_STRIP.findall(page):
        if num not in seen:
            seen.add(num)
            out.append(url)
    if len(out) < 100:
        raise ValueError("archive page has changed")
    return sorted(out)


def comic_sandra(d, img_dir):
    # the strip is on a break, so each day brings one from its archive
    strips = cached(("sandra-archive",), _sandra_archive, ttl=7 * 86400)
    if not strips:
        raise ValueError("no archive")
    url = strips[_rng("sandra", d).randrange(len(strips))]
    page = _get_page(url)
    m = re.search(r'<div id="comic">.*?<img src="([^"]+)"[^>]*alt="([^"]*)"', page, re.DOTALL)
    if not m:
        raise ValueError(f"no strip on {url}")
    title = re.sub(r"^\[\d+\]\s*", "", html.unescape(m.group(2))).strip()
    return {"title": title[:120], "note": None, "alt": None, "link": url,
            "image": save_image(urllib.parse.urljoin(url, m.group(1)), img_dir),
            "credit": _credit("Oliver Knörzer (story) and Puri Andini (art)", "CC BY-NC-ND 3.0",
                              "https://creativecommons.org/licenses/by-nc-nd/3.0/",
                              "https://www.sandraandwoo.com/", "sandraandwoo.com")}


MFT_LIST = "https://www.peppercarrot.com/en/webcomics/miniFantasyTheater.html"
MFT_PAGE = "https://www.peppercarrot.com/en/miniFantasyTheater/%03d.html"


def _mft_latest():
    page = _get_page(MFT_LIST)
    nums = [int(n) for n in re.findall(r"/en/miniFantasyTheater/(\d{3})\.html", page)]
    if not nums:
        raise ValueError("listing has changed")
    return max(nums)


def comic_mft(d, img_dir):
    latest = cached(("mft-latest", d), _mft_latest)
    if not latest:
        raise ValueError("no listing")
    page = _get_page(MFT_PAGE % latest)
    pub = re.search(r"Published on (\d{4}-\d\d-\d\d)", page)
    num = latest
    # a new strip has its day (and the next); otherwise one from the archive
    if not pub or not 0 <= (d - Date.fromisoformat(pub.group(1))).days <= 1:
        num = _rng("mft", d).randint(1, latest)
        page = _get_page(MFT_PAGE % num)
    m = re.search(r'<img src="(https://www\.peppercarrot\.com/0_sources/miniFantasyTheater/low-res/'
                  r'en_\d{3}_miniFantasyTheater\.jpg)"[^>]*alt="([^"]*)"', page)
    if not m:
        raise ValueError(f"no strip on episode {num}")
    t = re.search(r"<title>\s*([^<]+?)\s*</title>", page)
    title = html.unescape(t.group(1)).split(" - ")[0].strip() if t else f"Episode {num}"
    return {"title": title[:120], "note": None, "alt": _text(m.group(2), 1500) or None,
            "link": MFT_PAGE % num, "image": save_image(m.group(1), img_dir),
            "credit": _credit("David Revoy", "CC BY-SA 4.0", "https://creativecommons.org/licenses/by-sa/4.0/",
                              "https://www.peppercarrot.com/", "peppercarrot.com")}


# Hand-picked strips on Wikimedia Commons, all published in the US in 1930
# or earlier. Each one's licence is checked again when it is shown.
VINTAGE = [
    "Mutt and Jeff - motorcycle cop.jpg", "Mr. A. Mutt Starts in to Play the Races 1907.jpg",
    "Mutt and Jeff Original comic strip.JPG", "Mutt and Jeff 1924 01 02.jpg", "Mutt and Jeff 1916 Strip.jpg",
    "Mutt and Jeff 1917 Strip.jpg", "Mutt and Jeff 1910s Strip.jpg", "Mutt and Jeff 1919 Strip.jpg",
    "Mutt and Jeff 1926 Strip (Calvin Coolidge).jpg", "Mutt and Jeff 1918 Strip.jpg",
    "Mutt and Jeff 1917 Strip 02.jpg", "Mutt and Jeff 1912 Strip.jpg", "Mutt and Jeff 1910s Strip 02.jpg",
    "Mutt and Jeff 1927 Strip.jpg", "Mutt and Jeff Strip 1924 01.jpg", "Mutt and Jeff Strip 1924 02.jpg",
    "Mutt and Jeff Strip 1927 02.jpg", "Mutt and Jeff Strip 1926 02.jpg", "Mutt and Jeff - dated 9-26-24.jpg",
    "Mutt and Jeff - 1922 Strip.jpg", "Mutt and Jeff - Strip dated 12-15-26.jpg",
    "Mutt and Jeff - Strip dated 10-9-24.jpg", "Mutt and Jeff - 1912 Strip.jpg",
    "Mutt and Jeff - Strip dated 7-3-24.jpg", "Mutt and Jeff - 1925 strip.jpg",
    "Mutt and Jeff - dated 4-25-23.jpg", "Mutt and Jeff - dated 7-1-22.jpg", "Mutt and Jeff - dated 12-7-23.jpg",
    "Krazy Kat 1916-04-30.jpg", "Krazy Kat 1916-05-14.jpg", "Krazy Kat 1916-05-28.jpg",
    "Krazy Kat 1916-07-22.jpg", "Krazy Kat 1916-06-11.jpg", "Krazy Kat 1916-07-09.jpg",
    "Krazy Kat 1918-05-05.jpg", "Krazy Kat 1918-09-07.png", "Krazy Kat 1918-09-04.png",
    "Krazy Kat 1922-06-25 hand-colored.jpg", "Krazy Kat 1917-11-18 original.jpg",
    "Krazy Kat 1916-08-06 original.jpg", "Krazy Kat 1917-11-04 original.jpg",
    "Krazy Kat 1917-12-30 original.jpg", "Krazy Kat 1918-12-17 original.jpg",
    "Krazy Kat 1918-10-13 original.jpg", "Krazy Kat 1919-12-21 original.jpg",
    "Krazy Kat 1920-09-05 original.jpg", "Krazy Kat 1920-10-15 original.jpg",
    "Krazy Kat 1921-03-20 original.jpg", "Krazy Kat 1921-11-20 original.jpg",
    "Krazy Kat 1922-04-02 original.jpg", "Krazy Kat 1922-10-08 original.jpg", "Krazy Kat 1917-12-24.png",
    "Krazy Kat by Herriman 1921 - Top Hat.jpg", "Krazy Kat 8 Feb 1922 - Bootleggers.jpg",
    "Krazy Kat 18 Dec 1919.jpg", "Krazy Kat 3 August 1919.jpg", "New Year 1919 Krazy Kat.jpg",
    "Krazy Kat Spanish Flu 1918.jpg",
    "Gasoline Alley - Walt Isn't Sold On The Proposition (July 8, 1925).jpg",
    "Gasoline Alley 1921 Thanksgiving.png",
] + [f"Little Nemo 1906-{md}.jpg" for md in ["01-07", "01-14", "01-21", "02-04", "02-11", "02-25", "03-04", "03-18", "03-25", "04-01", "04-08", "04-15", "04-22", "04-29", "05-06", "05-13", "05-20", "05-27", "06-03", "06-10", "06-24", "07-01", "07-08", "07-15", "07-22", "07-29", "08-05", "08-12", "08-19", "08-26", "09-02", "09-09", "09-16", "09-23", "09-30", "10-07", "10-14", "10-21", "10-28", "11-04", "11-11", "11-18", "11-25", "12-02", "12-09", "12-16", "12-23", "12-30"]]


def _vintage_title(name):
    t = re.sub(r"\.(jpe?g|png|gif)$", "", name, flags=re.IGNORECASE)
    t = re.sub(r"^Little Nemo (\d{4})-(\d\d)-(\d\d)$",
               lambda m: "Little Nemo in Slumberland, {}".format(Date(int(m.group(1)), int(m.group(2)),
                                                                 int(m.group(3))).strftime("%d %B %Y").lstrip("0")), t)
    return t.replace(" original", "").replace(" hand-colored", " (hand-coloured)")


def comic_vintage(d, img_dir):
    order = list(VINTAGE)
    random.Random("daily-marrow-vintage").shuffle(order)
    start = day_number(d) % len(order)
    for name in (order[(start + i) % len(order)] for i in range(3)):
        q = urllib.parse.urlencode({
            "action": "query", "format": "json", "formatversion": "2", "titles": "File:" + name,
            "prop": "imageinfo", "iiprop": "url|extmetadata", "iiurlwidth": "1600",
            "iiextmetadatafilter": "LicenseShortName|Artist"})
        pages = _get_json("https://commons.wikimedia.org/w/api.php?" + q).get("query", {}).get("pages", [])
        info = (pages[0].get("imageinfo") or [None])[0] if pages else None
        if not info:
            continue
        meta = info.get("extmetadata", {})
        licence = _text(meta.get("LicenseShortName", {}).get("value"), 60)
        if "public domain" not in licence.lower():
            continue
        return {"title": _vintage_title(name), "note": None, "alt": None, "link": info["descriptionurl"],
                "image": save_image(info.get("thumburl") or info["url"], img_dir),
                "credit": _credit(_text(meta.get("Artist", {}).get("value"), 120) or None, "Public domain",
                                  None, info["descriptionurl"], "Wikimedia Commons")}
    raise ValueError("no public-domain strip found")


COMIC_FETCH = {"xkcd": comic_xkcd, "sandra": comic_sandra, "mft": comic_mft, "vintage": comic_vintage}
ROTATION = ("xkcd", "sandra", "mft", "vintage")


def comic_source(choice, d):
    return ROTATION[day_number(d) % len(ROTATION)] if choice == "rotate" else choice


# ---------------------------------------------------- Wikipedia: day & picture

def on_this_day(d):
    raw = _get_json(f"https://en.wikipedia.org/api/rest_v1/feed/onthisday/selected/{d.month:02d}/{d.day:02d}")
    events = []
    for e in raw.get("selected") or []:
        if not isinstance(e, dict) or not isinstance(e.get("year"), int) or not e.get("text"):
            continue
        page = None
        for p in e.get("pages") or []:
            u = ((p.get("content_urls") or {}).get("desktop") or {}).get("page", "")
            if u.startswith("https://en.wikipedia.org/wiki/"):
                page = u
                break
        text = re.sub(r"\s*\((pictured|depicted)\)", "", _text(e["text"], 300))
        events.append({"year": e["year"], "text": text, "url": page})
    if not events:
        raise ValueError("no events")
    events.sort(key=lambda e: e["year"])
    if len(events) > 5:  # five, spread across the centuries
        step = (len(events) - 1) / 4.0
        events = [events[round(i * step)] for i in range(5)]
    return {"date": d.strftime("%d %B").lstrip("0"), "events": events,
            "credit": {"name": "Wikipedia", "licence": "CC BY-SA 4.0",
                       "licence_url": "https://creativecommons.org/licenses/by-sa/4.0/",
                       "url": "https://en.wikipedia.org/wiki/Wikipedia:Selected_anniversaries"}}


def picture(d, img_dir):
    raw = _get_json(f"https://en.wikipedia.org/api/rest_v1/feed/featured/{d.year}/{d.month:02d}/{d.day:02d}")
    img = raw.get("image") or {}
    src = (img.get("thumbnail") or {}).get("source") or ""
    if not src:
        raise ValueError("no picture of the day")
    lic = img.get("license") or {}
    return {"title": _text((img.get("description") or {}).get("text"), 400),
            "image": save_image(src, img_dir),
            "by": _text((img.get("artist") or {}).get("text"), 120) or None,
            "licence": _text(lic.get("type"), 60) or None,
            "licence_url": lic.get("url") if str(lic.get("url", "")).startswith("https://") else None,
            "link": img.get("file_page") if str(img.get("file_page", "")).startswith("https://") else None}


# ---------------------------------------------------------------------- cache

_cache_lock = threading.Lock()
_cache = {}       # key -> {"data", "at", "tried"}
_key_locks = {}


def cached(key, fn, ttl=None):
    """fn()'s answer, kept (for ttl seconds, or for good). A failure is
    retried at most every RETRY seconds; until then the last good answer
    (or None) stands."""
    with _cache_lock:
        lk = _key_locks.setdefault(key, threading.Lock())
    with lk:
        e = _cache.get(key)
        now = time.time()
        if e and e["data"] is not None and (ttl is None or now - e["at"] < ttl):
            return e["data"]
        if e and now - e["tried"] < RETRY:
            return e["data"]
        try:
            data = fn()
            _cache[key] = {"data": data, "at": now, "tried": now}
            return data
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"diversions: {key[0]} failed: {exc}\n")
            _cache[key] = {"data": e["data"] if e else None, "at": e["at"] if e else 0, "tried": now}
            return _cache[key]["data"]


def _forget_old(today):
    """Drop cached days more than two days old."""
    with _cache_lock:
        for key in list(_cache):
            day = next((k for k in key if isinstance(k, Date)), None)
            if day and (today - day).days > 2:
                _cache.pop(key, None)
                _key_locks.pop(key, None)


# ----------------------------------------------------------------------- page

def build(d, choice, loc, img_dir):
    """Everything the front page's Diversions section needs for day d."""
    show = choice["show"]
    if not any(show.values()):
        return {"enabled": False}
    _forget_old(d)
    prune_images(img_dir, d)
    out = {"enabled": True, "date": d.isoformat()}
    jobs = {}
    with ThreadPoolExecutor(max_workers=3) as ex:
        if show["comic"]:
            src = comic_source(choice["comic"], d)
            # xkcd can post during the day; the others are settled once found
            jobs["comic"] = ex.submit(cached, ("comic", d, src), lambda: dict(
                COMIC_FETCH[src](d, img_dir), source=src, source_name=COMIC_NAMES[src]),
                3 * 3600 if src == "xkcd" else None)
        if show["onthisday"]:
            jobs["onthisday"] = ex.submit(cached, ("onthisday", d), lambda: on_this_day(d))
        if show["picture"]:
            jobs["picture"] = ex.submit(cached, ("picture", d), lambda: picture(d, img_dir))
        if show["sudoku"]:
            out["sudoku"] = cached(("sudoku", d), lambda: sudoku(d))
        if show["words"]:
            out["words"] = word_game(d)
        if show["sky"]:
            out["sky"] = sky(d, loc)
        for name, fut in jobs.items():
            out[name] = fut.result()
    out["order"] = [p for p in PIECES if out.get(p)]
    return out
