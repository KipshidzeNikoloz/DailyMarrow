#!/usr/bin/env python3
"""Daily Marrow -- daily news fetcher.

Pulls RSS/Atom feeds (news, Reddit multireddits, YouTube channels, Substack),
normalizes them, and writes $NEWS_DIR/edition.json (default ~/.daily-marrow) for the news site.
Pure stdlib. No AI anywhere.
"""

import argparse
import copy
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

import config
import storage


def default_news_dir(home):
    """~/.daily-marrow, or ~/.hermes/news where an older install keeps its data.

    A folder counts only when it holds settings.json or edition.json, so an
    empty ~/.daily-marrow (made by hand, or by a stray run) does not hide the
    settings and admin password an older install keeps in ~/.hermes/news.
    Keep in step with news_server.default_news_dir.
    """
    new, old = home / ".daily-marrow", home / ".hermes" / "news"

    def has_data(d):
        return (d / "settings.json").is_file() or (d / "edition.json").is_file()

    return old if has_data(old) and not has_data(new) else new


NEWS_DIR = Path(os.environ.get("NEWS_DIR") or default_news_dir(Path.home()))
OUT = NEWS_DIR / "edition.json"
# Written by the settings page (/settings). When it holds a "sections" list,
# that list replaces DEFAULT_SECTIONS below.
SETTINGS = NEWS_DIR / "settings.json"
APP_DIR = Path(__file__).resolve().parent
DEFAULT_FEEDS_PATH = APP_DIR / "default_feeds.json"


def _news_dir():
    return Path(config.NEWS_DIR)


def _legacy_edition_path():
    return _news_dir() / "edition.json"


def _legacy_settings_path():
    return _news_dir() / "settings.json"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36")

YT = "https://www.youtube.com/feeds/videos.xml?channel_id="

# NOTE 2026-11: Reddit retired all unauthenticated RSS/.json feeds on 13 Nov
# 2026 ("no replacement" outside moderated communities), so the r/* sections
# and multireddit sources are gone; selfh.st covers the homelab beat instead.

# Country desks the settings page can switch on and off. Each one is its own
# desk on the front page. (id, title, [(source label, url, max_age_hours), ...], cap)
COUNTRIES = [
    ("australia", "Australia", [
        ("ABC News",        "https://www.abc.net.au/news/feed/51120/rss.xml",   36),
        ("Guardian AU",     "https://www.theguardian.com/australia-news/rss",   36),
        ("Sydney Morning Herald", "https://www.smh.com.au/rss/feed.xml",        36),
        ("SBS News",        "https://www.sbs.com.au/news/topic/australia/feed", 36),
        ("Brisbane Times",  "https://www.brisbanetimes.com.au/rss/feed.xml",    48),
    ], 11),
    ("uk", "United Kingdom", [
        ("BBC UK",          "https://feeds.bbci.co.uk/news/uk/rss.xml",       36),
        ("Guardian UK",     "https://www.theguardian.com/uk-news/rss",        36),
        ("Sky News",        "https://feeds.skynews.com/feeds/rss/uk.xml",     36),
        ("BBC Politics",    "https://feeds.bbci.co.uk/news/politics/rss.xml", 48),
        ("Guardian UK Pol", "https://www.theguardian.com/politics/rss",       48),
    ], 11),
    ("us", "United States", [
        ("NYT US",          "https://rss.nytimes.com/services/xml/rss/nyt/US.xml", 36),
        ("NPR",             "https://feeds.npr.org/1001/rss.xml",                  36),
        ("Guardian US",     "https://www.theguardian.com/us-news/rss",             36),
        ("Politico",        "https://rss.politico.com/politics-news.xml",          36),
    ], 11),
    ("canada", "Canada", [
        ("CBC News",        "https://www.cbc.ca/webfeed/rss/rss-canada", 36),
        ("Globe and Mail",  "https://www.theglobeandmail.com/arc/outboundfeeds/rss/category/canada/", 36),
        ("Global News",     "https://globalnews.ca/canada/feed/",        36),
    ], 10),
    ("india", "India", [
        ("The Hindu",       "https://www.thehindu.com/news/national/feeder/default.rss", 36),
        ("Indian Express",  "https://indianexpress.com/section/india/feed/",             36),
        ("NDTV",            "https://feeds.feedburner.com/ndtvnews-india-news",          36),
    ], 10),
    ("nz", "New Zealand", [
        ("RNZ",             "https://www.rnz.co.nz/rss/national.xml", 48),
        ("NZ Herald",       "https://www.nzherald.co.nz/arc/outboundfeeds/rss/section/nz/?outputType=xml", 48),
        ("Stuff",           "https://www.stuff.co.nz/rss",            48),
    ], 10),
    ("ireland", "Ireland", [
        ("RTÉ News",        "https://www.rte.ie/feeds/rss/?index=/news/", 48),
        ("Irish Times",     "https://www.irishtimes.com/arc/outboundfeeds/rss/category/ireland/", 48),
    ], 10),
]

# Sports the settings page can switch on and off. They all feed the one Sport
# desk. (id, title, [(source label, url, max_age_hours), ...])
_BBC_SPORT = "https://feeds.bbci.co.uk/sport/%s/rss.xml"
_GU_SPORT = "https://www.theguardian.com/sport/%s/rss"
_CBS = "https://www.cbssports.com/rss/headlines/%s/"
SPORTS = [
    ("football", "Football", [
        ("BBC Football",      _BBC_SPORT % "football", 36),
        ("Guardian Football", "https://www.theguardian.com/football/rss", 36)]),
    ("cricket", "Cricket", [
        ("BBC Cricket",       _BBC_SPORT % "cricket", 48),
        ("Guardian Cricket",  _GU_SPORT % "cricket", 48),
        ("ESPNcricinfo",      "https://www.espncricinfo.com/rss/content/story/feeds/0.xml", 36)]),
    ("rugby-union", "Rugby union", [
        ("BBC Rugby Union",   _BBC_SPORT % "rugby-union", 48),
        ("Guardian Rugby Union", _GU_SPORT % "rugby-union", 48)]),
    ("rugby-league", "Rugby league", [
        ("BBC Rugby League",  _BBC_SPORT % "rugby-league", 48),
        ("Guardian Rugby League", _GU_SPORT % "rugbyleague", 48)]),
    ("afl", "AFL", [
        ("Guardian AFL",      _GU_SPORT % "afl", 72)]),
    ("tennis", "Tennis", [
        ("BBC Tennis",        _BBC_SPORT % "tennis", 48),
        ("Guardian Tennis",   _GU_SPORT % "tennis", 48)]),
    ("formula-1", "Formula 1", [
        ("BBC F1",            _BBC_SPORT % "formula1", 48),
        ("Guardian F1",       _GU_SPORT % "formulaone", 48),
        ("Autosport F1",      "https://www.autosport.com/rss/f1/news/", 48)]),
    ("golf", "Golf", [
        ("BBC Golf",          _BBC_SPORT % "golf", 48),
        ("Guardian Golf",     _GU_SPORT % "golf", 48)]),
    ("cycling", "Cycling", [
        ("BBC Cycling",       _BBC_SPORT % "cycling", 72),
        ("Guardian Cycling",  _GU_SPORT % "cycling", 72)]),
    ("combat", "Boxing & MMA", [
        ("BBC Boxing",        _BBC_SPORT % "boxing", 72),
        ("Guardian Boxing",   _GU_SPORT % "boxing", 72),
        ("Guardian MMA",      _GU_SPORT % "mma", 72)]),
    ("nba", "Basketball (NBA)", [
        ("CBS Sports NBA",    _CBS % "nba", 36),
        ("Guardian NBA",      _GU_SPORT % "nba", 48)]),
    ("nfl", "American football (NFL)", [
        ("CBS Sports NFL",    _CBS % "nfl", 36),
        ("Guardian NFL",      _GU_SPORT % "nfl", 48)]),
    ("mlb", "Baseball (MLB)", [
        ("CBS Sports MLB",    _CBS % "mlb", 48),
        ("Guardian MLB",      _GU_SPORT % "mlb", 72)]),
    ("nhl", "Ice hockey (NHL)", [
        ("Yahoo Sports NHL",  "https://sports.yahoo.com/nhl/rss/", 48)]),
]
SPORT_DESK = ("sport", "Sport", 14)    # id, title, cap

DEFAULT_COUNTRIES = ("australia", "uk", "us")
DEFAULT_SPORTS = ("football", "cricket", "rugby-union", "tennis", "formula-1")


def _country_desks(ids):
    return [(cid, title, "news", feeds, cap) for cid, title, feeds, cap in COUNTRIES if cid in ids]


def _sport_desk(ids):
    sid, title, cap = SPORT_DESK
    return (sid, title, "news", [f for spid, _, feeds in SPORTS if spid in ids for f in feeds], cap)


# Built-in feed list, used until feeds are saved from the settings page.
# (section id, title, kind, [(source label, url, max_age_hours), ...], cap)
DEFAULT_SECTIONS = [
    ("world", "World", "news", [
        ("BBC World",       "https://feeds.bbci.co.uk/news/world/rss.xml",            36),
        ("Guardian World",  "https://www.theguardian.com/world/rss",                  36),
        ("NYT World",       "https://rss.nytimes.com/services/xml/rss/nyt/World.xml", 36),
    ], 11),
    *_country_desks(DEFAULT_COUNTRIES),
    ("europe", "Europe", "news", [
        ("Guardian Europe", "https://www.theguardian.com/world/europe-news/rss",  48),
        ("Politico EU",     "https://www.politico.eu/feed/",                     48),
        ("DW Europe",       "https://rss.dw.com/rdf/rss-en-eu",                  48),
        ("Euronews",        "https://www.euronews.com/rss?level=theme&name=news", 48),
    ], 10),
    ("mideast", "Middle East", "news", [
        ("Guardian ME",     "https://www.theguardian.com/world/middleeast/rss", 48),
        ("Al Jazeera",      "https://www.aljazeera.com/xml/rss/all.xml",        36),
        ("Middle East Eye", "https://www.middleeasteye.net/rss",                48),
    ], 10),
    ("asia", "Asia", "news", [
        ("CNA",             "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml", 48),
        ("Straits Times",   "https://www.straitstimes.com/news/singapore/rss.xml",                  48),
        ("SCMP",            "https://www.scmp.com/rss/2/feed",                                      48),
        ("Japan Times",     "https://www.japantimes.co.jp/feed/",                                   48),
    ], 10),
    ("tech", "Tech", "news", [
        ("The Verge",       "https://www.theverge.com/rss/index.xml",           48),
        ("Ars Technica",    "https://feeds.arstechnica.com/arstechnica/index",  48),
        ("Wired",           "https://www.wired.com/feed/rss",                   48),
        ("TechCrunch",      "https://techcrunch.com/feed/",                     48),
        ("Engadget",        "https://www.engadget.com/rss.xml",                 48),
        ("BBC Technology",  "https://feeds.bbci.co.uk/news/technology/rss.xml", 48),
        ("Guardian Tech",   "https://www.theguardian.com/uk/technology/rss",    48),
        ("MIT Tech Review", "https://www.technologyreview.com/feed/",           96),
        ("Hacker News",     "https://hnrss.org/frontpage",                      24),
        ("Self-Hosted",     "https://selfh.st/rss/",                            24 * 30),
    ], 12),
    ("entertainment", "Entertainment", "news", [
        ("BBC Arts",           "https://feeds.bbci.co.uk/news/entertainment_and_arts/rss.xml", 48),
        ("Guardian Culture",   "https://www.theguardian.com/culture/rss",                     48),
        ("Variety",            "https://variety.com/feed/",                                   48),
        ("Hollywood Reporter", "https://www.hollywoodreporter.com/feed/",                     48),
        ("Deadline",           "https://deadline.com/feed/",                                  48),
        ("Rolling Stone",      "https://www.rollingstone.com/feed/",                          48),
        ("Pitchfork",          "https://pitchfork.com/feed/feed-news/rss",                    72),
    ], 11),
    ("health", "Health", "news", [
        ("STAT News",       "https://www.statnews.com/feed/",                          96),
        ("BBC Health",      "https://feeds.bbci.co.uk/news/health/rss.xml",            72),
        ("Guardian Health", "https://www.theguardian.com/society/health/rss",          72),
        ("NYT Health",      "https://rss.nytimes.com/services/xml/rss/nyt/Health.xml", 96),
        ("Medical Xpress",  "https://medicalxpress.com/rss-feed/",                     48),
    ], 10),
    _sport_desk(DEFAULT_SPORTS),
    ("watch", "Watch & Listen", "curated", [
        ("Predictive History",     YT + "UC11aHtNnc5bEPLI4jf6mnYg",            24 * 21),
        ("Piers Morgan Uncensored", YT + "UCEa6nGrgN__bRRlQCHLx6dw",           72),
        ("The Rest Is Politics",   YT + "UCg3hvCXDzFq6ZwSNcmZ62YA",            96),
        ("Diary of a CEO",         YT + "UCmsFvSE5HvooT18Tv1iLV2Q",            24 * 10),
        ("Mearsheimer: Offensive Realism", YT + "UCEaoODAZJF5w20lzcX1v03w",    24 * 21),
        ("Predictive History Substack", "https://predictivehistory.substack.com/feed", 24 * 30),
    ], 18),
]


def catalog_json():
    """The country desks and sports the settings page offers as tick-boxes."""
    def feeds(fs):
        return [{"name": n, "url": u, "max_age_hours": a} for n, u, a in fs]
    sid, title, cap = SPORT_DESK
    return {
        "countries": [{"id": cid, "title": t, "cap": c, "feeds": feeds(fs)} for cid, t, fs, c in COUNTRIES],
        "sport_desk": {"id": sid, "title": title, "cap": cap},
        "sports": [{"id": spid, "title": t, "feeds": feeds(fs)} for spid, t, fs in SPORTS],
    }


def sections_to_json(sections):
    """DEFAULT_SECTIONS tuples -> the JSON shape stored in settings.json."""
    return [{"id": sid, "title": title, "kind": kind, "cap": cap,
             "feeds": [{"name": n, "url": u, "max_age_hours": a} for n, u, a in feeds]}
            for sid, title, kind, feeds, cap in sections]


def sections_from_json(data):
    """settings.json sections -> the tuple shape main() works with. Categories
    and feeds switched off on the settings page are left out, and so is a
    category with no feeds left."""
    out = []
    for sec in data:
        # read every field first, so a damaged entry fails even when it is off
        row = (sec["id"], sec["title"], sec.get("kind", "news"), int(sec["cap"]))
        feeds = [(f["name"], f["url"], float(f["max_age_hours"])) for f in sec.get("feeds", [])
                 if f.get("enabled", True) is not False]
        if feeds and sec.get("enabled", True) is not False:
            out.append(row[:3] + (feeds, row[3]))
    if not out:
        raise ValueError("every category or feed is switched off")
    return out


def load_sections():
    """Feeds saved from the settings page, else the built-in defaults."""
    try:
        data = json.loads(_legacy_settings_path().read_text("utf-8"))
    except FileNotFoundError:
        return DEFAULT_SECTIONS
    except Exception as exc:
        print("settings.json unreadable (%s), using built-in feeds" % exc)
        return DEFAULT_SECTIONS
    secs = data.get("sections") if isinstance(data, dict) else None
    if not secs:
        return DEFAULT_SECTIONS
    try:
        return sections_from_json(secs)
    except Exception as exc:
        print("settings.json sections invalid (%s), using built-in feeds" % exc)
        return DEFAULT_SECTIONS


def default_sections_template():
    """Default sections JSON template for newly-created accounts.

    Reads ``default_feeds.json`` next to this module (generated from
    ``sections_to_json(DEFAULT_SECTIONS)``) and falls back to the built-in
    defaults if the file is missing or malformed.
    """
    try:
        data = json.loads(DEFAULT_FEEDS_PATH.read_text("utf-8"))
        secs = data.get("sections") if isinstance(data, dict) else data
        if isinstance(secs, list) and secs:
            # Validate that the template is shaped like normal settings.
            sections_from_json(secs)
            return copy.deepcopy(secs)
    except Exception as exc:
        _ = exc
    return sections_to_json(DEFAULT_SECTIONS)


def load_user_sections(user_id):
    """Per-user section list, defaulting to the default feed template.

    Malformed or unreadable user settings fall back cleanly to the template so
    a refresh always has something valid to work with.
    """
    settings = storage.load_user_settings(user_id)
    secs = settings.get("sections") if isinstance(settings, dict) else None
    if secs:
        try:
            return sections_from_json(secs)
        except Exception as exc:
            print(f"user {user_id} settings sections invalid ({exc}), using defaults")
    try:
        return sections_from_json(default_sections_template())
    except Exception as exc:
        print(f"default feeds template invalid ({exc}), using built-in defaults")
        return DEFAULT_SECTIONS


# Sites the in-page reader leaves alone (video, discussion, code): their links
# open at the source instead. The only copy of this list: the fetcher marks
# each item with it, and the server's /read allowlist calls reader_ok() too.
READER_SKIP_HOSTS = ("reddit.com", "redd.it", "github.com", "youtube.com", "youtu.be",
                     "news.ycombinator.com", "hnrss.org")


def reader_ok(link):
    """True if the in-page reader may open this link (https, not skipped)."""
    if not (link or "").startswith("https://"):
        return False
    host = (urllib.parse.urlparse(link).hostname or "").lower()
    return not any(host == h or host.endswith("." + h) for h in READER_SKIP_HOSTS)


def dedupe_key(link):
    """The same story under different tracking tags: drop every utm_*
    parameter (wherever it sits in the query), the fragment and a trailing
    slash, and lower-case the host."""
    p = urllib.parse.urlsplit(link)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_")]
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"),
                                    urllib.parse.urlencode(query), ""))


TAG_RE = re.compile(r"<[^>]+>")
IMG_RE = re.compile(r"""<img[^>]+src=["']([^"']+)["']""", re.I)
WS_RE = re.compile(r"\s+")


def local(tag):
    return tag.rsplit("}", 1)[-1].lower()


# The biggest feed in the built-in list is well under 1 MB. A feed past this
# (or a gzip bomb) is cut off rather than allowed to eat the fetcher's memory.
MAX_FEED_BYTES = 10 * 1024 * 1024


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(MAX_FEED_BYTES + 1)
    if len(data) > MAX_FEED_BYTES:
        raise ValueError("feed is larger than %d MB" % (MAX_FEED_BYTES // 2**20))
    if data[:2] == b"\x1f\x8b":  # some servers gzip without saying so
        try:
            d = zlib.decompressobj(16 + zlib.MAX_WBITS)
            data = d.decompress(data, MAX_FEED_BYTES + 1)
        except zlib.error as exc:
            raise ValueError("bad gzip data: %s" % exc) from exc
        if len(data) > MAX_FEED_BYTES or d.unconsumed_tail:
            raise ValueError("feed is larger than %d MB unpacked" % (MAX_FEED_BYTES // 2**20))
    return data


# The end of a paragraph, heading, list item or line in a feed's HTML summary
BLOCK_END_RE = re.compile(r"</(?:p|div|li|h[1-6]|blockquote|dd|dt|tr)\s*>|<br\s*/?>", re.I)
# Text that already ends a sentence, allowing for closing quotes and brackets
SENTENCE_END_RE = re.compile(r"[.!?…:;][\"'’”)\]]*$")


def strip_html(text, limit=300):
    if not text:
        return ""
    # Blocks are joined into one line of text. A standfirst sent as its own
    # paragraph often has no full stop (the Guardian's never do), which would
    # run it into the next sentence, so add one where it is missing.
    parts = []
    for block in BLOCK_END_RE.split(text):
        block = WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", block))).strip()
        if not block:
            continue
        if parts and not SENTENCE_END_RE.search(parts[-1]):
            parts[-1] += "."
        parts.append(block)
    text = " ".join(parts)
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "\u2026"
    return text


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        return parsedate_to_datetime(s)
    except Exception:
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None


def _looks_like_image(u):
    base = (u or "").split("?")[0].lower()
    return base.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp")) or "/img/" in base


def pick_image(el):
    """Best-effort image: media:thumbnail / media:content / image enclosure.

    Some outlets (Guardian, Ars) ship media:content with only width+url, no
    medium/type -- accept URL evidence too, and prefer the widest rendition.
    """
    cands = []
    for sub in el.iter():
        name = local(sub.tag)
        url = sub.get("url") or sub.get("href")
        if not url:
            continue
        t = (sub.get("type") or "").lower()
        m = (sub.get("medium") or "").lower()
        if m in ("video", "audio") or t.startswith(("video", "audio")):
            continue
        if name == "thumbnail":
            ok = True
        elif name == "content":
            ok = m == "image" or t.startswith("image") or _looks_like_image(url)
        elif name == "enclosure":
            ok = t.startswith("image") or _looks_like_image(url)
        else:
            continue
        if not ok:
            continue
        try:
            w = int(sub.get("width") or 0)
        except (TypeError, ValueError):
            w = 0
        cands.append((w, html.unescape(url)))
    if not cands:
        return ""
    return max(cands, key=lambda c: c[0])[1]


BOILER_RE = re.compile(
    r"(?:\blead image\b|\bcontinue reading\b|\bread more\b|\bskip to (?:main )?content\b"
    r"|\bsign up (?:here )?(?:to|for)\b.*|\bget our daily\b.*\bemail\b.*|\bshare this\b.*"
    r"|\badvertisement\b|\bmost viewed\b.*|\bfor the latest\b.*|\bsubscribe to\b.*\bnewsletter\b.*)",
    re.I | re.S)


def clean_summary(summary, title):
    """Drop scraped boilerplate and a blurb that merely repeats its headline."""
    s = BOILER_RE.split(summary)[0].strip()
    s = re.sub(r"[\s\-\u2013\u2014:;,]+$", "", s)
    t = title.strip().rstrip(".!")
    if t and len(t) > 12 and s.lower().startswith(t.lower()):
        # only the separator after the headline goes; keep the final full stop
        s = s[len(t):].lstrip(" .\u2013\u2014-:")
    if len(s) < 30:
        return ""
    return s


def item_fields(el):
    """Extract fields from an RSS <item> / Atom <entry> element."""
    title = link = alt_link = self_link = date = author = ""
    summary = content = encoded = ""
    video_id = ""
    for child in el:
        name = local(child.tag)
        txt = (child.text or "").strip()
        if name == "title" and not title:
            title = txt
        elif name == "link":
            href = child.get("href")
            if href:
                rel = (child.get("rel") or "alternate").lower()
                if rel == "alternate":
                    alt_link = alt_link or href
                elif rel == "self":
                    self_link = self_link or href
                else:
                    link = link or href
            elif txt and not link:
                link = txt
        elif name in ("pubdate", "published", "updated", "date") and not date:
            date = txt
        elif name in ("description", "summary") and not summary:
            summary = txt
        elif name == "encoded":
            encoded = encoded or txt
        elif name == "content":
            content = content or txt
        elif name == "creator" and not author:
            author = txt
        elif name == "author" and not author:
            for sub in child:
                if local(sub.tag) == "name":
                    author = (sub.text or "").strip()
        elif name == "videoid":
            video_id = txt
        elif name == "category" and not author and child.get("label"):
            author = child.get("label")
    link = alt_link or link or self_link
    image = pick_image(el)
    # standfirst: prefer the short summary, fall back to body content
    for blob in (summary, encoded, content):
        if blob:
            desc = blob
            break
    else:
        desc = ""
    # some outlets only expose the picture inside the body HTML (e.g. Verge)
    if not image:
        for blob in (summary, encoded, content):
            m = IMG_RE.search(blob or "")
            if m:
                image = html.unescape(m.group(1))
                break
    if video_id:
        image = "https://i.ytimg.com/vi/" + video_id + "/hqdefault.jpg"
        if not link:
            link = "https://www.youtube.com/watch?v=" + video_id
    t_clean = strip_html(title, 220)
    return {
        "title": t_clean,
        "link": link,
        "date": parse_date(date),
        "summary": clean_summary(strip_html(desc, 300), t_clean),
        "image": image,
        "author": author,
    }


def parse_feed(data):
    root = ET.fromstring(data)
    items = []
    for el in root.iter():
        if local(el.tag) in ("item", "entry"):
            items.append(item_fields(el))
    return items


def _fetch_raw_items(url, tries=2):
    """Fetch and parse a feed once, returning ``(raw_items, error)``."""
    err = None
    for attempt in range(tries):
        try:
            return parse_feed(fetch(url)), None
        except Exception as exc:  # flaky wires (hnrss resets/times out) deserve one retry
            err = str(exc)
            transient = ("urlopen error" in err or "timed out" in err.lower()
                         or "reset" in err.lower() or "503" in err or "500" in err)
            if attempt + 1 < tries and transient:
                time.sleep(5)
                continue
            return None, err
    return None, err


def _filter_items(source, items, max_age_h, feed_url=None, now=None):
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(hours=max_age_h)
    out = []
    for raw in items or []:
        it = dict(raw)
        if not it.get("title") or not it.get("link"):
            continue
        # the page puts links in href: only web links, never javascript: etc.
        if not it["link"].lower().startswith(("http://", "https://")):
            continue
        d = it.get("date")
        if d is not None:
            if d.tzinfo is None:
                d = d.replace(tzinfo=UTC)
            if d < cutoff or d > now + timedelta(hours=6):
                continue
            it["ts"] = d.timestamp()
            it["published"] = d.isoformat()
        else:
            it["ts"] = 0
            it["published"] = ""
        it.pop("date", None)
        it["source"] = source
        it["reader"] = reader_ok(it["link"])
        if feed_url is not None:
            it["source_feed_url"] = feed_url
        out.append(it)
    return out


def pull(source, url, max_age_h, tries=2):
    raw, err = _fetch_raw_items(url, tries=tries)
    if err:
        return source, [], err
    return source, _filter_items(source, raw, max_age_h, feed_url=url), None


def _fetch_urls(urls):
    """Fetch each unique URL once, concurrently; returns {url: {items, error}}."""
    cache = {}
    urls = list(urls or [])
    if not urls:
        return cache

    def work(url):
        try:
            raw, err = _fetch_raw_items(url)
            return url, raw, err
        except Exception as exc:
            return url, None, f"{type(exc).__name__}: {exc}"

    with ThreadPoolExecutor(max_workers=min(10, max(1, len(urls)))) as ex:
        futs = {ex.submit(work, url): url for url in urls}
        for fut in as_completed(futs):
            url, raw, err = fut.result()
            cache[url] = {"items": raw if raw is not None else [], "error": err}
    return cache


def _fair_interleave(items, cap, group_key=None):
    by_src = {}
    order = []
    for it in items:
        if callable(group_key):
            key = group_key(it)
        elif group_key:
            key = it.get(group_key) or ""
        else:
            abs_info = it.get("abs") if isinstance(it.get("abs"), dict) else {}
            key = (it.get("source") or abs_info.get("show_title")
                   or it.get("show_title") or "")
        if key not in by_src:
            by_src[key] = []
            order.append(key)
        by_src[key].append(it)
    mixed = []
    while any(by_src[k] for k in order) and len(mixed) < cap:
        for key in order:
            if by_src[key]:
                mixed.append(by_src[key].pop(0))
            if len(mixed) >= cap:
                break
    return mixed


def _make_excerpt(text, summary="", limit=350):
    t = WS_RE.sub(" ", text or "").strip()
    if not t:
        t = WS_RE.sub(" ", summary or "").strip()
    if len(t) > limit:
        cut = t[:limit]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        t = cut.rstrip(" .,;:\u2013\u2014-") + "\u2026"
    return t


def _estimate_read_time(word_count, fallback_text=""):
    try:
        wc = int(word_count or 0)
    except (TypeError, ValueError):
        wc = 0
    if wc <= 0:
        wc = len(str(fallback_text or "").split())
    if wc <= 0:
        return 1
    return max(1, round(wc / 220.0))


def _parse_iso_epoch(value):
    if isinstance(value, (int, float)):
        return float(value)
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except Exception:
        try:
            return parsedate_to_datetime(value).timestamp()
        except Exception:
            return None


def _sidecar_prov(sidecar):
    if not isinstance(sidecar, dict):
        return {}
    prov = sidecar.get("provenance")
    return prov if isinstance(prov, dict) else {}


def _sidecar_status(sidecar):
    prov = _sidecar_prov(sidecar)
    return prov.get("status") or (sidecar.get("status") if isinstance(sidecar, dict) else None)


def _cache_hit(sidecar_id, sidecar, now_ts):
    if not isinstance(sidecar, dict):
        return False
    if _sidecar_status(sidecar) not in ("ok", "paywalled", "blocked"):
        return False
    try:
        ttl = float(config.ARTICLE_CACHE_TTL_HOURS) * 3600.0
    except (TypeError, ValueError):
        ttl = 168 * 3600.0
    if ttl <= 0:
        return False
    prov = _sidecar_prov(sidecar)
    ts = _parse_iso_epoch(
        prov.get("fetched_at") or prov.get("extracted_at") or sidecar.get("extracted_at")
    )
    if ts is None:
        try:
            ts = storage.article_sidecar_path(sidecar_id).stat().st_mtime
        except OSError:
            return False
    age = now_ts - ts
    return -300.0 <= age <= ttl


def _make_article_item(it):
    link = it.get("link") or ""
    sid = storage.article_sidecar_id(link)
    published = it.get("published") or ""
    summary = it.get("summary") or ""
    return {
        "id": "art_" + sid[:12],
        "kind": "article",
        "title": it.get("title") or "",
        "source": it.get("source") or "",
        "source_feed_url": it.get("source_feed_url") or "",
        "published_at": published,
        "canonical_url": storage.canonicalize_url(link),
        "summary": summary,
        "excerpt": _make_excerpt(summary, summary),
        "read_time_minutes": _estimate_read_time(0, summary),
        "image_url": it.get("image") or "",
        "reader": bool(it.get("reader")),
        "link": link,
        "published": published,
        "author": it.get("author") or "",
        "ts": it.get("ts", 0),
    }


def _attach_article_sidecar(item, sidecar_id, sidecar, fallback_now):
    prov = _sidecar_prov(sidecar)
    status = prov.get("status") or (sidecar.get("status") if isinstance(sidecar, dict) else None) or "pending"
    extractor_name = prov.get("extractor") or ""
    extracted_at = (prov.get("fetched_at") or prov.get("extracted_at")
                    or (sidecar.get("extracted_at") if isinstance(sidecar, dict) else None)
                    or fallback_now)
    try:
        word_count = int(prov.get("word_count") or 0)
    except (TypeError, ValueError):
        word_count = 0
    if word_count <= 0 and isinstance(sidecar, dict):
        word_count = len(str(sidecar.get("body_text") or "").split())
    item["sidecar"] = {
        "type": "article",
        "id": sidecar_id,
        "status": status,
        "extractor": extractor_name,
        "extracted_at": extracted_at,
        "word_count": word_count,
    }
    body = sidecar.get("body_text") if isinstance(sidecar, dict) else ""
    item["excerpt"] = _make_excerpt(body, item.get("summary") or "")
    item["read_time_minutes"] = _estimate_read_time(
        word_count, body or item.get("summary") or ""
    )


def _normalize_article_sidecar(sidecar_id, url, item, result, status=None):
    res = dict(result) if isinstance(result, dict) else {}
    prov = _sidecar_prov(res)
    prov = dict(prov)
    status = status or prov.get("status") or res.get("status") or "error"
    body_text = res.get("body_text") or ""
    try:
        word_count = int(prov.get("word_count") or 0)
    except (TypeError, ValueError):
        word_count = 0
    if word_count <= 0:
        word_count = len(body_text.split())
    try:
        char_count = int(prov.get("char_count") or len(body_text))
    except (TypeError, ValueError):
        char_count = len(body_text)
    extractor_name = prov.get("extractor") or res.get("extractor") or "unknown"
    canonical = storage.canonicalize_url(url)
    prov.update({
        "status": status,
        "extractor": str(extractor_name),
        "fallback_chain_tried": list(prov.get("fallback_chain_tried") or []),
        "http_status": prov.get("http_status"),
        "content_type": prov.get("content_type") or "",
        "fetched_at": prov.get("fetched_at") or res.get("extracted_at") or storage.now_iso(),
        "word_count": word_count,
        "char_count": char_count,
        "paywall_detected": bool(prov.get("paywall_detected", status == "paywalled")),
        "robots_allowed": bool(prov.get("robots_allowed", status != "blocked")),
        "attempts": int(prov.get("attempts") or 1),
        "next_retry_at": prov.get("next_retry_at"),
        "last_error": prov.get("last_error"),
    })
    res["schema_version"] = int(res.get("schema_version") or 1)
    res["id"] = sidecar_id
    res["canonical_url"] = res.get("canonical_url") or canonical
    res["final_url"] = res.get("final_url") or res.get("canonical_url") or canonical
    res["title"] = res.get("title") or item.get("title") or ""
    res.setdefault("byline", item.get("author") or "")
    res["feed_summary"] = res.get("feed_summary") or item.get("summary") or ""
    res["body_text"] = body_text
    res.setdefault("body_html", "")
    res["provenance"] = prov
    return res


def _make_pending_sidecar(sidecar_id, url, item, last_error=None, attempts=0):
    canonical = storage.canonicalize_url(url)
    return {
        "schema_version": 1,
        "id": sidecar_id,
        "canonical_url": canonical,
        "final_url": canonical,
        "title": item.get("title") or "",
        "byline": item.get("author") or "",
        "feed_summary": item.get("summary") or "",
        "body_text": "",
        "body_html": "",
        "provenance": {
            "status": "pending",
            "extractor": "pending",
            "fallback_chain_tried": [],
            "http_status": None,
            "content_type": "",
            "fetched_at": storage.now_iso(),
            "word_count": 0,
            "char_count": 0,
            "paywall_detected": False,
            "robots_allowed": True,
            "attempts": int(attempts or 0),
            "next_retry_at": None,
            "last_error": last_error,
        },
    }


def _enqueue_article(user_id, sidecar_id, url, item):
    payload = {
        "url": url,
        "sidecar_id": sidecar_id,
        "canonical_url": item.get("canonical_url") or storage.canonicalize_url(url),
        "title": item.get("title") or "",
        "feed_summary": item.get("summary") or "",
        "user_ids": [user_id],
    }
    try:
        storage.enqueue_task({
            "type": "article_extract",
            "payload": payload,
            "user_ids": [user_id],
            "max_attempts": int(config.EXTRACT_MAX_RETRIES),
        })
    except Exception as exc:
        sys.stderr.write(f"could not enqueue article {url}: {exc}\n")


def _extract_one(item):
    url = item.get("link") or item.get("canonical_url") or ""
    sid = storage.article_sidecar_id(url)
    try:
        import extractor
        result = extractor.extract_article(url, item.get("summary") or "")
    except Exception as exc:
        return {
            "item": item, "sidecar_id": sid, "url": url, "status": "pending",
            "result": None, "error": f"{type(exc).__name__}: {exc}",
        }
    if not isinstance(result, dict):
        return {
            "item": item, "sidecar_id": sid, "url": url, "status": "pending",
            "result": None, "error": "extractor returned non-dict",
        }
    prov = _sidecar_prov(result)
    status = prov.get("status") or result.get("status") or "error"
    if status in ("ok", "degraded", "paywalled", "blocked"):
        return {
            "item": item, "sidecar_id": sid, "url": url, "status": status,
            "result": result, "error": None,
        }
    err = prov.get("last_error") or result.get("last_error") or f"extractor status {status}"
    return {
        "item": item, "sidecar_id": sid, "url": url, "status": "pending",
        "result": result, "error": str(err),
    }


def _extract_batch(candidates):
    """Extract up to the item/time budget, returning (outcomes, pending)."""
    budget_items = max(0, int(config.FETCH_EXTRACT_BUDGET_ITEMS))
    budget_seconds = max(0.0, float(config.FETCH_EXTRACT_BUDGET_SECONDS))
    workers = max(1, int(config.EXTRACT_WORKERS))
    if budget_items <= 0 or budget_seconds <= 0 or not candidates:
        return {}, list(candidates)
    to_extract = list(candidates[:budget_items])
    overflow = list(candidates[budget_items:])
    deadline = time.monotonic() + budget_seconds
    outcomes = {}
    future_map = {}
    next_idx = 0
    ex = ThreadPoolExecutor(max_workers=min(workers, max(1, len(to_extract))))
    try:
        while (next_idx < len(to_extract) and len(future_map) < workers
               and time.monotonic() < deadline):
            item = to_extract[next_idx]
            next_idx += 1
            future_map[ex.submit(_extract_one, item)] = item
        while future_map:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            done, _ = wait(list(future_map), timeout=remaining, return_when=FIRST_COMPLETED)
            if not done:
                break
            for fut in done:
                item = future_map.pop(fut)
                try:
                    outcomes[id(item)] = fut.result()
                except Exception as exc:
                    outcomes[id(item)] = {
                        "item": item,
                        "sidecar_id": storage.article_sidecar_id(item.get("link") or ""),
                        "url": item.get("link") or "",
                        "status": "pending",
                        "result": None,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
            while (next_idx < len(to_extract) and len(future_map) < workers
                   and time.monotonic() < deadline):
                item = to_extract[next_idx]
                next_idx += 1
                future_map[ex.submit(_extract_one, item)] = item
    finally:
        for fut in list(future_map):
            fut.cancel()
        ex.shutdown(wait=False, cancel_futures=True)
    pending = [item for item in to_extract if id(item) not in outcomes] + overflow
    return outcomes, pending


def _compute_stats(sections, feed_errors):
    articles_total = articles_ok = articles_degraded = articles_pending = 0
    podcasts_total = podcasts_transcribed = podcasts_pending = 0
    for sec in sections or []:
        is_podcast = sec.get("kind") == "podcasts" or sec.get("id") == "podcasts"
        for item in sec.get("items") or []:
            if not isinstance(item, dict):
                continue
            sc_raw = item.get("sidecar")
            sc = sc_raw if isinstance(sc_raw, dict) else {}
            status = sc.get("status") or item.get("status") or "pending"
            if is_podcast or item.get("kind") == "podcast":
                podcasts_total += 1
                if status == "ok":
                    podcasts_transcribed += 1
                elif status in ("pending", "error", "missing_audio", "too_large"):
                    podcasts_pending += 1
            else:
                articles_total += 1
                if status == "ok":
                    articles_ok += 1
                elif status in ("degraded", "paywalled", "blocked"):
                    articles_degraded += 1
                elif status in ("pending", "error"):
                    articles_pending += 1
    return {
        "articles_total": articles_total,
        "articles_fulltext_ok": articles_ok,
        "articles_full_text_ok": articles_ok,
        "articles_degraded": articles_degraded,
        "articles_pending": articles_pending,
        "podcasts_total": podcasts_total,
        "podcasts_transcribed": podcasts_transcribed,
        "podcasts_pending": podcasts_pending,
        "feeds_failed": len(feed_errors or []),
    }


def _lead_ref(sections):
    for si, sec in enumerate(sections or []):
        if sec.get("kind") == "podcasts":
            continue
        for ii, item in enumerate(sec.get("items") or []):
            if isinstance(item, dict) and item.get("kind") == "article":
                return {"$ref": f"#/sections/{si}/items/{ii}"}
    return None


def _normalize_podcast_cards(cards):
    clean = []
    seen = set()
    for raw in cards or []:
        if not isinstance(raw, dict):
            continue
        card = dict(raw)
        abs_raw = card.get("abs")
        abs_info = abs_raw if isinstance(abs_raw, dict) else {}
        sc_raw = card.get("sidecar")
        sc = dict(sc_raw) if isinstance(sc_raw, dict) else {}
        keys = []
        for k in (card.get("id"), sc.get("id"), card.get("canonical_url"), abs_info.get("episode_id")):
            if k:
                keys.append(str(k))
        if any(k in seen for k in keys):
            continue
        seen.update(keys)
        card.setdefault("kind", "podcast")
        sc.setdefault("type", "podcast")
        if not sc.get("id"):
            sc["id"] = str(card.get("sidecar_id") or card.get("id") or abs_info.get("episode_id") or "")
        sc.setdefault("status", card.get("status") or "pending")
        card["sidecar"] = sc
        if not card.get("id"):
            base = sc.get("id") or card.get("canonical_url") or ""
            card["id"] = "pod_" + (storage.article_sidecar_id(base)[:12] if base else str(len(clean)))
        clean.append(card)
    return clean


def _refresh_user_internal(user_id, sections=None, feed_cache=None):
    now_utc = datetime.now(UTC)
    now_ts = now_utc.timestamp()
    settings = storage.load_user_settings(user_id)
    if sections is None:
        sections = load_user_sections(user_id)
    if feed_cache is None:
        feed_cache = {}
    user_urls = []
    seen_urls = set()
    for _sec_id, _title, _kind, feeds, _cap in sections:
        for _source, url, _age in feeds:
            if url not in seen_urls:
                seen_urls.add(url)
                user_urls.append(url)
    missing_urls = [u for u in user_urls if u not in feed_cache]
    if missing_urls:
        feed_cache.update(_fetch_urls(missing_urls))

    feed_errors = []
    error_urls = set()
    health_updates = {}
    results = {}
    for sec_id, _title, kind, feeds, _cap in sections:
        if kind == "podcasts":
            continue
        for source, url, age in feeds:
            entry = feed_cache.get(url) or {}
            err = entry.get("error")
            if err:
                err_s = str(err)
                if url not in error_urls:
                    error_urls.add(url)
                    feed_errors.append({
                        "feed_url": url, "error": err_s, "at": storage.now_iso(),
                    })
                health_updates[url] = {"ok": False, "error": err_s}
                continue
            health_updates[url] = {"ok": True, "error": None}
            raw = entry.get("items") or []
            results.setdefault(sec_id, []).extend(
                _filter_items(source, raw, age, feed_url=url, now=now_utc)
            )

    sections_out = []
    curated = {"title": "Watch & Listen", "items": []}
    seen_global = set()
    for sec_id, title, kind, _feeds, cap in sections:
        items = results.get(sec_id, [])
        uniq = []
        for it in items:
            key = dedupe_key(it["link"])
            if key in seen_global:
                continue
            seen_global.add(key)
            uniq.append(it)
        uniq.sort(key=lambda x: x.get("ts", 0), reverse=True)
        if kind == "news":
            uniq = _fair_interleave(uniq, cap)
        if kind == "curated":
            curated = {"title": title, "items": uniq[:cap]}
            continue
        if not uniq:
            continue
        item_list = [_make_article_item(it) for it in uniq[:cap]]
        sections_out.append({
            "id": sec_id,
            "title": title,
            "kind": kind,
            "items": item_list,
        })

    # Cache-check every article, then extract the remaining candidates by priority.
    positions = {}
    candidates = []
    for si, sec in enumerate(sections_out):
        for ii, item in enumerate(sec.get("items") or []):
            if item.get("kind") != "article":
                continue
            positions[id(item)] = (si, ii)
            sid = storage.article_sidecar_id(item.get("canonical_url") or item.get("link") or "")
            sidecar = storage.read_article_sidecar(sid)
            if _cache_hit(sid, sidecar, now_ts):
                _attach_article_sidecar(item, sid, sidecar, storage.now_iso())
            else:
                candidates.append(item)

    tops = []
    for sec in sections_out:
        for item in sec.get("items") or []:
            if item.get("kind") == "article":
                tops.append(item)
                break
    lead_id = id(tops[0]) if tops else None

    def priority(item):
        si, ii = positions.get(id(item), (999, 999))
        if id(item) == lead_id:
            return (0, 0, 0)
        if ii == 0:
            return (1, si, 0)
        return (2, ii, si)

    candidates.sort(key=priority)
    outcomes, pending = _extract_batch(candidates)

    for out in outcomes.values():
        item = out["item"]
        sid = out["sidecar_id"]
        url = out["url"]
        if out["status"] in ("ok", "degraded", "paywalled", "blocked"):
            sidecar = _normalize_article_sidecar(sid, url, item, out.get("result"), out["status"])
        else:
            sidecar = _make_pending_sidecar(sid, url, item, last_error=out.get("error"))
        storage.write_article_sidecar(sid, sidecar)
        _attach_article_sidecar(item, sid, sidecar, storage.now_iso())
        if out["status"] not in ("ok", "degraded", "paywalled", "blocked"):
            _enqueue_article(user_id, sid, url, item)

    for item in pending:
        url = item.get("link") or item.get("canonical_url") or ""
        sid = storage.article_sidecar_id(url)
        sidecar = _make_pending_sidecar(sid, url, item)
        storage.write_article_sidecar(sid, sidecar)
        _attach_article_sidecar(item, sid, sidecar, storage.now_iso())
        _enqueue_article(user_id, sid, url, item)

    podcast_items = []
    abs_url = str(settings.get("abs_url") or "").strip()
    if abs_url:
        token = None
        try:
            import auth
            token = auth.resolve_user_abs_token(user_id, settings)
        except Exception as exc:
            feed_errors.append({
                "feed_url": abs_url,
                "error": f"auth token resolution failed: {exc}",
                "at": storage.now_iso(),
            })
        if token:
            try:
                import podcast_ingest
                cards = podcast_ingest.discover_user_podcasts(
                    user_id, settings, token,
                    budget=int(config.FETCH_ASR_BUDGET_EPISODES),
                )
                clean_cards = _normalize_podcast_cards(cards if isinstance(cards, list) else [])
                if clean_cards:
                    podcast_items = _fair_interleave(clean_cards, len(clean_cards))
            except Exception as exc:
                feed_errors.append({
                    "feed_url": abs_url,
                    "error": f"{type(exc).__name__}: {exc}",
                    "at": storage.now_iso(),
                })

    if podcast_items:
        existing_idx = None
        for i, sec in enumerate(sections_out):
            if sec.get("id") == "podcasts" or sec.get("kind") == "podcasts":
                existing_idx = i
                break
        podcast_section = {
            "id": "podcasts", "title": "Podcasts", "kind": "podcasts",
            "items": podcast_items,
        }
        if existing_idx is not None:
            sections_out[existing_idx] = podcast_section
        else:
            sections_out.append(podcast_section)

    stats = _compute_stats(sections_out, feed_errors)
    lead_story = _lead_ref(sections_out)
    finish_local = datetime.now().astimezone()
    generated_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    edition = {
        "schema_version": 2,
        "edition_id": generated_at,
        "generated_at": generated_at,
        "user_id": user_id,
        "stats": stats,
        "lead_story": lead_story,
        "sections": sections_out,
        "feed_errors": feed_errors,
        "generated": finish_local.isoformat(),
        "generated_human": finish_local.strftime("%A %d %B %Y, %H:%M"),
        "masthead_date": finish_local.strftime("%A, %d %B %Y").upper(),
        "errors": [f"{fe['feed_url']}: {fe['error']}" for fe in feed_errors],
        "curated": curated,
    }
    storage.save_user_edition(user_id, edition)

    state = storage.load_user_state(user_id)
    raw_health = state.get("feed_health")
    prev_health = raw_health if isinstance(raw_health, dict) else {}
    new_health: dict = {str(k): v for k, v in prev_health.items()}
    for url, h in health_updates.items():
        rec_raw = new_health.get(url)
        rec: dict = dict(rec_raw) if isinstance(rec_raw, dict) else {}
        rec["ok"] = bool(h["ok"])
        rec["error"] = h["error"]
        rec["last_checked_at"] = generated_at
        if h["ok"]:
            rec["last_success_at"] = generated_at
        new_health[url] = rec
    seen = state.get("seen_podcast_ids")
    if isinstance(seen, (list, dict)):
        seen_set = {str(x) for x in seen}
    else:
        seen_set = set()
    for card in podcast_items:
        sc_raw = card.get("sidecar")
        sc = sc_raw if isinstance(sc_raw, dict) else {}
        abs_raw = card.get("abs")
        abs_info = abs_raw if isinstance(abs_raw, dict) else {}
        for val in (card.get("id"), sc.get("id"), abs_info.get("episode_id")):
            if val:
                seen_set.add(str(val))
    state.update({
        "last_fetch": generated_at,
        "last_edition_id": generated_at,
        "feed_health": new_health,
        "seen_podcast_ids": sorted(seen_set),
        "last_stats": stats,
    })
    storage.save_user_state(user_id, state)
    return edition


def _minimal_edition(user_id, error):
    now_local = datetime.now().astimezone()
    generated_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    feed_errors = [{"feed_url": "refresh", "error": str(error), "at": generated_at}]
    stats = _compute_stats([], feed_errors)
    return {
        "schema_version": 2,
        "edition_id": generated_at,
        "generated_at": generated_at,
        "user_id": user_id,
        "stats": stats,
        "lead_story": None,
        "sections": [],
        "feed_errors": feed_errors,
        "generated": now_local.isoformat(),
        "generated_human": now_local.strftime("%A %d %B %Y, %H:%M"),
        "masthead_date": now_local.strftime("%A, %d %B %Y").upper(),
        "errors": [f"refresh: {error}"],
        "curated": {"title": "Watch & Listen", "items": []},
    }


def refresh_user(user_id):
    uid = str(user_id)
    if not storage.valid_user_id(uid):
        raise ValueError(f"invalid user id: {uid!r}")
    return _refresh_user_internal(uid)


def _list_user_ids() -> list[str]:
    try:
        import auth
        users = auth.list_users()
        return [str(u["user_id"]) for u in users if isinstance(u, dict) and u.get("user_id")]
    except Exception:
        data = storage.read_json(storage.users_db_path(), {})
        users = data.get("users") if isinstance(data, dict) else {}
        return [str(k) for k in sorted(users.keys())] if isinstance(users, dict) else []


def refresh_all_users(user_ids=None):
    if user_ids is None:
        ids = _list_user_ids()
    else:
        ids = []
        seen_ids = set()
        for raw in user_ids:
            uid = str(raw)
            if not uid or uid in seen_ids:
                continue
            if not storage.valid_user_id(uid):
                raise ValueError(f"invalid user id: {uid!r}")
            seen_ids.add(uid)
            ids.append(uid)
    if not ids:
        edition = _run_legacy_refresh(verbose=False)
        return {
            "users": {}, "editions": {}, "errors": {},
            "legacy": True, "edition": edition,
        }

    ids = [str(x) for x in ids if x]
    sections_by_user = {}
    urls = []
    seen_urls = set()
    for uid in ids:
        secs = load_user_sections(uid)
        sections_by_user[uid] = secs
        for _sec_id, _title, _kind, feeds, _cap in secs:
            for _source, url, _age in feeds:
                if url not in seen_urls:
                    seen_urls.add(url)
                    urls.append(url)
    feed_cache = _fetch_urls(urls)
    editions = {}
    errors = {}
    for uid in ids:
        try:
            editions[uid] = _refresh_user_internal(
                uid, sections=sections_by_user.get(uid), feed_cache=feed_cache
            )
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            errors[uid] = err
            try:
                fallback = _minimal_edition(uid, err)
                storage.save_user_edition(uid, fallback)
                editions[uid] = fallback
            except Exception as write_exc:
                sys.stderr.write(f"could not write fallback edition for {uid}: {write_exc}\n")
    return {"users": editions, "editions": editions, "errors": errors, "legacy": False}


def _run_legacy_refresh(verbose=True):
    sections_tuple = load_sections()
    tasks = []
    for sec_id, _title, kind, feeds, _cap in sections_tuple:
        for source, url, age in feeds:
            tasks.append((sec_id, kind, source, url, age))

    results = {}
    errors = {}

    def record(sec, kind, source, items, err):
        if err:
            errors[(sec, source)] = err
        else:
            errors.pop((sec, source), None)
        results.setdefault(sec, []).extend(items)

    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(pull, src, url, age): (sec, kind, src)
                for sec, kind, src, url, age in tasks}
        for fut in as_completed(futs):
            sec, kind, src = futs[fut]
            source, items, err = fut.result()
            record(sec, kind, source, items, err)

    sections = []
    curated = {"title": "Watch & Listen", "items": []}
    seen_global = set()
    for sec_id, title, kind, _feeds, cap in sections_tuple:
        items = results.get(sec_id, [])
        uniq = []
        for it in items:
            key = dedupe_key(it["link"])
            if key in seen_global:
                continue
            seen_global.add(key)
            uniq.append(it)
        uniq.sort(key=lambda x: x.get("ts", 0), reverse=True)
        if kind == "news":
            uniq = _fair_interleave(uniq, cap)
        if kind == "curated":
            curated = {"title": title, "items": uniq[:cap]}
            continue
        if not uniq:
            continue
        sections.append({
            "id": sec_id,
            "title": title,
            "kind": kind,
            "items": uniq[:cap],
        })

    errors_out = ["%s/%s: %s" % (s, src, e) for (s, src), e in sorted(errors.items())]
    feed_errors = [{"section": s, "source": src, "error": e}
                   for (s, src), e in sorted(errors.items())]
    now_local = datetime.now().astimezone()
    edition = {
        "generated": now_local.isoformat(),
        "generated_human": now_local.strftime("%A %d %B %Y, %H:%M"),
        "masthead_date": now_local.strftime("%A, %d %B %Y").upper(),
        "sections": sections,
        "curated": curated,
        "errors": errors_out,
        "feed_errors": feed_errors,
    }
    out = _legacy_edition_path()
    out.parent.mkdir(parents=True, exist_ok=True)
    storage.atomic_write_json(out, edition)
    if verbose:
        total = sum(len(s["items"]) for s in sections)
        print("edition written: %d sections + %d curated, %d items, %d feed errors"
              % (len(sections), len(curated["items"]), total, len(errors_out)))
        for e in errors_out:
            print("  !", e)
    return edition


def main(argv=None):
    argv = [] if argv is None else list(argv)
    parser = argparse.ArgumentParser(description="DailyMarrow+ news fetcher")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--user", help="refresh a single user id")
    group.add_argument("--all-users", action="store_true", help="refresh every account")
    args = parser.parse_args(argv)

    if args.user:
        edition = refresh_user(args.user)
        total = sum(len(s.get("items") or []) for s in edition.get("sections") or [])
        print(f"edition written for {args.user}: {len(edition.get('sections') or [])} sections, "
              f"{total} items, {len(edition.get('feed_errors') or [])} feed errors")
        for fe in edition.get("feed_errors") or []:
            print(f"  ! {fe.get('feed_url')}: {fe.get('error')}")
        return 0

    result = refresh_all_users()
    if result.get("legacy"):
        edition = result.get("edition") or {}
        total = sum(len(s.get("items") or []) for s in edition.get("sections") or [])
        print(f"edition written: {len(edition.get('sections') or [])} sections, "
              f"{total} items, {len(edition.get('feed_errors') or [])} feed errors")
        for fe in edition.get("feed_errors") or []:
            if isinstance(fe, str):
                print(f"  ! {fe}")
        return 0
    for uid, edition in (result.get("editions") or {}).items():
        total = sum(len(s.get("items") or []) for s in edition.get("sections") or [])
        print(f"edition written for {uid}: {len(edition.get('sections') or [])} sections, "
              f"{total} items, {len(edition.get('feed_errors') or [])} feed errors")
    for uid, err in (result.get("errors") or {}).items():
        print(f"  ! {uid}: {err}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
