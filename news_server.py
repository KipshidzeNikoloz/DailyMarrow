#!/usr/bin/env python3
"""DailyMarrow+ HTTP server.

Multi-user edition server built on the pure Python standard library.  It
serves the newspaper front-end, isolated per-user editions, sidecar JSON,
strict allow-listed /read extraction, per-user settings, and admin account
management.  Configuration is read from the ``config`` module at call time so
tests can patch ``config.NEWS_DIR`` / ``config.STATIC_DIR`` / ``os.environ``.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import http.server
import importlib
import ipaddress
import json
import mimetypes
import os
import re
import signal
import socket
import socketserver
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import auth  # noqa: E402
import config  # noqa: E402
import diversions  # noqa: E402
import security  # noqa: E402
import storage  # noqa: E402

SESSION_COOKIE = "marrow_session"


def default_news_dir(home):
    """Backwards-compatible alias for the shared data-folder convention."""
    return config._default_news_dir(Path(home))

# Optional plug-in modules are resolved lazily so the server can start while
# they are absent and so tests can inject fakes via attributes on this module.
extractor = None
podcast_ingest = None
news_fetch = None

mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("application/json", ".json")
mimetypes.add_type("image/vnd.microsoft.icon", ".ico")

# --------------------------------------------------------------------------
# Generic helpers
# --------------------------------------------------------------------------

_HEX_ID_RE = re.compile(r"^[A-Fa-f0-9]{8,128}$")
_ABS_ENV_RE = re.compile(r"^ABS_TOKEN_[A-Z0-9_]+$")
_INLINE_SCRIPT_RE = re.compile(rb"<script>(.*?)</script>", re.DOTALL)
_CSP_CACHE: dict[Path, tuple[int, str]] = {}
_PROXY_CACHE: dict = {"spec": None, "nets": []}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _get_module(name: str):
    mod = globals().get(name)
    if mod is not None:
        return mod
    try:
        mod = importlib.import_module(name)
    except Exception:
        return None
    globals()[name] = mod
    return mod


def _get_extractor():
    return _get_module("extractor")


def _get_news_fetch():
    return _get_module("news_fetch")


def _get_podcast_ingest():
    return _get_module("podcast_ingest")


# --------------------------------------------------------------------------
# Trusted proxy / client IP
# --------------------------------------------------------------------------


def _parse_proxies(spec: str):
    nets = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            sys.stderr.write(f"NEWS_TRUSTED_PROXIES: ignoring {part!r}\n")
    return nets


def _trusted_proxy_nets():
    spec = os.environ.get("NEWS_TRUSTED_PROXIES", "127.0.0.1,::1")
    if _PROXY_CACHE.get("spec") != spec:
        _PROXY_CACHE["spec"] = spec
        _PROXY_CACHE["nets"] = _parse_proxies(spec)
    nets = _PROXY_CACHE.get("nets")
    return nets if isinstance(nets, list) else []


def _is_trusted_proxy(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in _trusted_proxy_nets())


# --------------------------------------------------------------------------
# Security headers / CSP
# --------------------------------------------------------------------------

BASE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}
CSP_TEMPLATE = (
    "default-src 'self'; script-src 'self'%s; style-src 'self' 'unsafe-inline'; "
    "img-src * data: blob:; font-src 'self'; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def _csp_for(target: Path, data: bytes) -> str:
    """CSP header for an HTML file, with hashes of its inline scripts."""
    try:
        mtime = target.stat().st_mtime_ns
    except OSError:
        mtime = 0
    hit = _CSP_CACHE.get(target)
    if hit and hit[0] == mtime:
        return hit[1]
    hashes = "".join(
        " 'sha256-"
        + base64.b64encode(
            hashlib.sha256(
                m.group(1).replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            ).digest()
        ).decode()
        + "'"
        for m in _INLINE_SCRIPT_RE.finditer(data)
    )
    header = CSP_TEMPLATE % hashes
    _CSP_CACHE[target] = (mtime, header)
    return header


def _csp_for_html(data: bytes) -> str:
    hashes = "".join(
        " 'sha256-"
        + base64.b64encode(
            hashlib.sha256(
                m.group(1).replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            ).digest()
        ).decode()
        + "'"
        for m in _INLINE_SCRIPT_RE.finditer(data)
    )
    return CSP_TEMPLATE % hashes


# --------------------------------------------------------------------------
# Rate limiters / runtime state
# --------------------------------------------------------------------------

_read_semaphore = threading.BoundedSemaphore(3)
_read_limit_state: dict[str, object] = {"limit": None, "limiter": None}
_refresh_limit_state: dict[str, object] = {"limit": None, "limiter": None}
_limit_lock = threading.Lock()
_login_fail_lock = threading.Lock()
_login_fail_hits: dict[str, list[float]] = {}


def _limiter_for(state: dict, limit: int):
    with _limit_lock:
        if state.get("limit") != limit or state.get("limiter") is None:
            state["limiter"] = security.TokenBucketRateLimiter(limit, 60.0)
            state["limit"] = limit
        return state["limiter"]


def _read_limiter():
    return _limiter_for(_read_limit_state, int(config.READ_RATE_PER_MINUTE))


def _login_rate_exceeded(ip: str) -> bool:
    limit = max(1, int(config.LOGIN_RATE_PER_MINUTE))
    now = time.time()
    with _login_fail_lock:
        hits = [t for t in _login_fail_hits.get(ip, []) if now - t < 60.0]
        _login_fail_hits[ip] = hits
        return len(hits) >= limit


def _record_login_failure(ip: str) -> None:
    now = time.time()
    with _login_fail_lock:
        hits = [t for t in _login_fail_hits.get(ip, []) if now - t < 60.0]
        hits.append(now)
        _login_fail_hits[ip] = hits
        if len(_login_fail_hits) > 5000:
            for stale in [k for k, v in _login_fail_hits.items() if not v or now - v[-1] >= 60.0]:
                _login_fail_hits.pop(stale, None)


def _clear_login_failures(ip: str) -> None:
    with _login_fail_lock:
        _login_fail_hits.pop(ip, None)


def _refresh_limiter():
    return _limiter_for(_refresh_limit_state, 30)


_refresh_lock = threading.Lock()
_refresh_state: dict = {
    "running": False,
    "last_rc": None,
    "last_started": 0.0,
    "last_error": None,
    "user_id": None,
}
_refresh_last_by_user: dict[str, float] = {}
_revoked_sessions: set[str] = set()
_revoked_lock = threading.Lock()


def reset_runtime_state() -> None:
    """Clear in-memory limiter/cache/refresh state (used by tests)."""
    with _limit_lock:
        _read_limit_state.update(limit=None, limiter=None)
        _refresh_limit_state.update(limit=None, limiter=None)
    with _login_fail_lock:
        _login_fail_hits.clear()
    with _refresh_lock:
        _refresh_state.update(
            running=False, last_rc=None, last_started=0.0, last_error=None, user_id=None
        )
        _refresh_last_by_user.clear()
    with _revoked_lock:
        _revoked_sessions.clear()
    _CSP_CACHE.clear()


# --------------------------------------------------------------------------
# Edition / sidecar helpers
# --------------------------------------------------------------------------


def _empty_edition(user_id: str) -> dict:
    return {
        "schema_version": 2,
        "edition_id": "",
        "generated_at": "",
        "user_id": user_id,
        "stats": {
            "articles_total": 0,
            "articles_fulltext_ok": 0,
            "articles_degraded": 0,
            "articles_pending": 0,
            "podcasts_total": 0,
            "podcasts_transcribed": 0,
            "podcasts_pending": 0,
            "feeds_failed": 0,
        },
        "lead_story": None,
        "sections": [],
        "feed_errors": [],
        "generated": "",
        "generated_human": "",
        "masthead_date": "",
        "errors": [],
        "curated": [],
    }


def _iter_edition_items(edition: dict | None):
    if not isinstance(edition, dict):
        return
    containers = [edition.get("sections"), edition.get("curated")]
    for container in containers:
        if isinstance(container, dict):
            container = list(container.values())
        if not isinstance(container, list):
            continue
        for sec in container:
            if isinstance(sec, dict):
                items = sec.get("items")
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict):
                            yield item
                elif any(k in sec for k in ("canonical_url", "link", "sidecar")):
                    yield sec
            elif isinstance(sec, list):
                for item in sec:
                    if isinstance(item, dict):
                        yield item


def _edition_sidecar_ids(edition: dict, kind: str) -> set[str]:
    ids: set[str] = set()
    for item in _iter_edition_items(edition):
        sidecar = item.get("sidecar")
        if not isinstance(sidecar, dict):
            continue
        sc_type = sidecar.get("type") or item.get("kind")
        if sc_type != kind:
            continue
        sid = sidecar.get("id")
        if isinstance(sid, str) and _HEX_ID_RE.fullmatch(sid):
            ids.add(sid.lower())
    return ids


def _fallback_reader_ok(link: str) -> bool:
    if not (link or "").startswith("https://"):
        return False
    hosts = (
        "reddit.com",
        "redd.it",
        "github.com",
        "youtube.com",
        "youtu.be",
        "news.ycombinator.com",
        "hnrss.org",
    )
    host = (urllib.parse.urlparse(link).hostname or "").lower()
    return not any(host == h or host.endswith("." + h) for h in hosts)


def _reader_ok(link: str) -> bool:
    mod = _get_news_fetch()
    fn = getattr(mod, "reader_ok", None) if mod is not None else None
    if callable(fn):
        try:
            return bool(fn(link))
        except Exception:
            return False
    return _fallback_reader_ok(link)


def _edition_allowlist(edition: dict | None) -> dict[str, dict]:
    """Map fragment-stripped canonical_url/link -> edition item."""
    mapping: dict[str, dict] = {}
    for item in _iter_edition_items(edition):
        for key in ("canonical_url", "link"):
            raw = item.get(key)
            if not isinstance(raw, str):
                continue
            url = raw.strip().split("#", 1)[0]
            if not url:
                continue
            if not _reader_ok(url):
                continue
            mapping.setdefault(url, item)
    return mapping


def _article_payload(sidecar: dict, url: str, *, cached: bool) -> dict:
    prov = sidecar.get("provenance")
    if not isinstance(prov, dict):
        prov = {}
    status = str(prov.get("status") or sidecar.get("status") or "error")
    body_html = sidecar.get("body_html") or ""
    body_text = sidecar.get("body_text") or ""
    title = sidecar.get("title") or ""
    byline = sidecar.get("byline") or ""
    words = prov.get("word_count")
    if not isinstance(words, int):
        words = len(body_text.split())
    payload = {
        "ok": status == "ok",
        "title": title,
        "byline": byline,
        "words": words,
        "html": body_html,
        "text": body_text,
        "body_html": body_html,
        "body_text": body_text,
        "provenance": prov,
        "sidecar_id": sidecar.get("id") or "",
        "cached": cached,
    }
    if status != "ok":
        payload["reason"] = status
        summary = sidecar.get("feed_summary") or ""
        if summary:
            payload["summary"] = summary
    return payload


# --------------------------------------------------------------------------
# Weather (retained from original DailyMarrow)
# --------------------------------------------------------------------------

WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
WEATHER_TTL = 30 * 60
WEATHER_STALE_MAX = 3 * 3600
WEATHER_RETRY = 5 * 60
WEATHER_DAYS = 5
WEATHER_TIMEOUT = 8
WEATHER_MAX_BYTES = 256 * 1024
WEATHER_UNITS = ("celsius", "fahrenheit")
_weather_lock = threading.Lock()
_weather_cache: dict = {
    "key": None,
    "data": None,
    "fetched": 0.0,
    "tried": 0.0,
}

_WMO = {
    0: "Clear",
    1: "Mostly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Fog",
    51: "Drizzle",
    53: "Drizzle",
    55: "Drizzle",
    56: "Freezing drizzle",
    57: "Freezing drizzle",
    61: "Light rain",
    63: "Rain",
    65: "Heavy rain",
    66: "Freezing rain",
    67: "Freezing rain",
    71: "Light snow",
    73: "Snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Showers",
    81: "Showers",
    82: "Heavy showers",
    85: "Snow showers",
    86: "Snow showers",
    95: "Storms",
    96: "Storms, hail",
    99: "Storms, hail",
}


def _http_json(url, params):
    if not str(url).startswith("https://"):
        raise ValueError("only https JSON endpoints are allowed")
    req = urllib.request.Request(  # noqa: S310
        url + "?" + urllib.parse.urlencode(params),
        headers={"User-Agent": "DailyMarrow/2.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=WEATHER_TIMEOUT) as r:  # noqa: S310
        raw = r.read(WEATHER_MAX_BYTES + 1)
    if len(raw) > WEATHER_MAX_BYTES:
        raise ValueError("response too large")
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid JSON response: {exc}") from exc


def _weather_location(data=None):
    loc = (data if isinstance(data, dict) else {}).get("weather")
    return loc if isinstance(loc, dict) and loc.get("name") else None


def _num_in(val, lo, hi):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return val if lo <= val <= hi else None


def _int_in(val, lo, hi):
    if isinstance(val, bool):
        return None
    if isinstance(val, float) and val.is_integer():
        val = int(val)
    if isinstance(val, int) and lo <= val <= hi:
        return val
    return None


def _validate_weather(raw):
    if raw is None:
        return None, []
    if not isinstance(raw, dict):
        return None, ["Weather location is not valid."]
    errors = []
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        errors.append("Weather location needs a name of up to 120 characters.")
    lat = _num_in(raw.get("latitude"), -90, 90)
    lon = _num_in(raw.get("longitude"), -180, 180)
    if lat is None or lon is None:
        errors.append("Weather location needs a valid latitude and longitude.")
    unit = raw.get("unit", "celsius")
    if unit not in WEATHER_UNITS:
        errors.append("Temperature unit must be Celsius or Fahrenheit.")
    if errors:
        return None, errors
    assert isinstance(name, str) and lat is not None and lon is not None
    return {
        "name": name.strip(),
        "latitude": round(float(lat), 4),
        "longitude": round(float(lon), 4),
        "unit": unit,
    }, []


def _shape_forecast(raw, loc):
    daily = raw.get("daily") if isinstance(raw, dict) else None
    if not isinstance(daily, dict):
        raise ValueError("no daily forecast")
    cols = [
        daily.get(k)
        for k in (
            "time",
            "weather_code",
            "temperature_2m_max",
            "temperature_2m_min",
            "precipitation_probability_max",
        )
    ]
    if not all(isinstance(c, list) for c in cols) or not cols[0]:
        raise ValueError("daily forecast is incomplete")

    def num(v):
        return round(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    days = []
    for date, code, hi, lo, rain in zip(*cols):
        if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise ValueError("bad date in forecast")
        days.append(
            {
                "date": date,
                "sky": _WMO.get(code, ""),
                "hi": num(hi),
                "lo": num(lo),
                "rain": num(rain),
            }
        )
    raw_now = raw.get("current") if isinstance(raw.get("current"), dict) else {}
    now: dict = raw_now if isinstance(raw_now, dict) else {}
    code_now = now.get("weather_code")
    return {
        "enabled": True,
        "place": loc["name"].split(",")[0].strip(),
        "unit": "F" if loc["unit"] == "fahrenheit" else "C",
        "now": {
            "temp": num(now.get("temperature_2m")),
            "sky": _WMO.get(code_now if isinstance(code_now, int) else -1, ""),
        },
        "days": days[:WEATHER_DAYS],
        "as_of": _now_iso(),
        "source": {"name": "Open-Meteo", "url": "https://open-meteo.com/"},
    }


def _fetch_forecast(loc):
    raw = _http_json(
        WEATHER_URL,
        {
            "latitude": loc["latitude"],
            "longitude": loc["longitude"],
            "current": "temperature_2m,weather_code",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "temperature_unit": loc["unit"],
            "timezone": "auto",
            "forecast_days": WEATHER_DAYS,
        },
    )
    return _shape_forecast(raw, loc)


def _weather(data=None):
    loc = _weather_location(data if data is not None else {})
    if loc is None:
        return {"enabled": False}
    key = (loc["latitude"], loc["longitude"], loc["unit"], loc["name"])
    with _weather_lock:
        c = _weather_cache
        now = time.time()
        if c["key"] != key:
            c.update(key=key, data=None, fetched=0.0, tried=0.0)
        fresh = c["data"] is not None and now - float(c["fetched"]) < WEATHER_TTL
        if not fresh and now - float(c["tried"]) >= WEATHER_RETRY:
            c["tried"] = now
            try:
                c["data"] = _fetch_forecast(loc)
                c["fetched"] = now
            except Exception as exc:
                sys.stderr.write(f"weather fetch failed: {exc}\n")
        if c["data"] is not None and now - float(c["fetched"]) < WEATHER_STALE_MAX:
            return c["data"]
        return {"enabled": True, "unavailable": True}


def _geocode(query):
    raw = _http_json(
        GEOCODE_URL, {"name": query, "count": 8, "language": "en", "format": "json"}
    )
    out = []
    for r in (raw.get("results") or []) if isinstance(raw, dict) else []:
        if not isinstance(r, dict):
            continue
        lat = _num_in(r.get("latitude"), -90, 90)
        lon = _num_in(r.get("longitude"), -180, 180)
        if lat is None or lon is None or not isinstance(r.get("name"), str):
            continue
        parts = [r.get("name"), r.get("admin1"), r.get("country")]
        label = ", ".join(
            p for i, p in enumerate(parts) if isinstance(p, str) and p and p not in parts[:i]
        )
        out.append({"name": label[:120], "latitude": lat, "longitude": lon})
    return out


def _diversions_img_dir() -> Path:
    return storage.news_dir() / "diversions" / "img"


# --------------------------------------------------------------------------
# Settings validation / OPML
# --------------------------------------------------------------------------

DM_NS = "urn:daily-marrow:settings:1"
SETTINGS_BODY_MAX = 4 * 1024 * 1024
IMPORT_DEFAULT_CAP = 10
IMPORT_DEFAULT_AGE = 48
SECTION_KINDS = ("news", "podcast", "podcasts", "curated")
MAX_SECTIONS = 100
MAX_FEEDS = 1000
ET.register_namespace("dm", DM_NS)


def _dm(name):
    return f"{{{DM_NS}}}{name}"


def _load_default_sections():
    mod = _get_news_fetch()
    if mod is not None:
        fn = getattr(mod, "sections_to_json", None)
        defaults = getattr(mod, "DEFAULT_SECTIONS", None)
        if callable(fn) and defaults is not None:
            try:
                return fn(defaults)
            except Exception:
                pass
    p = APP_DIR / "default_feeds.json"
    data = storage.read_json(p, None)
    if isinstance(data, dict):
        secs = data.get("sections")
        if isinstance(secs, list):
            return secs
        feeds = data.get("feeds")
        if isinstance(feeds, list):
            return [
                {
                    "id": "feeds",
                    "title": "Feeds",
                    "kind": "news",
                    "cap": 30,
                    "enabled": True,
                    "feeds": feeds,
                }
            ]
    if isinstance(data, list):
        return [
            {
                "id": "feeds",
                "title": "Feeds",
                "kind": "news",
                "cap": 30,
                "enabled": True,
                "feeds": data,
            }
        ]
    return []


def _default_sections():
    return _load_default_sections()


def _catalog():
    mod = _get_news_fetch()
    fn = getattr(mod, "catalog_json", None) if mod is not None else None
    if callable(fn):
        try:
            return fn()
        except Exception as exc:
            sys.stderr.write(f"catalog unavailable: {exc}\n")
    return {"countries": [], "sports": [], "sport_desk": None}


def _prepare_sections_input(raw):
    """Fill harmless defaults before strict validation."""
    if not isinstance(raw, list):
        return raw
    out = []
    for sec in raw:
        if not isinstance(sec, dict):
            out.append(sec)
            continue
        item = dict(sec)
        if "cap" not in item or item.get("cap") is None:
            item["cap"] = IMPORT_DEFAULT_CAP
        feeds = item.get("feeds")
        if isinstance(feeds, list):
            new_feeds = []
            for feed in feeds:
                if not isinstance(feed, dict):
                    new_feeds.append(feed)
                    continue
                f = dict(feed)
                if "max_age_hours" not in f or f.get("max_age_hours") is None:
                    f["max_age_hours"] = IMPORT_DEFAULT_AGE
                if not f.get("name"):
                    host = urllib.parse.urlparse(str(f.get("url") or "")).hostname
                    if host:
                        f["name"] = host[:80]
                new_feeds.append(f)
            item["feeds"] = new_feeds
        out.append(item)
    return out


def _validate_sections(raw):
    """Clean the feed list sent by the settings page. Returns (sections, errors)."""
    errors = []
    if not isinstance(raw, list) or not raw:
        return None, ["Add at least one category."]
    if len(raw) > MAX_SECTIONS:
        return None, [f"At most {MAX_SECTIONS} categories."]
    out, ids, n_feeds, live = [], set(), 0, False
    for i, sec in enumerate(raw, 1):
        if not isinstance(sec, dict):
            errors.append(f"Section {i} is malformed.")
            continue
        title = str(sec.get("title", "")).strip()[:60]
        label = title or f"Section {i}"
        sid = str(sec.get("id", "")).strip().lower()
        if not sid:
            sid = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        if not title:
            errors.append(f"{label} needs a title.")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", sid or ""):
            errors.append(f"{label}: the id may only use a-z, 0-9 and hyphens.")
        elif sid in ids:
            errors.append(f"{label}: the id \u201c{sid}\u201d is used twice.")
        ids.add(sid)
        kind = sec.get("kind", "news")
        if kind not in SECTION_KINDS:
            errors.append(f"{label}: unknown kind.")
        cap = _int_in(sec.get("cap"), 1, 60)
        if cap is None:
            errors.append(f"{label}: show between 1 and 60 stories.")
        enabled = sec.get("enabled", True)
        if not isinstance(enabled, bool):
            errors.append(f"{label}: on/off must be true or false.")
        feeds, names = [], set()
        raw_feeds = sec.get("feeds", [])
        if not isinstance(raw_feeds, list):
            errors.append(f"{label}: the feed list is malformed.")
            raw_feeds = []
        for j, f in enumerate(raw_feeds, 1):
            if not isinstance(f, dict):
                errors.append(f"{label}, feed {j} is malformed.")
                continue
            name = str(f.get("name", "")).strip()[:80]
            url = str(f.get("url", "")).strip()
            age = _num_in(f.get("max_age_hours"), 1, 24 * 365)
            flabel = f"{label}, {name or f'feed {j}'}"
            if not name:
                errors.append(f"{flabel} needs a name.")
            elif name.lower() in names:
                errors.append(f"{flabel}: two feeds in this section share that name.")
            names.add(name.lower())
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc or len(url) > 2000:
                errors.append(f"{flabel}: the URL must start with http:// or https://.")
            if age is None:
                errors.append(f"{flabel}: max age must be 1 to 8760 hours.")
            f_on = f.get("enabled", True)
            if not isinstance(f_on, bool):
                errors.append(f"{flabel}: on/off must be true or false.")
            feeds.append(
                {"name": name, "url": url, "max_age_hours": age, "enabled": f_on is not False}
            )
            live = live or (enabled is not False and f_on is not False)
        n_feeds += len(feeds)
        out.append(
            {
                "id": sid,
                "title": title,
                "kind": kind,
                "cap": cap,
                "enabled": enabled is not False,
                "feeds": feeds,
            }
        )
    if n_feeds > MAX_FEEDS:
        errors.append(f"At most {MAX_FEEDS} feeds in total.")
    if not errors and not live:
        errors.append("Turn on at least one category that has a feed turned on.")
    return (None if errors else out), errors


def _feeds_to_sections(raw):
    if not isinstance(raw, list):
        return None, ["The feed list must be a list."]
    if len(raw) > MAX_FEEDS:
        return None, [f"At most {MAX_FEEDS} feeds in total."]
    feeds = []
    for i, item in enumerate(raw, 1):
        if isinstance(item, str):
            url = item.strip()
            host = urllib.parse.urlparse(url).hostname or f"Feed {i}"
            feeds.append(
                {"name": host[:80], "url": url, "max_age_hours": 48, "enabled": True}
            )
        elif isinstance(item, dict):
            f = dict(item)
            url = str(f.get("url") or f.get("xmlUrl") or "").strip()
            if not f.get("name"):
                host = urllib.parse.urlparse(url).hostname
                if host:
                    f["name"] = host[:80]
            f.setdefault("max_age_hours", IMPORT_DEFAULT_AGE)
            f.setdefault("enabled", True)
            feeds.append(f)
        else:
            feeds.append(item)
    if not feeds:
        return None, ["Add at least one feed."]
    sections = [
        {
            "id": "feeds",
            "title": "Feeds",
            "kind": "news",
            "cap": min(60, max(10, len(feeds))),
            "enabled": True,
            "feeds": feeds,
        }
    ]
    return _validate_sections(_prepare_sections_input(sections))


def _normalize_library_ids(value):
    errors = []
    if value is None:
        return [], errors
    if isinstance(value, str):
        items = [x.strip() for x in re.split(r"[,\s]+", value) if x.strip()]
    elif isinstance(value, list):
        items = []
        for v in value:
            if not isinstance(v, str):
                errors.append("Library ids must be strings.")
                return [], errors
            if v.strip():
                items.append(v.strip())
    else:
        return [], errors + ["Library ids must be a list or comma-separated string."]
    if len(items) > 200:
        return [], errors + ["Too many library ids."]
    out, seen = [], set()
    for item in items:
        if len(item) > 128 or any(ord(ch) < 32 for ch in item):
            errors.append("Invalid library id.")
            return [], errors
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out, errors


def _validate_http_url_or_empty(value, label):
    if value is None:
        return "", []
    s = str(value).strip()
    if not s:
        return "", []
    if len(s) > 2000 or any(ch.isspace() for ch in s):
        return "", [f"{label} is not a valid URL."]
    parts = urllib.parse.urlsplit(s)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return "", [f"{label} must start with http:// or https://."]
    return s, []


def _flatten_feeds(sections):
    out = []
    for sec in sections if isinstance(sections, list) else []:
        if not isinstance(sec, dict):
            continue
        for feed in sec.get("feeds") or []:
            if isinstance(feed, dict):
                f = dict(feed)
                f["section_id"] = sec.get("id", "")
                out.append(f)
    return out


def _edition_feed_errors(uid: str) -> dict:
    errors = {}
    ed = storage.load_user_edition(uid)
    if not isinstance(ed, dict):
        return errors
    structured = ed.get("feed_errors")
    if isinstance(structured, list):
        for e in structured:
            if isinstance(e, dict):
                errors[f"{e.get('section', '')}/{e.get('source', '')}"] = str(
                    e.get("error", "")
                )
    else:
        for line in ed.get("errors") or []:
            key, _, msg = str(line).partition(": ")
            errors[key] = msg
    return errors


def _settings_view(
    uid: str | None = None, session: dict | None = None, data: dict | None = None
) -> dict:
    legacy = uid is None
    if legacy:
        # Backwards-compatible single-user view for upstream tooling.
        data = storage.read_json(storage.news_dir() / "settings.json", {}) or {}
        uid = "_legacy"
    if data is None:
        data = storage.load_user_settings(uid)
    if not isinstance(data, dict):
        data = {}
    raw_sections = data.get("sections")
    if isinstance(raw_sections, list):
        sections = raw_sections
    elif isinstance(data.get("feeds"), list):
        sections, _ = _feeds_to_sections(data.get("feeds"))
        sections = sections or []
    else:
        sections = _default_sections()
    feeds = _flatten_feeds(sections)
    if isinstance(data.get("feeds"), list) and not isinstance(raw_sections, list):
        feeds = data.get("feeds")
    ids, _ = _normalize_library_ids(data.get("abs_library_ids"))
    token = auth.resolve_user_abs_token(uid, data)
    user = auth.get_user(uid) or {}
    role = user.get("role", "user")
    try:
        cooldown = int(config.REFRESH_COOLDOWN_SECONDS)
    except (TypeError, ValueError):
        cooldown = 900
    ttl = data.get("fetch_ttl_seconds")
    if not isinstance(ttl, int) or isinstance(ttl, bool):
        ttl = 3600
    saved_cd = data.get("refresh_cooldown_seconds")
    if isinstance(saved_cd, int) and not isinstance(saved_cd, bool):
        cooldown = saved_cd
    if legacy:
        ed = storage.read_json(storage.news_dir() / "edition.json")
    else:
        ed = storage.load_user_edition(uid)
    generated = generated_iso = ""
    if isinstance(ed, dict):
        generated = str(ed.get("generated_human") or ed.get("generated_at") or "")
        generated_iso = str(ed.get("generated") or ed.get("generated_at") or "")
    if legacy:
        feed_errors = {}
        if isinstance(ed, dict):
            structured = ed.get("feed_errors")
            if isinstance(structured, list):
                for e in structured:
                    if isinstance(e, dict):
                        feed_errors[f"{e.get('section', '')}/{e.get('source', '')}"] = str(
                            e.get("error", "")
                        )
            else:
                for line in ed.get("errors") or []:
                    key, _, msg = str(line).partition(": ")
                    feed_errors[key] = msg
    else:
        feed_errors = _edition_feed_errors(uid)
    view = {
        "sections": sections,
        "feeds": feeds,
        "custom_feeds": isinstance(raw_sections, list),
        "abs_url": str(data.get("abs_url") or ""),
        "abs_public_url": str(data.get("abs_public_url") or ""),
        "abs_library_ids": ids,
        "abs_token_env": str(data.get("abs_token_env") or ""),
        "abs_token_configured": bool(token),
        "fetch_ttl_seconds": ttl,
        "refresh_cooldown_seconds": cooldown,
        "weather": _weather_location(data),
        "diversions": diversions.settings_from(data),
        "diversions_options": {
            "pieces": [[p, diversions.PIECE_NAMES[p]] for p in diversions.PIECES],
            "comics": [[c, diversions.COMIC_NAMES[c]] for c in diversions.COMICS],
        },
        "podcast_filters": data.get("podcast_filters") or {},
        "timezone": str(data.get("timezone") or ""),
        "feed_errors": feed_errors,
        "edition_generated": generated,
        "edition_generated_iso": generated_iso,
        "refresh": dict(_refresh_state),
        "updated": str(data.get("updated") or ""),
        "catalog": _catalog(),
        "auth": True,
        "user": {
            "user_id": user.get("user_id", uid),
            "username": user.get("username", uid),
            "role": role,
        },
        "is_admin": role == "admin",
        "csrf": session.get("csrf", "") if isinstance(session, dict) else "",
        "vault_enabled": auth.secrets_vault_enabled(),
        "server": {
            "NEWS_PORT": int(config.PORT),
            "NEWS_HOST": str(config.HOST),
            "NEWS_DIR": str(storage.news_dir()),
            "NEWS_STATIC_DIR": str(config.STATIC_DIR),
        },
    }
    return view


def _effective_settings(data: dict) -> dict:
    sections = data.get("sections")
    if not isinstance(sections, list):
        sections = _default_sections()
    ttl = data.get("fetch_ttl_seconds")
    if not isinstance(ttl, int) or isinstance(ttl, bool):
        ttl = 3600
    cd = data.get("refresh_cooldown_seconds")
    if not isinstance(cd, int) or isinstance(cd, bool):
        cd = int(config.REFRESH_COOLDOWN_SECONDS)
    return {
        "fetch_ttl_seconds": ttl,
        "refresh_cooldown_seconds": cd,
        "sections": sections,
        "weather": _weather_location(data),
        "diversions": diversions.settings_from(data),
    }


def _settings_xml(data: dict) -> bytes:
    eff = _effective_settings(data)
    root = ET.Element("opml", {"version": "2.0"})
    head = ET.SubElement(root, "head")
    ET.SubElement(head, "title").text = "Daily Marrow settings"
    ET.SubElement(head, "dateCreated").text = time.strftime(
        "%a, %d %b %Y %H:%M:%S GMT", time.gmtime()
    )
    ET.SubElement(
        head,
        _dm("settings"),
        {
            "fetchTtlSeconds": str(eff["fetch_ttl_seconds"]),
            "refreshCooldownSeconds": str(eff["refresh_cooldown_seconds"]),
        },
    )
    w = eff["weather"]
    if w:
        ET.SubElement(
            head,
            _dm("weather"),
            {
                "name": w["name"],
                "latitude": str(w["latitude"]),
                "longitude": str(w["longitude"]),
                "unit": w.get("unit", "celsius"),
            },
        )
    dv = eff["diversions"]
    ET.SubElement(
        head,
        _dm("diversions"),
        {"comic": dv["comic"], "show": " ".join(p for p in diversions.PIECES if dv["show"][p])},
    )
    abs_el_attrs = {}
    if data.get("abs_url"):
        abs_el_attrs["url"] = str(data["abs_url"])
    if data.get("abs_public_url"):
        abs_el_attrs["publicUrl"] = str(data["abs_public_url"])
    ids, _ = _normalize_library_ids(data.get("abs_library_ids"))
    if ids:
        abs_el_attrs["libraryIds"] = ",".join(ids)
    if data.get("abs_token_env"):
        abs_el_attrs["tokenEnv"] = str(data["abs_token_env"])
    if abs_el_attrs:
        ET.SubElement(head, _dm("abs"), abs_el_attrs)
    body = ET.SubElement(root, "body")
    for sec in eff["sections"]:
        cat = ET.SubElement(
            body,
            "outline",
            {
                "text": sec["title"],
                "title": sec["title"],
                _dm("id"): sec["id"],
                _dm("kind"): sec.get("kind", "news"),
                _dm("cap"): str(sec.get("cap", IMPORT_DEFAULT_CAP)),
                _dm("enabled"): "true" if sec.get("enabled", True) else "false",
            },
        )
        for f in sec.get("feeds") or []:
            age = f.get("max_age_hours", IMPORT_DEFAULT_AGE)
            ET.SubElement(
                cat,
                "outline",
                {
                    "type": "rss",
                    "text": f["name"],
                    "title": f["name"],
                    "xmlUrl": f["url"],
                    _dm("maxAgeHours"): str(int(age) if float(age).is_integer() else age),
                    _dm("enabled"): "true" if f.get("enabled", True) else "false",
                },
            )
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


class _ImportError(ValueError):
    pass


def _xml_number(val, cast=float):
    try:
        return cast(val) if val not in (None, "") else None
    except ValueError:
        return None


def _parse_settings_xml(raw: bytes):
    if len(raw) > SETTINGS_BODY_MAX:
        raise _ImportError("The file is larger than 4 MB.")
    if re.search(rb"<!(DOCTYPE|ENTITY)", raw, re.IGNORECASE):
        raise _ImportError(
            "The file declares a DOCTYPE or entities, which a settings file never needs."
        )
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise _ImportError(f"The file is not valid XML ({exc}).") from exc
    if root.tag != "opml" or root.find("body") is None:
        raise _ImportError("The file is not an OPML or Daily Marrow backup.")

    draft, notes = {}, []
    head = root.find("head")
    if head is not None:
        st = head.find(_dm("settings"))
        if st is not None:
            ttl = _xml_number(st.get("fetchTtlSeconds"), int)
            cd = _xml_number(st.get("refreshCooldownSeconds"), int)
            if ttl is not None:
                draft["fetch_ttl_seconds"] = ttl
            if cd is not None:
                draft["refresh_cooldown_seconds"] = cd
        w = head.find(_dm("weather"))
        if w is None and st is not None:
            draft["weather"] = None
        elif w is not None:
            draft["weather"] = {
                "name": w.get("name", ""),
                "unit": w.get("unit", "celsius"),
                "latitude": _xml_number(w.get("latitude")),
                "longitude": _xml_number(w.get("longitude")),
            }
        dv = head.find(_dm("diversions"))
        if dv is not None:
            on = (dv.get("show") or "").split()
            draft["diversions"] = {
                "comic": dv.get("comic", "xkcd"),
                "show": {p: p in on for p in diversions.PIECES},
            }

    sections, by_key, ids = [], {}, set()
    skipped = 0

    def category(el):
        title = (el.get("title") or el.get("text") or "").strip()[:60] if el is not None else ""
        title = title or "Imported"
        key = (el.get(_dm("id")) or title.lower()) if el is not None else "imported"
        if key in by_key:
            return by_key[key]
        sid = (el.get(_dm("id")) or "") if el is not None else ""
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", sid):
            sid = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:28] or "desk"
        base, n = sid, 2
        while sid in ids:
            sid = f"{base[:28]}-{n}"
            n += 1
        ids.add(sid)
        cap = _xml_number(el.get(_dm("cap")), int) if el is not None else None
        sec = {
            "id": sid,
            "title": title,
            "kind": (el.get(_dm("kind")) if el is not None else None) or "news",
            "cap": cap if cap is not None else IMPORT_DEFAULT_CAP,
            "enabled": (el.get(_dm("enabled")) if el is not None else None) != "false",
            "feeds": [],
        }
        by_key[key] = sec
        sections.append(sec)
        return sec

    def walk(el, folder):
        nonlocal skipped
        for child in el.findall("outline"):
            url = (child.get("xmlUrl") or "").strip()
            if not url:
                if folder is None:
                    category(child)
                walk(child, child if folder is None else folder)
                continue
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                skipped += 1
                continue
            sec = category(folder)
            name = (
                (child.get("title") or child.get("text") or parsed.netloc).strip()[:80]
                or parsed.netloc
            )
            taken = {f["name"].lower() for f in sec["feeds"]}
            if any(f["url"] == url for f in sec["feeds"]):
                continue
            base, n = name, 2
            while name.lower() in taken:
                name = f"{base[:74]} ({n})"
                n += 1
            age = _xml_number(child.get(_dm("maxAgeHours")))
            if age is None:
                age = IMPORT_DEFAULT_AGE
            sec["feeds"].append(
                {
                    "name": name,
                    "url": url,
                    "max_age_hours": age,
                    "enabled": child.get(_dm("enabled")) != "false",
                }
            )

    walk(root.find("body"), None)
    if not any(s["feeds"] for s in sections):
        raise _ImportError("The file has no RSS or Atom feeds in it.")
    draft["sections"] = sections
    if skipped:
        notes.append(
            f"{skipped} {'entry' if skipped == 1 else 'entries'} without an http(s) address "
            f"{'was' if skipped == 1 else 'were'} skipped."
        )
    if head is not None:
        ab = head.find(_dm("abs"))
        if ab is not None:
            if ab.get("url"):
                draft["abs_url"] = ab.get("url")
            if ab.get("publicUrl"):
                draft["abs_public_url"] = ab.get("publicUrl")
            if ab.get("libraryIds"):
                draft["abs_library_ids"] = ab.get("libraryIds")
            if ab.get("tokenEnv"):
                draft["abs_token_env"] = ab.get("tokenEnv")
    return draft, notes


def _check_import(draft):
    errors = []
    out = {}
    sections, sec_errors = _validate_sections(
        _prepare_sections_input(draft.get("sections"))
    )
    errors += sec_errors
    out["sections"] = sections
    if "fetch_ttl_seconds" in draft:
        ttl = _int_in(draft["fetch_ttl_seconds"], 0, 7 * 86400)
        if ttl is None or 0 < ttl < 300:
            errors.append(
                "Edition max age in the file must be off, or between 5 minutes and 7 days."
            )
        out["fetch_ttl_seconds"] = ttl
    if "refresh_cooldown_seconds" in draft:
        cd = _int_in(draft["refresh_cooldown_seconds"], 60, 86400)
        if cd is None:
            errors.append("Refresh cooldown in the file must be between 1 minute and 24 hours.")
        out["refresh_cooldown_seconds"] = cd
    if "weather" in draft:
        w, w_errors = _validate_weather(draft["weather"])
        errors += w_errors
        out["weather"] = w
    if "diversions" in draft:
        dv, dv_errors = diversions.validate(draft["diversions"])
        errors += dv_errors
        out["diversions"] = dv
    if "abs_url" in draft:
        val, errs = _validate_http_url_or_empty(draft.get("abs_url"), "ABS API URL")
        errors += errs
        out["abs_url"] = val
    if "abs_public_url" in draft:
        val, errs = _validate_http_url_or_empty(
            draft.get("abs_public_url"), "ABS public URL"
        )
        errors += errs
        out["abs_public_url"] = val
    if "abs_library_ids" in draft:
        val, errs = _normalize_library_ids(draft.get("abs_library_ids"))
        errors += errs
        out["abs_library_ids"] = val
    if "abs_token_env" in draft:
        val = str(draft.get("abs_token_env") or "").strip()
        if val and not _ABS_ENV_RE.fullmatch(val):
            errors.append("ABS token env name must match ABS_TOKEN_[A-Z0-9_]+.")
        out["abs_token_env"] = val
    return (None if errors else out), errors


# --------------------------------------------------------------------------
# Refresh / background work
# --------------------------------------------------------------------------


def _run_user_refresh(uid: str):
    mod = _get_news_fetch()
    fn = getattr(mod, "refresh_user", None) if mod is not None else None
    if not callable(fn):
        raise RuntimeError("news_fetch.refresh_user is unavailable")
    return fn(uid)


def _start_refresh(uid: str, force: bool = False):
    """Start a background refresh for one user. Returns (started, retry_in)."""
    try:
        cooldown = int(config.REFRESH_COOLDOWN_SECONDS)
    except (TypeError, ValueError):
        cooldown = 900
    now = time.time()
    with _refresh_lock:
        if _refresh_state.get("running"):
            return False, 0
        elapsed = now - float(_refresh_last_by_user.get(uid, 0.0))
        if elapsed < cooldown and not force:
            return False, int(cooldown - elapsed)
        if not force and not _refresh_limiter().allow(uid):
            return False, max(1, int(cooldown or 60))
        _refresh_state.update(
            running=True, last_started=now, last_error=None, user_id=uid
        )
        _refresh_last_by_user[uid] = now

    def run():
        rc = 0
        err = None
        try:
            result = _run_user_refresh(uid)
            if isinstance(result, dict):
                rc_val = result.get("rc", 0)
                rc = rc_val if isinstance(rc_val, int) else 0
        except Exception as exc:  # noqa: BLE001
            rc = -1
            err = str(exc)
            sys.stderr.write(f"refresh failed for {uid}: {exc}\n")
        finally:
            with _refresh_lock:
                _refresh_state.update(running=False, last_rc=rc, last_error=err)

    threading.Thread(target=run, name=f"refresh-{uid}", daemon=True).start()
    return True, 0


def _refresh_status_payload(session: dict | None = None) -> dict:
    with _refresh_lock:
        payload = dict(_refresh_state)
    uid = session.get("uid") if isinstance(session, dict) else None
    edition = ""
    if uid:
        ed = storage.load_user_edition(uid)
        if isinstance(ed, dict):
            edition = str(ed.get("generated") or ed.get("edition_id") or "")
    payload["edition"] = edition
    return payload


def _start_background_threads(stop_event: threading.Event) -> None:
    backlog = None
    try:
        backlog = importlib.import_module("backlog_worker")
    except ImportError:
        backlog = None
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"could not load backlog_worker: {exc}\n")
    if backlog is not None:
        fn = getattr(backlog, "start_background", None)
        if callable(fn):
            try:
                try:
                    fn(stop_event)
                except TypeError:
                    fn()
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"could not start backlog worker: {exc}\n")

    try:
        interval = int(config.REFRESH_INTERVAL_MINUTES)
    except (TypeError, ValueError):
        interval = 0
    if interval <= 0:
        return

    def scheduler():
        while not stop_event.wait(interval * 60.0):
            try:
                mod = _get_news_fetch()
                if mod is None:
                    continue
                fn = getattr(mod, "refresh_all_users", None)
                if callable(fn):
                    fn()
                else:
                    rf = getattr(mod, "refresh_user", None)
                    if callable(rf):
                        for user in auth.list_users():
                            rf(user["user_id"])
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"scheduled refresh failed: {exc}\n")

    threading.Thread(target=scheduler, name="refresh-scheduler", daemon=True).start()


# --------------------------------------------------------------------------
# HTTP Handler
# --------------------------------------------------------------------------


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "DailyMarrow/2.0"
    protocol_version = "HTTP/1.1"
    timeout = 30
    LINGER_SECONDS = 2
    LINGER_BYTES = 1024 * 1024
    _linger = False

    # ---- low-level connection handling ---------------------------------

    def parse_request(self):
        self.headers = None  # type: ignore[assignment]
        self._body_consumed = False
        return super().parse_request()

    def finish(self):
        super().finish()
        if self._linger:
            self._drain()

    def _drain(self):
        sock = self.connection
        try:
            sock.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + self.LINGER_SECONDS
            left = self.LINGER_BYTES
            while left > 0:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    break
                sock.settimeout(wait)
                chunk = sock.recv(min(65536, left))
                if not chunk:
                    break
                left -= len(chunk)
        except OSError:
            pass

    def _unread_body(self):
        try:
            unread = int(self.headers.get("Content-Length") or 0) != 0
        except (TypeError, ValueError):
            unread = True
        if unread or self.headers.get("Transfer-Encoding"):
            self.close_connection = self._linger = True

    def _maybe_linger_for_unread(self):
        if self.command not in ("POST", "PUT", "PATCH", "DELETE"):
            return
        if getattr(self, "_body_consumed", True):
            return
        self._unread_body()

    def _send(
        self,
        data,
        ctype="text/html; charset=utf-8",
        status=200,
        cache=False,
        headers=None,
    ):
        if isinstance(data, str):
            data = data.encode("utf-8")
        hdrs = dict(headers or {})
        cache_ctrl = hdrs.pop(
            "Cache-Control", "public, max-age=604800" if cache else "no-cache"
        )
        self._maybe_linger_for_unread()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_ctrl)
        for k, v in {**BASE_HEADERS, **hdrs}.items():
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _json(self, payload, status=200, headers=None):
        self._send(
            json.dumps(payload, default=str),
            "application/json; charset=utf-8",
            status=status,
            headers=headers,
        )

    def _redirect(self, location, status=302):
        self._send(b"", "text/plain; charset=utf-8", status, headers={"Location": location})

    def _file(self, rel, cache=False, base=None):
        base_path = Path(base) if base is not None else Path(config.STATIC_DIR)
        if ".." in str(rel).split("/"):
            self._send("Not found.\n", "text/plain; charset=utf-8", 404)
            return
        try:
            target = (base_path / rel).resolve()
            root = base_path.resolve()
        except OSError:
            self._send("Not found.\n", "text/plain; charset=utf-8", 404)
            return
        if target != root and root not in target.parents:
            self._send("Not found.\n", "text/plain; charset=utf-8", 404)
            return
        if not target.is_file():
            self._send("Not found.\n", "text/plain; charset=utf-8", 404)
            return
        try:
            data = target.read_bytes()
        except OSError:
            self._send("Not found.\n", "text/plain; charset=utf-8", 404)
            return
        ct, _ = mimetypes.guess_type(str(target))
        headers = None
        if target.suffix.lower() == ".html":
            headers = {"Content-Security-Policy": _csp_for(target, data)}
        self._send(
            data, ct or "application/octet-stream", cache=cache, headers=headers
        )

    def _serve_login_page(self):
        base = Path(config.STATIC_DIR)
        target = base / "login.html"
        if target.is_file():
            self._file("login.html")
            return
        html = (
            b"<!doctype html><html><head><meta charset='utf-8'>"
            b"<title>Sign in - Daily Marrow</title></head><body>"
            b"<h1>Daily Marrow</h1>"
            b"<form method='post' action='/login'>"
            b"<label>Username <input name='username' autocomplete='username'></label>"
            b"<label>Password <input type='password' name='password' autocomplete='current-password'></label>"
            b"<button type='submit'>Sign in</button></form></body></html>"
        )
        self._send(
            html,
            "text/html; charset=utf-8",
            headers={"Content-Security-Policy": _csp_for_html(html)},
        )

    # ---- request cookies / auth ----------------------------------------

    def _client_ip(self):
        ip = self.client_address[0]
        if not _is_trusted_proxy(ip):
            return ip
        hops = [h.strip() for h in self.headers.get("X-Forwarded-For", "").split(",")]
        for hop in reversed([h for h in hops if h]):
            if not _is_trusted_proxy(hop):
                return hop
            ip = hop
        return ip

    def _via_https(self):
        if not _is_trusted_proxy(self.client_address[0]):
            return False
        proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        return proto == "https"

    def _session_token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == SESSION_COOKIE:
                return value.strip()
        return ""

    def _session(self):
        token = self._session_token()
        if not token:
            return None
        with _revoked_lock:
            if token in _revoked_sessions:
                return None
        sess = auth.verify_session(token)
        if not isinstance(sess, dict):
            return None
        uid = sess.get("uid") or sess.get("user_id")
        user = auth.get_user(uid) if isinstance(uid, str) else None
        if not user:
            return None
        sess["uid"] = user["user_id"]
        sess["user_id"] = user["user_id"]
        sess["role"] = user.get("role", "user")
        sess["username"] = user.get("username", user["user_id"])
        return sess

    def _cookie_header(self, token: str, max_age: int) -> str:
        secure = ""
        if bool(config.COOKIE_SECURE) or self._via_https():
            secure = "; Secure"
        return (
            f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; "
            f"Max-Age={int(max_age)}{secure}"
        )

    # ---- body parsing / CSRF -------------------------------------------

    def _read_body(self, limit: int):
        if getattr(self, "_body_consumed", False):
            return b""
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return None
        cl = self.headers.get("Content-Length")
        if cl is None:
            self._body_consumed = True
            return b""
        try:
            n = int(cl)
        except (TypeError, ValueError):
            return None
        if n < 0 or n > limit:
            return None
        if n == 0:
            self._body_consumed = True
            return b""
        data = self.rfile.read(n)
        self._body_consumed = True
        if len(data) != n:
            return None
        return data

    def _parse_payload_bytes(self, raw: bytes, ctype: str = ""):
        if not raw:
            return {}
        ctype = ctype.lower()
        if "application/x-www-form-urlencoded" in ctype:
            try:
                q = urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True)
            except UnicodeDecodeError:
                return None
            return {k: (v[-1] if v else "") for k, v in q.items()}
        try:
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, dict):
                return data
        except (ValueError, UnicodeDecodeError):
            pass
        if "application/x-www-form-urlencoded" not in ctype:
            try:
                q = urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True)
                if q and all(len(v) for v in q.values()):
                    return {k: (v[-1] if v else "") for k, v in q.items()}
            except UnicodeDecodeError:
                pass
        return None

    def _read_payload(self, limit=512 * 1024):
        raw = self._read_body(limit)
        if raw is None:
            return None
        ctype = self.headers.get("Content-Type") or ""
        return self._parse_payload_bytes(raw, ctype)

    def _csrf_token(self, payload: dict | None) -> str:
        token = (
            self.headers.get("X-CSRF-Token")
            or self.headers.get("X-CSRFToken")
            or ""
        )
        if not token and isinstance(payload, dict):
            token = str(payload.get("csrf") or payload.get("_csrf") or "")
        return str(token or "")

    def _csrf_ok(self, session: dict, payload: dict | None) -> bool:
        return auth.verify_csrf(session, self._csrf_token(payload))

    def _require_admin(self, session: dict) -> bool:
        if session.get("role") != "admin":
            self._json({"ok": False, "error": "Admin access required."}, 403)
            return False
        return True

    # ---- logging -------------------------------------------------------

    def log_message(self, format, *args):
        try:
            if self.headers is not None:
                who = self._client_ip()
            else:
                who = self.client_address[0]
        except Exception:
            who = self.client_address[0]
        sys.stderr.write(f"{who} - {format % args}\n")

    # ---- GET -----------------------------------------------------------

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)

        if path.startswith("/fonts/"):
            self._file(path.lstrip("/"), cache=True)
            return
        if path in ("/favicon.ico", "/favicon.svg", "/apple-touch-icon.png") or path.startswith(
            "/favicon-"
        ):
            self._file(path.lstrip("/"), cache=True)
            return
        if path == "/login":
            self._serve_login_page()
            return
        if path == "/api/me":
            self._handle_me()
            return
        if path == "/diversions/words.json":
            self._json({"words": diversions.valid_words()})
            return
        if path.startswith("/diversions/img/"):
            name = path[len("/diversions/img/") :]
            if not diversions.IMG_RE.match(name):
                self._send("Not found.\n", "text/plain; charset=utf-8", 404)
                return
            self._file(name, cache=True, base=_diversions_img_dir())
            return

        session = self._session()

        if path == "/refresh-status":
            self._json(_refresh_status_payload(session))
            return
        if path == "/":
            if not session:
                self._redirect("/login")
                return
            self._file("index.html")
            return
        if path == "/settings":
            if not session:
                self._redirect("/login")
                return
            self._file("settings.html")
            return
        if path == "/read":
            self._handle_read(qs, session)
            return

        if not session:
            if path.startswith("/api/") or path in (
                "/edition.json",
                "/weather.json",
                "/diversions.json",
            ):
                self._json(
                    {
                        "ok": False,
                        "error": "Authentication required.",
                        "reason": "unauthenticated",
                    },
                    401,
                )
            else:
                self._send("Not found.\n", "text/plain; charset=utf-8", 404)
            return

        uid = session["uid"]
        if path == "/edition.json" or path == "/api/edition":
            edition = storage.load_user_edition(uid) or _empty_edition(uid)
            self._json(edition)
            return
        if path.startswith("/api/article/"):
            self._serve_sidecar(uid, "article", path[len("/api/article/") :])
            return
        if path.startswith("/api/podcast/"):
            self._serve_sidecar(uid, "podcast", path[len("/api/podcast/") :])
            return
        if path == "/api/settings":
            self._json(_settings_view(uid, session))
            return
        if path == "/api/settings/export":
            data = storage.load_user_settings(uid)
            name = f"daily-marrow-settings-{time.strftime('%Y-%m-%d')}.xml"
            self._send(
                _settings_xml(data),
                "application/xml; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{name}"'},
            )
            return
        if path == "/api/weather" or path == "/weather.json":
            self._json(_weather(storage.load_user_settings(uid)))
            return
        if path == "/api/weather/search":
            q = (qs.get("q", [""])[0] or "").strip()
            if not 2 <= len(q) <= 80:
                self._json(
                    {"ok": False, "error": "Type at least two letters of a place name."}, 400
                )
                return
            try:
                self._json({"ok": True, "results": _geocode(q)})
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"place search failed: {exc}\n")
                self._json(
                    {"ok": False, "error": "The place search is not answering. Try again shortly."},
                    502,
                )
            return
        if path == "/diversions.json":
            day = diversions.pick_date(qs.get("date", [""])[0])
            data = storage.load_user_settings(uid)
            out = diversions.build(
                day,
                diversions.settings_from(data),
                _weather_location(data),
                _diversions_img_dir(),
            )
            self._json(out)
            return
        if path == "/api/refresh-status":
            self._json(_refresh_status_payload(session))
            return
        if path == "/api/admin/users":
            if not self._require_admin(session):
                return
            self._json({"ok": True, "users": auth.list_users()})
            return

        if path.startswith("/api/"):
            self._json({"ok": False, "error": "Not found."}, 404)
        else:
            self._send("Not found.\n", "text/plain; charset=utf-8", 404)

    # ---- POST ----------------------------------------------------------

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path in ("/login", "/api/login", "/api/settings/login"):
            self._handle_login()
            return

        session = self._session()
        if not session:
            self._json(
                {"ok": False, "error": "Authentication required.", "reason": "unauthenticated"},
                401,
            )
            return

        if path == "/api/settings/import":
            self._handle_import(session, parsed)
            return

        limit = SETTINGS_BODY_MAX if path == "/api/settings" else 512 * 1024
        payload = self._read_payload(limit)
        if payload is None:
            self._json({"ok": False, "error": "Bad request."}, 400)
            return
        if not self._csrf_ok(session, payload):
            self._json({"ok": False, "error": "Invalid or missing CSRF token."}, 403)
            return

        uid = session["uid"]
        if path in ("/logout", "/api/logout", "/api/settings/logout"):
            token = self._session_token()
            if token:
                with _revoked_lock:
                    _revoked_sessions.add(token)
            self._json(
                {"ok": True},
                headers={"Set-Cookie": self._cookie_header("", 0)},
            )
            return
        if path in ("/api/refresh", "/refresh"):
            force = bool(payload.get("force"))
            started, retry_in = _start_refresh(uid, force=force)
            payload_out: dict = {
                "ok": True,
                "started": started,
                "running": bool(_refresh_state.get("running")),
            }
            if retry_in:
                payload_out["cooldown"] = True
                payload_out["retry_in"] = retry_in
            self._json(payload_out)
            return
        if path == "/api/settings":
            self._handle_update_settings(session, payload)
            return
        if path == "/api/settings/password":
            self._handle_change_password(session, payload)
            return
        if path == "/api/abs/test":
            self._handle_abs_test(session)
            return
        if path == "/api/admin/users":
            if not self._require_admin(session):
                return
            action = str(payload.get("action") or "").strip().lower()
            if action in ("reset_password", "reset-password", "password"):
                target = str(
                    payload.get("user_id")
                    or payload.get("username")
                    or payload.get("uid")
                    or ""
                )
                if not target:
                    self._json({"ok": False, "error": "A user id or username is required."}, 400)
                    return
                self._handle_admin_password(target, payload)
                return
            self._handle_admin_create(session, payload)
            return
        if path.startswith("/api/admin/users/"):
            if not self._require_admin(session):
                return
            rest = path[len("/api/admin/users/") :]
            parts = rest.split("/")
            uid_target = urllib.parse.unquote(parts[0])
            if len(parts) == 2 and parts[1] == "password":
                self._handle_admin_password(uid_target, payload)
                return
            if len(parts) == 2 and parts[1] == "role":
                self._handle_admin_role(uid_target, payload)
                return
            self._json({"ok": False, "error": "Not found."}, 404)
            return
        if path.startswith("/api/"):
            self._json({"ok": False, "error": "Not found."}, 404)
        else:
            self._send("Not found.\n", "text/plain; charset=utf-8", 404)

    # ---- DELETE --------------------------------------------------------

    def do_DELETE(self):
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        session = self._session()
        if not session:
            self._json(
                {"ok": False, "error": "Authentication required.", "reason": "unauthenticated"},
                401,
            )
            return
        payload = self._read_payload(512 * 1024)
        if payload is None:
            self._json({"ok": False, "error": "Bad request."}, 400)
            return
        if not self._csrf_ok(session, payload):
            self._json({"ok": False, "error": "Invalid or missing CSRF token."}, 403)
            return
        if path.startswith("/api/admin/users/"):
            if not self._require_admin(session):
                return
            uid_target = urllib.parse.unquote(path[len("/api/admin/users/") :])
            if "/" in uid_target:
                self._json({"ok": False, "error": "Not found."}, 404)
                return
            try:
                deleted = auth.delete_user(uid_target)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            if not deleted:
                self._json({"ok": False, "error": "User not found."}, 404)
                return
            self._json({"ok": True, "deleted": uid_target})
            return
        if path.startswith("/api/"):
            self._json({"ok": False, "error": "Not found."}, 404)
        else:
            self._send("Not found.\n", "text/plain; charset=utf-8", 404)

    # ---- auth handlers -------------------------------------------------

    def _handle_me(self):
        session = self._session()
        if not session:
            self._json({"authenticated": False})
            return
        user = auth.get_user(session["uid"]) or {}
        self._json(
            {
                "authenticated": True,
                "user": {
                    "user_id": user.get("user_id", session["uid"]),
                    "username": user.get("username", session["uid"]),
                    "role": user.get("role", session.get("role", "user")),
                },
                "csrf": session.get("csrf", ""),
            }
        )

    def _handle_login(self):
        raw = self._read_body(512 * 1024)
        if raw is None:
            self._json({"ok": False, "error": "Bad request."}, 400)
            return
        ctype = (self.headers.get("Content-Type") or "").lower()
        accept = (self.headers.get("Accept") or "").lower()
        form_mode = (
            "application/x-www-form-urlencoded" in ctype
            and "application/json" not in accept
        )
        payload = self._parse_payload_bytes(raw, ctype)
        if payload is None:
            if form_mode:
                self._redirect("/login?error=bad-request", 303)
            else:
                self._json({"ok": False, "error": "Bad request."}, 400)
            return
        client_ip = self._client_ip()
        if _login_rate_exceeded(client_ip):
            if form_mode:
                self._redirect("/login?error=rate-limited", 303)
            else:
                self._json({"ok": False, "error": "Too many sign-in attempts."}, 429)
            return
        username = str(payload.get("username") or payload.get("user") or "").strip()
        password = str(payload.get("password") or "")
        rec = auth.verify_user(username, password) if username and password else None
        if not rec:
            _record_login_failure(client_ip)
            if form_mode:
                self._redirect("/login?error=invalid", 303)
            else:
                self._json({"ok": False, "error": "Invalid username or password."}, 401)
            return
        _clear_login_failures(client_ip)
        token = auth.create_session(rec["user_id"], rec["role"])
        sess = auth.verify_session(token) or {}
        csrf = sess.get("csrf", "")
        headers = {
            "Set-Cookie": self._cookie_header(token, int(config.COOKIE_TTL_SECONDS))
        }
        if form_mode:
            headers["Location"] = "/"
            self._send(b"", "text/html; charset=utf-8", 303, headers=headers)
            return
        self._json(
            {
                "ok": True,
                "user": {
                    "user_id": rec["user_id"],
                    "username": rec.get("username", rec["user_id"]),
                    "role": rec.get("role", "user"),
                },
                "csrf": csrf,
            },
            headers=headers,
        )

    # ---- edition / sidecar --------------------------------------------

    def _serve_sidecar(self, uid: str, kind: str, raw_id: str):
        sid = urllib.parse.unquote(raw_id).lower()
        if not _HEX_ID_RE.fullmatch(sid):
            self._json({"ok": False, "error": "Not found."}, 404)
            return
        edition = storage.load_user_edition(uid)
        if not isinstance(edition, dict):
            edition = _empty_edition(uid)
        if sid not in _edition_sidecar_ids(edition, kind):
            self._json({"ok": False, "error": "Forbidden."}, 403)
            return
        try:
            if kind == "article":
                sidecar = storage.read_article_sidecar(sid)
            else:
                sidecar = storage.read_podcast_sidecar(sid)
        except ValueError:
            sidecar = None
        if sidecar is None:
            self._json({"ok": False, "error": "Not found."}, 404)
            return
        self._json(sidecar)

    # ---- /read ---------------------------------------------------------

    def _handle_read(self, qs: dict, session: dict | None):
        if not session:
            self._json({"ok": False, "reason": "unauthenticated"}, 401)
            return
        uid = session["uid"]
        url = (qs.get("url", [""])[0] or "").split("#", 1)[0]
        if not url:
            self._json({"ok": False, "reason": "not-in-edition"}, 403)
            return
        edition = storage.load_user_edition(uid)
        if not isinstance(edition, dict):
            edition = _empty_edition(uid)
        mapping = _edition_allowlist(edition)
        item = mapping.get(url)
        if item is None:
            self._json({"ok": False, "reason": "not-in-edition"}, 403)
            return
        if not url.startswith("https://"):
            self._json({"ok": False, "reason": "https-only"}, 403)
            return
        if not _read_limiter().allow(uid):
            self._json({"ok": False, "reason": "rate-limited"}, 429)
            return

        sids = []
        sc = item.get("sidecar") if isinstance(item.get("sidecar"), dict) else None
        if sc and isinstance(sc.get("id"), str) and _HEX_ID_RE.fullmatch(sc["id"]):
            sids.append(sc["id"].lower())
        try:
            auto_sid = storage.article_sidecar_id(url)
        except Exception:
            auto_sid = ""
        if auto_sid and auto_sid not in sids:
            sids.append(auto_sid)

        cached_sidecar = None
        cached_sid = sids[0] if sids else auto_sid
        for cand in sids:
            try:
                found = storage.read_article_sidecar(cand)
            except ValueError:
                found = None
            if isinstance(found, dict):
                raw_prov = found.get("provenance")
                prov = raw_prov if isinstance(raw_prov, dict) else {}
                status = prov.get("status") or found.get("status")
                if status == "ok":
                    cached_sidecar = found
                    cached_sid = cand
                    break
        if cached_sidecar is not None:
            payload = _article_payload(cached_sidecar, url, cached=True)
            payload["sidecar_id"] = cached_sid
            self._json(payload, 200)
            return

        if not _read_semaphore.acquire(blocking=False):
            self._json({"ok": False, "reason": "busy"}, 503)
            return
        try:
            try:
                security.validate_public_url(url)
            except security.UnsafeURLError:
                self._json({"ok": False, "reason": "blocked"}, 403)
                return
            except security.FetchError:
                pass
            ext = _get_extractor()
            fn = getattr(ext, "extract_article", None) if ext is not None else None
            if not callable(fn):
                self._json({"ok": False, "reason": "extractor-unavailable"}, 503)
                return
            feed_summary = str(item.get("summary") or item.get("feed_summary") or "")
            try:
                sidecar = fn(url, feed_summary=feed_summary)
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"live extraction failed for {url}: {exc}\n")
                self._json({"ok": False, "reason": "extract-failed"}, 502)
                return
            if not isinstance(sidecar, dict):
                self._json({"ok": False, "reason": "extract-failed"}, 502)
                return
            sidecar = dict(sidecar)
            write_id = cached_sid or auto_sid
            cand_id = sidecar.get("id")
            if isinstance(cand_id, str) and _HEX_ID_RE.fullmatch(cand_id):
                write_id = cand_id.lower()
            if not write_id:
                self._json({"ok": False, "reason": "extract-failed"}, 502)
                return
            sidecar.setdefault("id", write_id)
            try:
                storage.write_article_sidecar(write_id, sidecar)
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"could not write article sidecar: {exc}\n")
            payload = _article_payload(sidecar, url, cached=False)
            payload["sidecar_id"] = write_id
            status = payload.get("provenance", {}).get("status")
            if payload.get("ok") or status in ("degraded", "paywalled", "blocked"):
                http_status = 200
            else:
                http_status = 502
            self._json(payload, http_status)
        finally:
            _read_semaphore.release()

    # ---- settings ------------------------------------------------------

    def _handle_update_settings(self, session: dict, payload: dict):
        uid = session["uid"]
        errors = []
        clean: dict = {}
        reset_sections = False

        if "sections" in payload:
            raw_sections = payload.get("sections")
            if raw_sections is None:
                reset_sections = True
            else:
                sections, sec_errors = _validate_sections(
                    _prepare_sections_input(raw_sections)
                )
                errors += sec_errors
                if sections is not None:
                    clean["sections"] = sections
        elif "feeds" in payload:
            sections, sec_errors = _feeds_to_sections(payload.get("feeds"))
            errors += sec_errors
            if sections is not None:
                clean["sections"] = sections

        for key, label in (("abs_url", "ABS API URL"), ("abs_public_url", "ABS public URL")):
            if key in payload:
                val, errs = _validate_http_url_or_empty(payload.get(key), label)
                errors += errs
                clean[key] = val
        if "abs_library_ids" in payload:
            val, errs = _normalize_library_ids(payload.get("abs_library_ids"))
            errors += errs
            clean["abs_library_ids"] = val
        if "abs_token_env" in payload:
            val = str(payload.get("abs_token_env") or "").strip()
            if val and not _ABS_ENV_RE.fullmatch(val):
                errors.append("ABS token env name must match ABS_TOKEN_[A-Z0-9_]+.")
            clean["abs_token_env"] = val
        if "fetch_ttl_seconds" in payload:
            ttl = _int_in(payload.get("fetch_ttl_seconds"), 0, 7 * 86400)
            if ttl is None or (0 < ttl < 300):
                errors.append("Edition max age must be off, or between 5 minutes and 7 days.")
            else:
                clean["fetch_ttl_seconds"] = ttl
        if "refresh_cooldown_seconds" in payload:
            cd = _int_in(payload.get("refresh_cooldown_seconds"), 60, 86400)
            if cd is None:
                errors.append("Refresh cooldown must be between 1 minute and 24 hours.")
            else:
                clean["refresh_cooldown_seconds"] = cd
        if "weather" in payload:
            w, w_errors = _validate_weather(payload.get("weather"))
            errors += w_errors
            clean["weather"] = w
        if "diversions" in payload:
            dv, dv_errors = diversions.validate(payload.get("diversions"))
            errors += dv_errors
            if dv is not None:
                clean["diversions"] = dv
        if "podcast_filters" in payload:
            pf = payload.get("podcast_filters")
            if pf is not None and not isinstance(pf, dict):
                errors.append("Podcast filters must be an object.")
            else:
                clean["podcast_filters"] = pf if isinstance(pf, dict) else {}
        if "timezone" in payload:
            tz = str(payload.get("timezone") or "").strip()
            if len(tz) > 64:
                errors.append("Timezone name is too long.")
            else:
                clean["timezone"] = tz

        token_value = ""
        clear_token = bool(payload.get("clear_abs_token") or payload.get("abs_token_clear"))
        if "abs_token" in payload and payload.get("abs_token") is not None:
            raw_token = payload.get("abs_token")
            if not isinstance(raw_token, str):
                errors.append("ABS token must be a string.")
            else:
                token_value = raw_token.strip()
                if token_value and not auth.secrets_vault_enabled():
                    errors.append(
                        "MARROW_SECRET_KEY is not set, so tokens cannot be stored in the "
                        "encrypted vault. Set MARROW_SECRET_KEY (and restart), or configure "
                        "ABS_TOKEN_<USERNAME> / abs_token_env in the environment instead."
                    )
        if errors:
            self._json(
                {"ok": False, "errors": errors, "error": errors[0] if errors else "Invalid settings."},
                400,
            )
            return

        path = storage.user_settings_path(uid)
        with storage.locked_json(path, {}) as (data, save):
            if not isinstance(data, dict):
                data = {}
            if reset_sections:
                data.pop("sections", None)
            for k, v in clean.items():
                if k == "weather" and v is None:
                    data.pop("weather", None)
                else:
                    data[k] = v
            # Never write secret values into settings.json.
            data.pop("abs_token", None)
            data.pop("abs_password", None)
            data["updated"] = storage.now_iso()
            save()

        if token_value:
            try:
                auth.save_user_secret(uid, token_value)
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": f"Could not store token: {exc}"}, 500)
                return
        elif clear_token:
            auth.delete_user_secret(uid)

        started = False
        if payload.get("refresh_now"):
            started, _retry = _start_refresh(uid, force=True)
        view = _settings_view(uid, session)
        view.update(ok=True, refresh_started=started)
        self._json(view)

    def _handle_change_password(self, session: dict, payload: dict):
        uid = session["uid"]
        current = str(
            payload.get("current_password") or payload.get("current") or ""
        )
        new = str(payload.get("new_password") or payload.get("new") or "")
        user = auth.get_user(uid)
        if not user or not auth.verify_user(user["user_id"], current):
            self._json({"ok": False, "error": "The current password is not right."}, 403)
            return
        if len(new) < 8:
            self._json(
                {"ok": False, "error": "Choose a password of at least 8 characters."}, 400
            )
            return
        if not auth.set_password(uid, new):
            self._json({"ok": False, "error": "Account not found."}, 404)
            return
        self._json({"ok": True})

    def _handle_import(self, session: dict, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        raw = self._read_body(SETTINGS_BODY_MAX)
        if raw is None:
            msg = "The request body is too large or malformed."
            self._json({"ok": False, "errors": [msg], "error": msg}, 400)
            return
        ctype = (self.headers.get("Content-Type") or "").lower()
        payload: dict = {}
        xml_bytes = raw
        apply_changes = True
        if "application/json" in ctype or raw.lstrip()[:1] == b"{":
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._json(
                    {"ok": False, "errors": ["Malformed JSON body."], "error": "Malformed JSON body."},
                    400,
                )
                return
            if not isinstance(obj, dict):
                self._json(
                    {"ok": False, "errors": ["Malformed JSON body."], "error": "Malformed JSON body."},
                    400,
                )
                return
            payload = obj
            xml_text = obj.get("xml") or obj.get("opml") or obj.get("content") or ""
            xml_bytes = str(xml_text).encode("utf-8")
            apply_changes = obj.get("apply", True) is not False
        if "apply" in qs:
            apply_changes = (qs.get("apply", ["1"])[0] or "1").lower() not in ("0", "false", "no")
        if not self._csrf_ok(session, payload):
            self._json({"ok": False, "error": "Invalid or missing CSRF token."}, 403)
            return
        if not xml_bytes.strip():
            msg = "No OPML content was supplied."
            self._json({"ok": False, "errors": [msg], "error": msg}, 400)
            return
        try:
            draft, notes = _parse_settings_xml(xml_bytes)
        except _ImportError as exc:
            self._json({"ok": False, "errors": [str(exc)], "error": str(exc)}, 400)
            return
        clean, errors = _check_import(draft)
        if errors:
            self._json(
                {
                    "ok": False,
                    "errors": [
                        "The file was read, but: " + e for e in errors[:20]
                    ],
                },
                400,
            )
            return
        if not isinstance(clean, dict):
            msg = "The file could not be validated."
            self._json({"ok": False, "errors": [msg], "error": msg}, 400)
            return
        if apply_changes:
            uid = session["uid"]
            path = storage.user_settings_path(uid)
            with storage.locked_json(path, {}) as (data, save):
                if not isinstance(data, dict):
                    data = {}
                for k, v in clean.items():
                    if k == "weather" and v is None:
                        data.pop("weather", None)
                    else:
                        data[k] = v
                data.pop("abs_token", None)
                data["updated"] = storage.now_iso()
                save()
        n_feeds = sum(len(sec.get("feeds") or []) for sec in clean["sections"])
        result = {
            "ok": True,
            "draft": clean,
            "notes": notes,
            "summary": {"categories": len(clean["sections"]), "feeds": n_feeds},
            "saved": bool(apply_changes),
        }
        self._json(result)

    # ---- ABS test ------------------------------------------------------

    def _handle_abs_test(self, session: dict):
        uid = session["uid"]
        settings = storage.load_user_settings(uid)
        token = auth.resolve_user_abs_token(uid, settings)
        if not token:
            self._json(
                {
                    "ok": False,
                    "error": "No Audiobookshelf token is configured for this account.",
                },
                400,
            )
            return
        base = str(settings.get("abs_url") or "").strip()
        if not base:
            self._json(
                {"ok": False, "error": "Set the Audiobookshelf API URL first."}, 400
            )
            return
        mod = _get_podcast_ingest()
        cls = getattr(mod, "AudiobookshelfClient", None) if mod is not None else None
        if cls is None:
            self._json(
                {"ok": False, "error": "podcast_ingest module is unavailable."}, 503
            )
            return
        try:
            client = cls(base, token, timeout=20)
            libs = client.list_podcast_libraries()
            if isinstance(libs, (list, tuple)):
                lib_list = list(libs)
                count = len(lib_list)
            elif isinstance(libs, dict):
                vals = libs.get("libraries")
                lib_list = vals if isinstance(vals, list) else []
                count = len(lib_list) if isinstance(vals, list) else int(libs.get("count", 0))
            else:
                lib_list = []
                count = int(libs or 0)
        except Exception as exc:  # noqa: BLE001
            self._json({"ok": False, "error": str(exc)[:300]}, 502)
            return
        public_url = str(settings.get("abs_public_url") or base)
        self._json(
            {
                "ok": True,
                "message": "Connected to Audiobookshelf.",
                "library_count": count,
                "count": count,
                "libraries": lib_list if lib_list else count,
                "podcast_libraries": lib_list,
                "public_url": public_url,
            }
        )

    # ---- admin ---------------------------------------------------------

    def _handle_admin_create(self, session: dict, payload: dict):
        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        role = str(payload.get("role") or "user").strip().lower()
        try:
            uid = auth.create_user(username, password, role=role)
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc)}, 400)
            return
        user = auth.get_user(uid) or {"user_id": uid, "username": username, "role": role}
        self._json({"ok": True, "user": user})

    def _handle_admin_password(self, target_uid: str, payload: dict):
        target = auth.get_user(target_uid)
        if not target:
            self._json({"ok": False, "error": "User not found."}, 404)
            return
        password = str(
            payload.get("password")
            or payload.get("new_password")
            or payload.get("new")
            or ""
        )
        try:
            ok = auth.set_password(target["user_id"], password)
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc)}, 400)
            return
        if not ok:
            self._json({"ok": False, "error": "User not found."}, 404)
            return
        self._json({"ok": True})

    def _handle_admin_role(self, target_uid: str, payload: dict):
        target = auth.get_user(target_uid)
        if not target:
            self._json({"ok": False, "error": "User not found."}, 404)
            return
        role = str(payload.get("role") or "").strip().lower()
        if role not in ("admin", "user"):
            self._json({"ok": False, "error": "Role must be admin or user."}, 400)
            return
        if target.get("role") == "admin" and role == "user":
            admins = [u for u in auth.list_users() if u.get("role") == "admin"]
            if len(admins) <= 1:
                self._json(
                    {"ok": False, "error": "Cannot demote the last admin account."}, 400
                )
                return
        try:
            ok = auth.set_role(target["user_id"], role)
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc)}, 400)
            return
        self._json({"ok": bool(ok), "user": auth.get_user(target["user_id"])})


# --------------------------------------------------------------------------
# Server / main
# --------------------------------------------------------------------------


class ThreadingServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


ThreadingHTTPServer = ThreadingServer


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="DailyMarrow+ server")
    parser.add_argument("--host", default=None, help="bind address")
    parser.add_argument("--port", type=int, default=None, help="bind port")
    args = parser.parse_args(argv)

    Path(config.NEWS_DIR).mkdir(parents=True, exist_ok=True)
    host = args.host if args.host is not None else str(config.HOST)
    port = int(args.port) if args.port is not None else int(config.PORT)

    try:
        auth.ensure_bootstrap_admin()
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"bootstrap admin failed: {exc}\n")

    try:
        srv = ThreadingServer((host, port), Handler)
    except OSError as exc:
        sys.stderr.write(f"cannot bind {host}:{port}: {exc}\n")
        return 1

    stop_event = threading.Event()
    _start_background_threads(stop_event)
    print(f"DailyMarrow listening on http://{host}:{port}/", flush=True)
    print(f"Data folder: {storage.news_dir()}", flush=True)

    def _stop(signum, frame):
        stop_event.set()
        raise KeyboardInterrupt

    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGTERM, _stop)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
