#!/usr/bin/env python3
"""Daily Marrow -- daily news fetcher.

Pulls RSS/Atom feeds (news, Reddit multireddits, YouTube channels, Substack),
normalizes them, and writes $NEWS_DIR/edition.json (default ~/.daily-marrow) for the news site.
Pure stdlib. No AI anywhere.
"""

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
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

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
        data = json.loads(SETTINGS.read_text("utf-8"))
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
        pass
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


def pull(source, url, max_age_h, tries=2):
    err = None
    items = None
    for attempt in range(tries):
        try:
            items = parse_feed(fetch(url))
            break
        except Exception as exc:  # flaky wires (hnrss resets/times out) deserve one retry
            err = str(exc)
            transient = ("urlopen error" in err or "timed out" in err.lower()
                         or "reset" in err.lower() or "503" in err or "500" in err)
            if attempt + 1 < tries and transient:
                time.sleep(5)
                continue
            return source, [], err
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_age_h)
    out = []
    for it in items:
        if not it["title"] or not it["link"]:
            continue
        # the page puts links in href: only web links, never javascript: etc.
        if not it["link"].lower().startswith(("http://", "https://")):
            continue
        d = it["date"]
        if d is not None:
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            if d < cutoff or d > now + timedelta(hours=6):
                continue
            it["ts"] = d.timestamp()
            it["published"] = d.isoformat()
        else:
            it["ts"] = 0
            it["published"] = ""
        del it["date"]
        it["source"] = source
        it["reader"] = reader_ok(it["link"])
        out.append(it)
    return source, out, None


def main():
    SECTIONS = load_sections()
    tasks = []
    for sec_id, title, kind, feeds, cap in SECTIONS:
        for source, url, age in feeds:
            tasks.append((sec_id, kind, source, url, age))

    results = {}
    errors = {}

    def record(sec, kind, source, items, err):
        # only ever called from the main thread (as_completed loop)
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
    for sec_id, title, kind, feeds, cap in SECTIONS:
        items = results.get(sec_id, [])
        # dedupe within edition by link
        uniq = []
        for it in items:
            key = dedupe_key(it["link"])
            if key in seen_global:
                continue
            seen_global.add(key)
            uniq.append(it)
        uniq.sort(key=lambda x: x.get("ts", 0), reverse=True)
        # interleave sources so one outlet doesn't dominate the top
        if kind == "news":
            by_src = {}
            for it in uniq:
                by_src.setdefault(it["source"], []).append(it)
            mixed = []
            while any(by_src.values()) and len(mixed) < cap:
                for src in list(by_src):
                    if by_src[src]:
                        mixed.append(by_src[src].pop(0))
                    if len(mixed) >= cap:
                        break
            uniq = mixed
        if kind == "curated":
            # curated-but-not-rendered: data stays in edition["curated"] only
            # (standing user preference — collected for a future playlist,
            # deliberately not on the page)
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
    # structured copy for the settings page: source names may contain ": "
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
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(edition, ensure_ascii=False), encoding="utf-8")
    tmp.replace(OUT)
    total = sum(len(s["items"]) for s in sections)
    print("edition written: %d sections + %d curated, %d items, %d feed errors"
          % (len(sections), len(curated["items"]), total, len(errors_out)))
    for e in errors_out:
        print("  !", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
