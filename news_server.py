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
import copy
import gzip
import hashlib
import http.server
import importlib.util
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import signal
import socket
import socketserver
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

try:
    import zoneinfo
except ImportError:  # pragma: no cover
    zoneinfo = None  # type: ignore[assignment]

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import asr_client  # noqa: E402
import auth  # noqa: E402
import backlog_worker  # noqa: E402
import backup  # noqa: E402
import config  # noqa: E402
import diversions  # noqa: E402
import extractor  # noqa: E402
import feed_discover  # noqa: E402
import login_throttle  # noqa: E402
import news_fetch  # noqa: E402
import observability  # noqa: E402
import podcast_ingest  # noqa: E402
import reader_notes  # noqa: E402
import reading_rules  # noqa: E402
import search_index  # noqa: E402
import security  # noqa: E402
import settings_io  # noqa: E402
import storage  # noqa: E402
import text_utils  # noqa: E402
import weather  # noqa: E402

SESSION_COOKIE = "marrow_session"
COMPRESS_MIN_BYTES = 1024
ETAG_PATHS = frozenset(
    {
        "/edition.json",
        "/api/edition",
        "/api/saved",
        "/api/archive",
        "/api/search",
    }
)

mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("application/json", ".json")
mimetypes.add_type("image/vnd.microsoft.icon", ".ico")
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("audio/mp4", ".m4b")
mimetypes.add_type("audio/ogg", ".oga")

# --------------------------------------------------------------------------
# Generic helpers
# --------------------------------------------------------------------------

_HEX_ID_RE = re.compile(r"^[A-Fa-f0-9]{8,128}$")
_ABS_ENV_RE = re.compile(r"^ABS_TOKEN_[A-Z0-9_]+$")
_INLINE_SCRIPT_RE = re.compile(rb"<script>(.*?)</script>", re.DOTALL)
_CSP_CACHE: dict[Path, tuple[int, str]] = {}
_CSP_CACHE_LOCK = threading.Lock()
_PROXY_CACHE: dict = {"spec": None, "nets": []}
_PROXY_CACHE_LOCK = threading.Lock()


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
    with _PROXY_CACHE_LOCK:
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


def _csp_from_bytes(data: bytes) -> str:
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


def _csp_for(target: Path, data: bytes) -> str:
    """CSP header for an HTML file, with hashes of its inline scripts."""
    try:
        mtime = target.stat().st_mtime_ns
    except OSError:
        mtime = 0
    with _CSP_CACHE_LOCK:
        hit = _CSP_CACHE.get(target)
        if hit and hit[0] == mtime:
            return hit[1]
    header = _csp_from_bytes(data)
    with _CSP_CACHE_LOCK:
        _CSP_CACHE[target] = (mtime, header)
    return header


# --------------------------------------------------------------------------
# Rate limiters / runtime state
# --------------------------------------------------------------------------

_read_semaphore = threading.BoundedSemaphore(3)
_resummarize_semaphore = threading.BoundedSemaphore(2)
_read_limit_state: dict[str, object] = {"limit": None, "limiter": None}
_refresh_limit_state: dict[str, object] = {"limit": None, "limiter": None}
_resummarize_limit_state: dict[str, object] = {"limit": None, "limiter": None}
_login_limit_state: dict[str, object] = {"limit": None, "limiter": None}
_abs_limit_state: dict[str, object] = {"limit": None, "limiter": None}
_discover_limit_state: dict[str, object] = {"limit": None, "limiter": None}
_limit_lock = threading.Lock()
_login_gate = threading.Lock()
_login_slots = threading.BoundedSemaphore(4)


def _limiter_for(state: dict, limit: int):
    with _limit_lock:
        if state.get("limit") != limit or state.get("limiter") is None:
            state["limiter"] = security.TokenBucketRateLimiter(limit, 60.0)
            state["limit"] = limit
        return state["limiter"]


def _read_limiter():
    return _limiter_for(_read_limit_state, int(config.READ_RATE_PER_MINUTE))


def _login_limiter():
    return _limiter_for(_login_limit_state, max(1, int(config.LOGIN_RATE_PER_MINUTE)))


def _login_rate_exceeded(ip: str) -> bool:
    return _login_limiter().exceeded(ip)


def _record_login_failure(ip: str) -> None:
    _login_limiter().record(ip)


def _clear_login_failures(ip: str) -> None:
    _login_limiter().clear(ip)


def _refresh_limiter():
    return _limiter_for(_refresh_limit_state, 30)


def _resummarize_limiter():
    return _limiter_for(_resummarize_limit_state, 10)


def _abs_test_limiter():
    return _limiter_for(_abs_limit_state, 10)


def _discover_limiter():
    return _limiter_for(_discover_limit_state, 20)


_refresh_lock = threading.Lock()
_refresh_states: dict[str, dict] = {}


def _new_refresh_state() -> dict:
    return {
        "running": False,
        "last_rc": None,
        "last_started": 0.0,
        "last_error": None,
    }


def _refresh_state_for(uid: str) -> dict:
    state = _refresh_states.get(uid)
    if state is None:
        state = _new_refresh_state()
        _refresh_states[uid] = state
    return state


def _refresh_snapshot(uid: str | None) -> dict:
    if not uid:
        return _new_refresh_state()
    with _refresh_lock:
        state = _refresh_states.get(uid)
        return dict(state) if state is not None else _new_refresh_state()


def reset_runtime_state() -> None:
    """Clear in-memory limiter/cache/refresh state (used by tests)."""
    with _limit_lock:
        _read_limit_state.update(limit=None, limiter=None)
        _refresh_limit_state.update(limit=None, limiter=None)
        _login_limit_state.update(limit=None, limiter=None)
        _abs_limit_state.update(limit=None, limiter=None)
        _discover_limit_state.update(limit=None, limiter=None)
    with _refresh_lock:
        _refresh_states.clear()
    with _weather_lock:
        _weather_cache.clear()
    with _CSP_CACHE_LOCK:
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
            "articles_filtered": 0,
            "podcasts_total": 0,
            "podcasts_transcribed": 0,
            "podcasts_pending": 0,
            "feeds_failed": 0,
        },
        "lead_story": None,
        "front_layout": {"secondaries": []},
        "sections": [],
        "feed_errors": [],
        "generated": "",
        "generated_human": "",
        "masthead_date": "",
        "errors": [],
        "curated": {"title": "Watch & Listen", "items": []},
    }


def _edition_view(uid: str) -> dict:
    """Return a user's edition view with user-scoped read-state merged in."""
    edition = storage.load_user_edition(uid) or _empty_edition(uid)
    view = copy.deepcopy(edition)
    try:
        view["read_urls"] = storage.load_read_urls(uid)
    except Exception:
        view["read_urls"] = []
    settings = storage.load_user_settings(uid)
    view["block_remote_images"] = bool(
        settings.get("block_remote_images") if isinstance(settings, dict) else False
    )
    return view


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


def _resolve_podcast_audio_path(sidecar: dict | None) -> Path | None:
    if not isinstance(sidecar, dict):
        return None
    audio = sidecar.get("audio")
    if not isinstance(audio, dict):
        return None
    relative = str(audio.get("relative_path") or "").strip()
    if not relative:
        return None
    resolved = security.safe_join_under(config.ABS_LOCAL_MEDIA_DIR, relative)
    if resolved is None:
        return None
    try:
        if not resolved.is_file() or not os.access(resolved, os.R_OK):
            return None
    except OSError:
        return None
    return resolved


def _parse_byte_range(header: str, size: int) -> tuple[int, int] | None:
    """Parse one HTTP Range header; return inclusive (start, end) or None."""
    if size <= 0:
        return None
    raw = str(header or "").strip()
    if not raw.lower().startswith("bytes="):
        return None
    spec = raw[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    left, _, right = spec.partition("-")
    try:
        if not left:
            suffix = int(right)
            if suffix <= 0:
                return None
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(left)
            end = int(right) if right else size - 1
    except ValueError:
        return None
    if start < 0 or start >= size or end < start:
        return None
    return start, min(end, size - 1)


def _reader_ok(link: str) -> bool:
    return bool(news_fetch.reader_ok(link))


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


def _user_read_allowlist(uid: str, edition: dict | None) -> dict[str, dict]:
    """Edition articles plus the user's saved/archived articles by canonical URL."""
    mapping = _edition_allowlist(edition)
    for library in (storage.load_user_saved(uid), storage.load_user_archive(uid)):
        for raw_sid, entry in (library or {}).items():
            sid = str(raw_sid or "").lower()
            if not _HEX_ID_RE.fullmatch(sid) or not isinstance(entry, dict):
                continue
            raw_url = entry.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue
            try:
                canonical = storage.canonicalize_url(raw_url)
            except Exception:
                continue
            if not canonical or not _reader_ok(canonical):
                continue
            if storage.article_sidecar_id(canonical) != sid:
                continue
            if canonical in mapping:
                continue
            mapping[canonical] = {
                "canonical_url": canonical,
                "title": str(entry.get("title") or ""),
                "source": str(entry.get("source") or ""),
                "published_at": str(entry.get("published_at") or ""),
                "summary": "",
                "reader": True,
                "sidecar": {"type": "article", "id": sid, "status": "pending"},
            }
    return mapping


def _apply_read_patch(
    edition: dict, item: dict, sidecar: dict, sidecar_id: str, status: str
) -> bool:
    prov = sidecar.get("provenance")
    prov = prov if isinstance(prov, dict) else {}
    old_sc = item.get("sidecar")
    old_status = old_sc.get("status") if isinstance(old_sc, dict) else None
    old_id = old_sc.get("id") if isinstance(old_sc, dict) else None
    body_text = sidecar.get("body_text") or ""
    try:
        word_count = int(prov.get("word_count") or 0)
    except (TypeError, ValueError):
        word_count = 0
    if word_count <= 0:
        word_count = len(str(body_text).split())
    item["sidecar"] = {
        "type": "article",
        "id": sidecar_id,
        "status": status,
        "extractor": str(prov.get("extractor") or sidecar.get("extractor") or ""),
        "extracted_at": (
            prov.get("fetched_at")
            or prov.get("extracted_at")
            or sidecar.get("extracted_at")
            or storage.now_iso()
        ),
        "word_count": word_count,
    }
    try:
        item["excerpt"] = news_fetch._make_excerpt(
            body_text, item.get("summary") or item.get("excerpt") or ""
        )
        item["read_time_minutes"] = news_fetch._estimate_read_time(
            word_count, body_text or item.get("summary") or ""
        )
    except Exception:
        pass
    try:
        edition["stats"] = news_fetch._compute_stats(
            edition.get("sections") or [], edition.get("feed_errors") or []
        )
    except Exception:
        pass
    return bool(
        old_status != status or old_id != sidecar_id or not isinstance(old_sc, dict)
    )


def _patch_edition_after_read(
    uid: str, edition: dict, item: dict, sidecar: dict, sidecar_id: str, status: str
) -> None:
    """Update the user's stored edition item after a live /read extraction."""
    targets = set()
    for key in ("canonical_url", "link"):
        raw = item.get(key)
        if isinstance(raw, str) and raw.strip():
            targets.add(raw.strip().split("#", 1)[0])
    path = storage.user_edition_path(uid)
    try:
        with storage.locked_json(path, {}) as (stored, save):
            if not isinstance(stored, dict) or not stored:
                return
            changed = False
            for candidate in _iter_edition_items(stored):
                sc = candidate.get("sidecar")
                urls = set()
                for k in ("canonical_url", "link"):
                    raw_url = candidate.get(k)
                    if isinstance(raw_url, str) and raw_url.strip():
                        urls.add(raw_url.strip().split("#", 1)[0])
                sc_id = sc.get("id") if isinstance(sc, dict) else None
                if (targets and urls & targets) or sc_id == sidecar_id:
                    changed = _apply_read_patch(
                        stored, candidate, sidecar, sidecar_id, status
                    ) or changed
                    break
            user_settings = storage.load_user_settings(uid)
            old_lead = stored.get("lead_story")
            old_layout = stored.get("front_layout")
            news_fetch._apply_front_layout(
                stored, settings=user_settings, now_ts=time.time()
            )
            if (
                stored.get("lead_story") != old_lead
                or stored.get("front_layout") != old_layout
            ):
                changed = True
            if changed:
                save()
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"could not patch edition after read: {exc}\n")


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


def _library_article_view(entry: dict, sidecar_id: str, *, time_key: str) -> dict | None:
    sid = str(sidecar_id or "").lower()
    if not _HEX_ID_RE.fullmatch(sid):
        return None
    entry = entry if isinstance(entry, dict) else {}
    sidecar = None
    try:
        sidecar = storage.read_article_sidecar(sid)
    except Exception:
        sidecar = None
    if not isinstance(sidecar, dict):
        sidecar = {}
    prov = sidecar.get("provenance")
    prov = prov if isinstance(prov, dict) else {}
    status = str(prov.get("status") or sidecar.get("status") or ("missing" if not sidecar else "pending"))
    url = str(entry.get("url") or sidecar.get("canonical_url") or sidecar.get("final_url") or "")
    title = str(entry.get("title") or sidecar.get("title") or url or "Untitled story")
    item = {
        "url": url,
        "sidecar_id": sid,
        "title": title,
        "source": str(entry.get("source") or ""),
        "feed_url": str(entry.get("feed_url") or ""),
        "published_at": str(entry.get("published_at") or ""),
        "status": status,
    }
    if entry.get(time_key):
        item[time_key] = str(entry.get(time_key))
    raw_tags = entry.get("tags")
    if isinstance(raw_tags, list):
        tags = [str(tag) for tag in raw_tags if isinstance(tag, str) and tag.strip()]
        if tags:
            item["tags"] = tags
    return item


def _library_page(
    items: dict,
    *,
    q: str = "",
    tag: str = "",
    sort: str = "recent",
    limit: int | None = None,
    offset: int = 0,
    time_key: str,
    sort_fields: tuple[str, ...],
) -> tuple[list[dict], int]:
    q = str(q or "").strip().lower()
    tag = " ".join(str(tag or "").strip().lower().split())
    sort = str(sort or "recent").strip().lower()
    rows = []
    for raw_sid, entry in (items or {}).items():
        sid = str(raw_sid or "").lower()
        if not _HEX_ID_RE.fullmatch(sid) or not isinstance(entry, dict):
            continue
        raw_tags = entry.get("tags")
        tags = [
            " ".join(str(t or "").strip().lower().split())
            for t in (raw_tags if isinstance(raw_tags, list) else [])
        ]
        if tag and tag not in tags:
            continue
        if q:
            haystack = " ".join(
                str(entry.get(key) or "").lower()
                for key in ("title", "source", "url")
            ) + " " + " ".join(tags)
            if q not in haystack:
                continue
        rows.append((sid, entry))
    if sort == "title":
        rows.sort(key=lambda pair: (str(pair[1].get("title") or "").lower(), pair[0]))
    else:
        rows.sort(
            key=lambda pair: tuple(str(pair[1].get(key) or "") for key in sort_fields),
            reverse=(sort != "oldest"),
        )
    total = len(rows)
    start = max(0, int(offset or 0))
    page = rows[start:] if limit is None else rows[start:start + max(1, int(limit))]
    out = []
    for sid, entry in page:
        view = _library_article_view(entry, sid, time_key=time_key)
        if view is not None:
            out.append(view)
    return out, total


def _entry_url_matches(entry: dict, canonical: str) -> bool:
    if not canonical:
        return True
    if not isinstance(entry, dict):
        return False
    raw = entry.get("url")
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        return storage.canonicalize_url(raw) == canonical
    except Exception:
        return False


def _search_sources(uid: str):
    edition_items: dict[str, dict] = {}
    podcast_items: dict[str, dict] = {}
    edition = storage.load_user_edition(uid)
    for item in _iter_edition_items(edition):
        sc = item.get("sidecar") if isinstance(item.get("sidecar"), dict) else {}
        sid = str(sc.get("id") or "").strip().lower()
        if item.get("kind") == "podcast":
            if _HEX_ID_RE.fullmatch(sid):
                podcast_items[sid] = {
                    "url": str(item.get("canonical_url") or item.get("link") or ""),
                    "title": str(item.get("title") or ""),
                    "source": str(item.get("source") or ""),
                    "published_at": str(item.get("published_at") or ""),
                    "kind": "podcast",
                }
            continue
        if not _HEX_ID_RE.fullmatch(sid):
            link = item.get("canonical_url") or item.get("link") or ""
            if isinstance(link, str) and link.strip():
                try:
                    sid = storage.article_sidecar_id(link)
                except Exception:
                    sid = ""
        if not _HEX_ID_RE.fullmatch(sid):
            continue
        edition_items[sid] = {
            "url": str(item.get("canonical_url") or item.get("link") or ""),
            "title": str(item.get("title") or ""),
            "source": str(item.get("source") or ""),
            "feed_url": str(item.get("source_feed_url") or ""),
            "published_at": str(item.get("published_at") or ""),
            "kind": "article",
        }
    return (
        edition_items,
        podcast_items,
        storage.load_user_archive(uid),
        storage.load_user_saved(uid),
    )


def _find_user_article_metadata(uid: str, sid: str, url: str) -> dict:
    """Find article metadata for a URL/sidecar already visible to this user."""
    canonical = storage.canonicalize_url(url) if url else ""
    if canonical and storage.article_sidecar_id(canonical) != sid:
        return {}
    for kind, library in (
        ("saved", storage.load_user_saved(uid)),
        ("archive", storage.load_user_archive(uid)),
    ):
        entry = library.get(sid)
        if not isinstance(entry, dict) or not _entry_url_matches(entry, canonical):
            continue
        meta = dict(entry)
        if kind == "archive":
            meta.pop("archived_at", None)
        if canonical:
            meta["url"] = canonical
        return meta
    edition = storage.load_user_edition(uid)
    for item in _iter_edition_items(edition):
        if item.get("kind") == "podcast":
            continue
        sc = item.get("sidecar") if isinstance(item.get("sidecar"), dict) else {}
        sc_id = str(sc.get("id") or "").lower()
        urls = set()
        for key in ("canonical_url", "link"):
            raw = item.get(key)
            if isinstance(raw, str) and raw.strip():
                try:
                    urls.add(storage.canonicalize_url(raw))
                except Exception:
                    pass
        if canonical:
            if canonical not in urls:
                continue
            if sc_id and sc_id != sid:
                continue
        else:
            if not sid or sc_id != sid:
                continue
        return {
            "url": canonical or str(item.get("canonical_url") or item.get("link") or url),
            "title": str(item.get("title") or ""),
            "source": str(item.get("source") or ""),
            "feed_url": str(item.get("source_feed_url") or ""),
            "published_at": str(item.get("published_at") or ""),
        }
    return {}


# --------------------------------------------------------------------------
# Weather (Open-Meteo implementation lives in weather.py)
# --------------------------------------------------------------------------

WEATHER_URL = weather.WEATHER_URL
GEOCODE_URL = weather.GEOCODE_URL
WEATHER_TTL = weather.WEATHER_TTL
WEATHER_STALE_MAX = weather.WEATHER_STALE_MAX
WEATHER_RETRY = weather.WEATHER_RETRY
WEATHER_DAYS = weather.WEATHER_DAYS
WEATHER_TIMEOUT = weather.WEATHER_TIMEOUT
WEATHER_MAX_BYTES = weather.WEATHER_MAX_BYTES
WEATHER_UNITS = weather.WEATHER_UNITS
_weather_lock = weather.weather_lock
_weather_cache = weather.weather_cache


def _http_json(url, params):
    return weather.http_json(url, params)


def _weather_location(data=None):
    return weather.weather_location(data)


def _num_in(val, lo, hi):
    return weather.num_in(val, lo, hi)


def _int_in(val, lo, hi):
    return weather.int_in(val, lo, hi)


def _validate_weather(raw):
    return weather.validate_weather(raw)


def _shape_forecast(raw, loc):
    return weather.shape_forecast(raw, loc)


def _fetch_forecast(loc):
    return weather.fetch_forecast(loc)


def _weather(data=None):
    return weather.weather(data, fetch_fn=_fetch_forecast)


def _geocode(query):
    return weather.geocode(query)


def _diversions_img_dir() -> Path:
    return storage.news_dir() / "diversions" / "img"


# --------------------------------------------------------------------------
# Settings validation / OPML (implementation lives in settings_io.py)
# --------------------------------------------------------------------------

DM_NS = settings_io.DM_NS
SETTINGS_BODY_MAX = settings_io.SETTINGS_BODY_MAX
IMPORT_DEFAULT_CAP = settings_io.IMPORT_DEFAULT_CAP
IMPORT_DEFAULT_AGE = settings_io.IMPORT_DEFAULT_AGE
SECTION_KINDS = settings_io.SECTION_KINDS
MAX_SECTIONS = settings_io.MAX_SECTIONS
MAX_FEEDS = settings_io.MAX_FEEDS
_dm = settings_io._dm
_load_default_sections = settings_io._load_default_sections
_default_sections = settings_io._default_sections
_catalog = settings_io._catalog
_prepare_sections_input = settings_io._prepare_sections_input
_validate_sections = settings_io._validate_sections
_feeds_to_sections = settings_io._feeds_to_sections
_normalize_library_ids = settings_io._normalize_library_ids
_validate_timezone = settings_io._validate_timezone
_validate_http_url_or_empty = settings_io._validate_http_url_or_empty
_flatten_feeds = settings_io._flatten_feeds
_feed_error_key_map = settings_io._feed_error_key_map
_edition_feed_errors = settings_io._edition_feed_errors


def _safe_feed_health(uid: str, sections: list) -> dict:
    urls = []
    for sec in sections or []:
        if not isinstance(sec, dict):
            continue
        for feed in sec.get("feeds") or []:
            if isinstance(feed, dict):
                url = str(feed.get("url") or "").strip()
                if url and url not in urls:
                    urls.append(url)
    if not urls:
        return {}
    try:
        raw = storage.load_user_state(uid).get("feed_health")
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for url in urls:
        rec = raw.get(url)
        if not isinstance(rec, dict):
            continue
        out[url] = {
            "ok": bool(rec.get("ok")),
            "error": str(rec.get("error") or ""),
            "last_checked_at": str(rec.get("last_checked_at") or ""),
            "last_success_at": str(rec.get("last_success_at") or ""),
        }
    return out


def _safe_library_count(loader, uid: str) -> int:
    try:
        data = loader(uid)
        return len(data) if isinstance(data, dict) else 0
    except Exception:  # noqa: BLE001
        return 0


def _settings_view(
    uid: str, session: dict | None = None, data: dict | None = None
) -> dict:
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
    token_configured = auth.has_abs_token_configured(uid, data)
    user = auth.get_user(uid) or {}
    role = user.get("role", "user")
    try:
        cooldown = int(config.REFRESH_COOLDOWN_SECONDS)
    except (TypeError, ValueError):
        cooldown = 900
    saved_cd = data.get("refresh_cooldown_seconds")
    if isinstance(saved_cd, int) and not isinstance(saved_cd, bool):
        cooldown = saved_cd
    ed = storage.load_user_edition(uid)
    generated = generated_iso = ""
    if isinstance(ed, dict):
        generated = str(ed.get("generated_human") or ed.get("generated_at") or "")
        generated_iso = str(ed.get("generated") or ed.get("generated_at") or "")
    feed_errors = _edition_feed_errors(uid, data)
    raw_feed_errors = []
    if isinstance(ed, dict) and isinstance(ed.get("feed_errors"), list):
        raw_feed_errors = [e for e in ed.get("feed_errors") if isinstance(e, dict)]
    try:
        timezones = sorted(zoneinfo.available_timezones()) if zoneinfo else []
    except Exception:
        timezones = []
    return {
        "sections": sections,
        "feeds": feeds,
        "custom_feeds": isinstance(raw_sections, list),
        "abs_url": str(data.get("abs_url") or ""),
        "abs_public_url": str(data.get("abs_public_url") or ""),
        "abs_library_ids": ids,
        "abs_token_env": str(data.get("abs_token_env") or ""),
        "abs_token_configured": bool(token_configured),
        "refresh_cooldown_seconds": cooldown,
        "weather": _weather_location(data),
        "diversions": diversions.settings_from(data),
        "diversions_options": {
            "pieces": [[p, diversions.PIECE_NAMES[p]] for p in diversions.PIECES],
            "comics": [[c, diversions.COMIC_NAMES[c]] for c in diversions.COMICS],
        },
        "podcast_filters": data.get("podcast_filters") or {},
        "timezone": str(data.get("timezone") or ""),
        "timezones": timezones,
        "hide_unreadable_articles": settings_io._bool_setting(
            data.get("hide_unreadable_articles"), True
        ),
        "require_full_text": settings_io._bool_setting(
            data.get("require_full_text"), True
        ),
        "block_remote_images": settings_io._bool_setting(
            data.get("block_remote_images"), False
        ),
        "reading_rules": reading_rules.normalize(data.get("reading_rules")),
        "feed_errors": feed_errors,
        "feed_error_list": raw_feed_errors,
        "edition_generated": generated,
        "edition_generated_iso": generated_iso,
        "refresh": _refresh_snapshot(uid),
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
        "storage_counts": {
            "saved": _safe_library_count(storage.load_user_saved, uid),
            "archive": _safe_library_count(storage.load_user_archive, uid),
        },
        "feed_health": _safe_feed_health(uid, sections),
        "server": {
            "PORT": int(config.PORT),
            "HOST": str(config.HOST),
            "NEWS_DIR": str(storage.news_dir()),
            "NEWS_STATIC_DIR": str(config.STATIC_DIR),
        },
    }


_effective_settings = settings_io._effective_settings
_settings_xml = settings_io._settings_xml
_ImportError = settings_io._ImportError
_xml_number = settings_io._xml_number
_parse_settings_xml = settings_io._parse_settings_xml
_check_import = settings_io._check_import


# --------------------------------------------------------------------------
# Refresh / background work
# --------------------------------------------------------------------------


def _run_user_refresh(uid: str):
    return news_fetch.refresh_user(uid)


def _refresh_cooldown_for(uid: str) -> int:
    try:
        settings = storage.load_user_settings(uid)
        if isinstance(settings, dict):
            value = settings.get("refresh_cooldown_seconds")
            if isinstance(value, int) and not isinstance(value, bool) and 60 <= value <= 86400:
                return value
    except Exception:
        pass
    try:
        return max(0, int(config.REFRESH_COOLDOWN_SECONDS))
    except (TypeError, ValueError):
        return 900


def _start_refresh(uid: str, force: bool = False):
    """Start a background refresh for one user. Returns (started, retry_in)."""
    cooldown = _refresh_cooldown_for(uid)
    now = time.time()
    with _refresh_lock:
        state = _refresh_state_for(uid)
        if state.get("running"):
            return False, 0
        elapsed = now - float(state.get("last_started") or 0.0)
        if elapsed < cooldown and not force:
            return False, int(cooldown - elapsed)
        if not force and not _refresh_limiter().allow(uid):
            return False, max(1, int(cooldown or 60))
        state.update(running=True, last_started=now, last_error=None)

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
                state = _refresh_states.get(uid)
                if state is not None:
                    state.update(running=False, last_rc=rc, last_error=err)

    threading.Thread(target=run, name=f"refresh-{uid}", daemon=True).start()
    return True, 0


def _refresh_status_payload(session: dict | None = None) -> dict:
    uid = session.get("uid") if isinstance(session, dict) else None
    payload = _refresh_snapshot(uid)
    edition = ""
    if uid:
        ed = storage.load_user_edition(uid)
        if isinstance(ed, dict):
            edition = str(ed.get("generated") or ed.get("edition_id") or "")
    payload["edition"] = edition
    return payload


def _iso_from_epoch(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(epoch)))


def _write_scheduler_status(
    interval_minutes: int,
    *,
    enabled: bool,
    status: str,
    next_run_at: str | None = None,
    last_run_at: str | None = None,
) -> dict:
    try:
        prev = storage.read_scheduler_status()
    except Exception:
        prev = {}
    data = {
        "interval_minutes": int(interval_minutes),
        "enabled": bool(enabled),
        "status": status,
        "last_run_at": last_run_at if last_run_at is not None else prev.get("last_run_at"),
        "next_run_at": next_run_at,
        "updated_at": storage.now_iso(),
    }
    try:
        storage.write_scheduler_status(data)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"could not write scheduler status: {exc}\n")
    return data


_TASK_SAFE_ERROR_ARTICLE = "Article extraction failed — contact admin"
_TASK_SAFE_ERROR_PODCAST = "Audio transcription failed — contact admin"


def _task_user_ids(task: dict) -> list[str]:
    raw_payload = task.get("payload")
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    out: list[str] = []
    seen: set[str] = set()
    sources = (
        task.get("user_ids"),
        payload.get("user_ids"),
        [task.get("user_id")] if task.get("user_id") else None,
        [payload.get("user_id")] if payload.get("user_id") else None,
    )
    for source in sources:
        if isinstance(source, str):
            values = [source]
        elif isinstance(source, list):
            values = source
        else:
            continue
        for uid in values:
            uid_s = str(uid or "").strip()
            if uid_s and uid_s not in seen:
                seen.add(uid_s)
                out.append(uid_s)
    return out


def _task_visible(task: dict, uid: str) -> bool:
    user_ids = _task_user_ids(task)
    if not user_ids:
        return True
    return uid in user_ids


def _normalize_live_stage(task_id: str, record, now_ts: float) -> dict:
    raw = record if isinstance(record, dict) else {}
    try:
        chunk_idx = int(raw.get("chunk_idx") or 0)
    except (TypeError, ValueError):
        chunk_idx = 0
    try:
        chunk_total = int(raw.get("chunk_total") or 1)
    except (TypeError, ValueError):
        chunk_total = 1
    try:
        elapsed = float(raw.get("elapsed_seconds") or 0.0)
    except (TypeError, ValueError):
        elapsed = 0.0
    if elapsed <= 0:
        started = text_utils.parse_iso_epoch(raw.get("started_at"))
        if started is not None:
            elapsed = max(0.0, now_ts - started)
    return {
        "task_id": task_id,
        "stage": str(raw.get("stage") or "running"),
        "chunk_idx": max(0, chunk_idx),
        "chunk_total": max(1, chunk_total),
        "elapsed_seconds": round(max(0.0, elapsed), 2),
        "updated_at": raw.get("updated_at") or "",
    }


def _public_task_view(
    task: dict,
    *,
    uid: str,
    is_admin: bool,
    now_ts: float,
    live_stage: dict | None = None,
    compact: bool = False,
) -> dict:
    raw_payload = task.get("payload")
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    status = str(task.get("status") or "")
    try:
        attempts = int(task.get("attempts") or 0)
    except (TypeError, ValueError):
        attempts = 0
    try:
        max_attempts = int(task.get("max_attempts") or 0)
    except (TypeError, ValueError):
        max_attempts = 0
    next_epoch = text_utils.parse_iso_epoch(task.get("next_attempt_at"))
    if next_epoch is None and isinstance(task.get("next_attempt_at"), (int, float)):
        next_epoch = float(task["next_attempt_at"])
    retrying = status == "pending" and (attempts > 0 or (next_epoch or 0) > now_ts)
    active = status == "running" or (status == "pending" and not retrying)
    title = str(
        payload.get("title")
        or payload.get("episode_title")
        or payload.get("show_title")
        or ""
    )
    view: dict = {
        "id": str(task.get("id") or ""),
        "type": str(task.get("type") or ""),
        "status": status,
        "attempts": attempts,
        "max_attempts": max_attempts,
        "created_at": task.get("created_at"),
        "updated_at": task.get("updated_at"),
        "next_attempt_at": task.get("next_attempt_at"),
        "title": title,
        "retrying": retrying,
        "active": active,
    }
    task_type = str(task.get("type") or "")
    if compact:
        if status == "running":
            claimed_epoch = text_utils.parse_iso_epoch(task.get("claimed_at"))
            elapsed = (
                max(0.0, now_ts - claimed_epoch) if claimed_epoch is not None else 0.0
            )
            if live_stage is not None:
                elapsed = max(elapsed, float(live_stage.get("elapsed_seconds") or 0.0))
            stale_seconds = float(getattr(config, "WORKER_TASK_STALE_SECONDS", 1800))
            view["elapsed_seconds"] = round(elapsed, 2)
            view["stale"] = bool(
                claimed_epoch is not None and now_ts - claimed_epoch > stale_seconds
            )
        if live_stage is not None:
            view["stage"] = live_stage.get("stage")
            view["chunk_idx"] = live_stage.get("chunk_idx")
            view["chunk_total"] = live_stage.get("chunk_total")
            try:
                stage_elapsed = float(live_stage.get("elapsed_seconds") or 0.0)
            except (TypeError, ValueError):
                stage_elapsed = 0.0
            base_elapsed = float(view.get("elapsed_seconds") or 0.0)
            view["elapsed_seconds"] = round(max(base_elapsed, stage_elapsed), 2)
        return view
    if is_admin:
        view["last_error"] = task.get("last_error")
        view["user_ids"] = _task_user_ids(task)
        view["payload"] = copy.deepcopy(payload)
        if task.get("claimed_at"):
            view["claimed_at"] = task.get("claimed_at")
        for key in ("endpoint", "model", "audio_path", "relative_path", "file", "path"):
            if key in task:
                view[key] = task.get(key)
            elif key in payload:
                view[key] = payload.get(key)
            elif key == "endpoint" and isinstance(payload.get("asr"), dict):
                view[key] = payload["asr"].get("endpoint")
            elif key == "model" and isinstance(payload.get("asr"), dict):
                view[key] = payload["asr"].get("model")
        if status == "running":
            claimed_epoch = text_utils.parse_iso_epoch(task.get("claimed_at"))
            elapsed = (
                max(0.0, now_ts - claimed_epoch) if claimed_epoch is not None else 0.0
            )
            if live_stage is not None:
                elapsed = max(elapsed, float(live_stage.get("elapsed_seconds") or 0.0))
            view["elapsed_seconds"] = round(elapsed, 2)
            stale_seconds = float(getattr(config, "WORKER_TASK_STALE_SECONDS", 1800))
            view["stale"] = bool(
                claimed_epoch is not None and now_ts - claimed_epoch > stale_seconds
            )
        err_text = str(task.get("last_error") or "").lower()
        if "timeout" in err_text or "timed out" in err_text:
            try:
                timeout_val = int(config.ASR_TIMEOUT_SECONDS)
            except (TypeError, ValueError):
                timeout_val = 0
            view["timeout_hint"] = (
                f"ASR_TIMEOUT_SECONDS is {timeout_val}s"
                if timeout_val
                else "ASR request timed out"
            )
        if task.get("diagnostic"):
            view["diagnostic"] = task.get("diagnostic")
    else:
        safe_error = None
        if status == "failed" or retrying:
            safe_error = (
                _TASK_SAFE_ERROR_PODCAST
                if task_type == "podcast_transcribe"
                else _TASK_SAFE_ERROR_ARTICLE
            )
        if safe_error is not None:
            view["last_error"] = safe_error
    if live_stage is not None:
        view["stage"] = live_stage.get("stage")
        view["chunk_idx"] = live_stage.get("chunk_idx")
        view["chunk_total"] = live_stage.get("chunk_total")
        try:
            stage_elapsed = float(live_stage.get("elapsed_seconds") or 0.0)
        except (TypeError, ValueError):
            stage_elapsed = 0.0
        base_elapsed = float(view.get("elapsed_seconds") or 0.0)
        view["elapsed_seconds"] = round(max(base_elapsed, stage_elapsed), 2)
        view["live_stage"] = live_stage
    return view


def _tasks_payload(session: dict, *, compact: bool = False) -> dict:
    uid = str(session.get("uid") or "")
    is_admin = session.get("role") == "admin"
    now_ts = time.time()
    try:
        all_tasks = storage.list_tasks()
    except Exception as exc:  # noqa: BLE001
        all_tasks = []
        sys.stderr.write(f"could not list tasks: {exc}\n")
    visible = [task for task in all_tasks if _task_visible(task, uid)]
    visible_ids = {str(task.get("id") or "") for task in visible}

    try:
        raw_stages = storage.load_live_stages()
    except Exception:
        raw_stages = {}
    stage_map = (
        raw_stages.get("stages")
        if isinstance(raw_stages.get("stages"), dict)
        else {
            k: v for k, v in raw_stages.items()
            if isinstance(v, dict) and not isinstance(v, (str, int))
        }
    )
    live_stages: dict[str, dict] = {}
    for task_id, record in (stage_map or {}).items():
        tid = str(task_id)
        if tid not in visible_ids:
            continue
        live_stages[tid] = _normalize_live_stage(tid, record, now_ts)

    active_views: list[dict] = []
    retrying_views: list[dict] = []
    failed_views: list[dict] = []
    recent_done_podcasts: list[dict] = []
    done_count = 0
    skipped_count = 0
    article_done_count = 0
    podcast_done_count = 0
    for task in visible:
        status = str(task.get("status") or "")
        task_id = str(task.get("id") or "")
        live_stage = live_stages.get(task_id)
        if status == "skipped":
            skipped_count += 1
            continue
        if status == "done":
            done_count += 1
            if str(task.get("type") or "") == "podcast_transcribe":
                podcast_done_count += 1
                recent_done_podcasts.append(task)
            else:
                article_done_count += 1
            continue
        view = _public_task_view(
            task,
            uid=uid,
            is_admin=is_admin,
            now_ts=now_ts,
            live_stage=live_stage,
            compact=compact,
        )
        if status == "failed":
            failed_views.append(view)
        elif view.get("retrying"):
            retrying_views.append(view)
        else:
            active_views.append(view)

    recent_done_podcasts.sort(
        key=lambda t: text_utils.parse_iso_epoch(t.get("updated_at"))
        or text_utils.parse_iso_epoch(t.get("created_at"))
        or 0.0,
        reverse=True,
    )
    recent_views = [
        _public_task_view(
            task,
            uid=uid,
            is_admin=is_admin,
            now_ts=now_ts,
            live_stage=live_stages.get(str(task.get("id") or "")),
            compact=compact,
        )
        for task in recent_done_podcasts[:5]
    ]
    tasks_out = active_views + retrying_views + failed_views + recent_views

    try:
        worker_raw = storage.read_worker_status()
    except Exception:
        worker_raw = {}
    hb_raw = worker_raw.get("last_heartbeat_at") if isinstance(worker_raw, dict) else None
    hb_epoch = text_utils.parse_iso_epoch(hb_raw)
    age_seconds = round(max(0.0, now_ts - hb_epoch), 1) if hb_epoch is not None else None
    stale_threshold = 30.0
    stale = hb_epoch is None or age_seconds is None or age_seconds > stale_threshold
    worker = {
        "present": bool(worker_raw),
        "last_heartbeat_at": hb_raw,
        "pid": worker_raw.get("pid") if isinstance(worker_raw, dict) else None,
        "mode": worker_raw.get("mode") if isinstance(worker_raw, dict) else None,
        "age_seconds": age_seconds,
        "stale": bool(stale),
        "alive": bool(not stale),
        "stale_after_seconds": stale_threshold,
    }

    snap = _refresh_snapshot(uid)
    cooldown = _refresh_cooldown_for(uid)
    try:
        last_started = float(snap.get("last_started") or 0.0)
    except (TypeError, ValueError):
        last_started = 0.0
    remaining = (
        max(0, int(cooldown - (now_ts - last_started))) if last_started > 0 else 0
    )
    refresh = {
        **snap,
        "cooldown_seconds": cooldown,
        "cooldown_remaining": remaining,
    }
    if not is_admin and refresh.get("last_error"):
        refresh["last_error"] = "Refresh failed — contact admin"

    try:
        sched_raw = storage.read_scheduler_status()
    except Exception:
        sched_raw = {}
    try:
        configured_interval = int(config.REFRESH_INTERVAL_MINUTES)
    except (TypeError, ValueError):
        configured_interval = 0
    if "interval_minutes" in sched_raw:
        try:
            interval = int(sched_raw.get("interval_minutes") or 0)
        except (TypeError, ValueError):
            interval = configured_interval
    else:
        interval = configured_interval
    if interval <= 0:
        auto_schedule = {
            "id": "edition_print",
            "label": "Edition print",
            "enabled": False,
            "interval_minutes": 0,
            "status": "off",
            "cadence": "off",
            "schedule": "off",
            "last_run_at": sched_raw.get("last_run_at"),
            "next_run_at": None,
            "trigger": "Disabled (REFRESH_INTERVAL_MINUTES=0)",
        }
    else:
        auto_schedule = {
            "id": "edition_print",
            "label": "Edition print",
            "enabled": True,
            "interval_minutes": interval,
            "status": str(sched_raw.get("status") or "active"),
            "cadence": f"Every {interval} minute{'s' if interval != 1 else ''}",
            "schedule": f"Every {interval} minute{'s' if interval != 1 else ''}",
            "last_run_at": sched_raw.get("last_run_at"),
            "next_run_at": sched_raw.get("next_run_at"),
            "trigger": sched_raw.get("next_run_at") or f"Every {interval} minutes",
        }
    try:
        poll_seconds = float(config.WORKER_POLL_SECONDS)
    except (TypeError, ValueError):
        poll_seconds = 15.0
    poll_label = (
        f"Every {int(poll_seconds)}s"
        if poll_seconds >= 1 and poll_seconds == int(poll_seconds)
        else f"Every {poll_seconds:g}s"
    )
    schedules = [
        auto_schedule,
        {
            "id": "backlog_poll",
            "label": "Backlog poll",
            "enabled": True,
            "interval_seconds": poll_seconds,
            "status": "active",
            "cadence": poll_label,
            "schedule": poll_label,
            "trigger": "Worker poll loop",
            "last_run_at": None,
            "next_run_at": None,
        },
        {
            "id": "post_print_retention",
            "label": "Post-print retention",
            "enabled": True,
            "status": "after-print",
            "cadence": "Runs after auto-print",
            "schedule": "Runs after auto-print",
            "trigger": "Runs after auto-print",
            "description": "Prunes terminal queue tasks older than 48h after auto-print",
            "last_run_at": None,
            "next_run_at": None,
        },
    ]

    return {
        "ok": True,
        "is_admin": is_admin,
        "compact": bool(compact),
        "worker": worker,
        "refresh": refresh,
        "schedules": schedules,
        "live_stages": live_stages,
        "tasks": tasks_out,
        "active": active_views,
        "retrying": retrying_views,
        "failed": failed_views,
        "recent": recent_views,
        "done_count": done_count,
        "summary": {
            "active": len(active_views),
            "running": sum(1 for t in active_views if t.get("status") == "running"),
            "pending": sum(1 for t in active_views if t.get("status") == "pending"),
            "retrying": len(retrying_views),
            "failed": len(failed_views),
            "done": done_count,
            "done_count": done_count,
            "skipped": skipped_count,
            "article_done": article_done_count,
            "podcast_done": podcast_done_count,
            "total": max(0, len(visible) - skipped_count),
        },
    }


def _start_background_threads(stop_event: threading.Event) -> list[threading.Thread]:
    threads: list[threading.Thread] = []
    try:
        threads.append(backlog_worker.start_background(stop_event))
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"could not start backlog worker: {exc}\n")

    try:
        interval = int(config.REFRESH_INTERVAL_MINUTES)
    except (TypeError, ValueError):
        interval = 0
    if interval <= 0:
        _write_scheduler_status(0, enabled=False, status="off", next_run_at=None)
        return threads

    interval_seconds = interval * 60.0
    _write_scheduler_status(
        interval,
        enabled=True,
        status="active",
        next_run_at=_iso_from_epoch(time.time() + interval_seconds),
    )

    def scheduler():
        while not stop_event.wait(interval_seconds):
            try:
                news_fetch.refresh_all_users()
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"scheduled refresh failed: {exc}\n")
            finally:
                run_epoch = time.time()
                _write_scheduler_status(
                    interval,
                    enabled=True,
                    status="active",
                    last_run_at=_iso_from_epoch(run_epoch),
                    next_run_at=_iso_from_epoch(run_epoch + interval_seconds),
                )

    scheduler_thread = threading.Thread(
        target=scheduler, name="refresh-scheduler", daemon=True
    )
    scheduler_thread.start()
    threads.append(scheduler_thread)
    return threads


# --------------------------------------------------------------------------
# Runtime AI configuration
# --------------------------------------------------------------------------


def _ai_effective_view() -> dict:
    config.sync_ai_runtime()
    ai_path = storage.ai_config_path()
    raw_file = storage.read_json(ai_path, {})
    file_data = raw_file if isinstance(raw_file, dict) else {}
    env_locked = bool(getattr(config, "AI_CONFIG_ENV_LOCK", False))
    explicit_env = getattr(config, "_ENV_EXPLICIT", set()) or set()
    sources: dict[str, str] = {}
    view: dict = {"ok": True}
    for field, attr in config._AI_FIELD_TO_ATTR.items():
        view[field] = getattr(config, attr, None)
        env_name = config._AI_ENV_NAMES.get(attr, "")
        has_env = bool(attr in explicit_env or (env_name and os.environ.get(env_name)))
        if env_locked:
            sources[field] = "env" if has_env else "default"
        elif file_data.get(field) is not None:
            sources[field] = "webui"
        elif has_env:
            sources[field] = "env"
        else:
            sources[field] = "default"
    view["sources"] = sources
    view["asr_api_key_configured"] = bool(
        str(config.ASR_API_KEY or "").strip()
        or auth.has_system_secret("asr_api_key")
    )
    view["llm_api_key_configured"] = bool(
        str(config.LLM_API_KEY or "").strip()
        or auth.has_system_secret("llm_api_key")
    )
    view["vault_enabled"] = auth.secrets_vault_enabled()
    view["env_locked"] = env_locked
    return view


def _strict_bool(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value in (0, 1):
            return bool(value)
        return None
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in ("true", "1", "yes", "on"):
            return True
        if raw in ("false", "0", "no", "off"):
            return False
    return None


def _ai_save_payload(payload: dict) -> tuple[dict, dict, list[str]]:
    clean_fields: dict = {}
    key_updates: dict = {}
    errors: list[str] = []
    allowed_modes = ("openai", "whisper_cpp", "llama_chat")
    int_bounds = {
        "asr_timeout_seconds": (1, 24 * 3600),
        "asr_max_file_mb": (1, 100_000),
        "asr_chunk_seconds": (0, 24 * 3600),
        "llm_timeout_seconds": (1, 24 * 3600),
        "llm_max_input_chars": (1000, 10_000_000),
    }
    url_fields = {
        "asr_base_url": "ASR base URL",
        "llm_base_url": "LLM base URL",
    }
    for field in config.AI_CONFIG_FIELDS:
        if field not in payload:
            continue
        raw = payload.get(field)
        if raw is None:
            continue
        if field in url_fields:
            value, errs = _validate_http_url_or_empty(raw, url_fields[field])
            if value:
                parsed_url = urllib.parse.urlsplit(value)
                if parsed_url.username is not None or parsed_url.password is not None:
                    errs.append(f"{url_fields[field]} must not include credentials.")
            if errs:
                errors.extend(errs)
            else:
                clean_fields[field] = value.rstrip("/")
        elif field == "asr_api_mode":
            mode = str(raw or "").strip().lower()
            if mode not in allowed_modes:
                errors.append(
                    "ASR API mode must be one of: " + ", ".join(allowed_modes) + "."
                )
            else:
                clean_fields[field] = mode
        elif field in int_bounds:
            lo, hi = int_bounds[field]
            try:
                if isinstance(raw, bool):
                    raise ValueError
                number = int(raw)
            except (TypeError, ValueError):
                errors.append(f"{field} must be an integer between {lo} and {hi}.")
                continue
            if number < lo or number > hi:
                errors.append(f"{field} must be between {lo} and {hi}.")
            else:
                clean_fields[field] = number
        elif field in ("ai_allow_private_network", "abs_audio_http_fallback"):
            parsed = _strict_bool(raw)
            if parsed is None:
                errors.append(f"{field} must be true or false.")
            else:
                clean_fields[field] = parsed
        else:
            clean_fields[field] = str(raw).strip()[:500]

    for field in ("asr_api_key", "llm_api_key"):
        raw = payload.get(field)
        if raw is None:
            continue
        value = str(raw)
        if not value.strip():
            continue
        if not auth.secrets_vault_enabled():
            errors.append(
                "MARROW_SECRET_KEY is not configured; API keys cannot be saved."
            )
        else:
            key_updates[field] = value

    for clear_field, key_field in (
        ("clear_asr_api_key", "asr_api_key"),
        ("clear_llm_api_key", "llm_api_key"),
    ):
        if _strict_bool(payload.get(clear_field)) is True and key_field not in key_updates:
            key_updates[key_field] = None
    return clean_fields, key_updates, errors


def _save_ai_runtime_config(payload: dict) -> tuple[dict, list[str]]:
    if _strict_bool(payload.get("reset")) is True:
        ai_path = storage.ai_config_path()
        with contextlib.suppress(OSError):
            if ai_path.exists():
                ai_path.unlink()
        with contextlib.suppress(Exception):
            auth.delete_system_secret()
        config.sync_ai_runtime(force=True)
        return _ai_effective_view(), []
    clean_fields, key_updates, errors = _ai_save_payload(payload)
    if errors:
        return {}, errors
    ai_path = storage.ai_config_path()
    existing_raw = storage.read_json(ai_path, {})
    merged = dict(existing_raw) if isinstance(existing_raw, dict) else {}
    merged.update(clean_fields)
    if clean_fields or path_exists_safe(ai_path):
        with storage.FileLock(ai_path.with_name(ai_path.name + ".lock")):
            storage.atomic_write_json(ai_path, merged)
    try:
        for field, value in key_updates.items():
            if value is None:
                auth.delete_system_secret(field)
            else:
                auth.save_system_secret(field, value)
    except Exception as exc:  # noqa: BLE001
        return {}, [str(exc)]
    config.sync_ai_runtime(force=True)
    return _ai_effective_view(), []


def path_exists_safe(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _discover_ai_models(draft: dict | None) -> dict:
    draft = draft if isinstance(draft, dict) else {}
    config.sync_ai_runtime()

    def pick(key: str, fallback: str) -> str:
        value = draft.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
        return fallback

    asr_base = pick("asr_base_url", str(config.ASR_BASE_URL or "").strip())
    asr_key = pick("asr_api_key", str(config.ASR_API_KEY or ""))
    llm_base = pick("llm_base_url", str(config.LLM_BASE_URL or "").strip())
    llm_key = pick("llm_api_key", str(config.LLM_API_KEY or ""))
    asr = asr_client.discover_models(asr_base, asr_key, timeout=5.0, kind="asr")
    llm = asr_client.discover_models(llm_base, llm_key, timeout=5.0, kind="llm")
    return {"ok": True, "asr": asr, "llm": llm}


def _probe_with_draft(kind: str, payload: dict | None) -> dict:
    config.sync_ai_runtime()
    overrides: dict = {}
    if isinstance(payload, dict):
        if kind == "asr":
            mapping = {
                "ASR_BASE_URL": ("asr_base_url", "base_url"),
                "ASR_MODEL": ("asr_model", "model"),
                "ASR_API_MODE": ("asr_api_mode", "api_mode"),
            }
            key_names = ("asr_api_key", "api_key")
            key_attr = "ASR_API_KEY"
        else:
            mapping = {
                "LLM_BASE_URL": ("llm_base_url", "base_url"),
                "LLM_MODEL": ("llm_model", "model"),
            }
            key_names = ("llm_api_key", "api_key")
            key_attr = "LLM_API_KEY"
        for attr, names in mapping.items():
            for name in names:
                if name in payload and payload.get(name) is not None:
                    overrides[attr] = str(payload.get(name) or "").strip()
                    break
        for name in key_names:
            if name in payload and payload.get(name) is not None:
                value = str(payload.get(name) or "")
                if value.strip():
                    overrides[key_attr] = value
                break
    saved = {}
    try:
        for attr, value in overrides.items():
            saved[attr] = getattr(config, attr)
            setattr(config, attr, value)
        if kind == "asr":
            return asr_client.probe_asr()
        return asr_client.probe_llm()
    finally:
        for attr, value in saved.items():
            setattr(config, attr, value)


def _episode_trace_keys(
    abs_info: dict,
    show_title: str,
    title: str,
    sid: str,
    remote_path: str,
) -> list[tuple]:
    keys: list[tuple] = []
    item_id = str(abs_info.get("library_item_id") or "").strip()
    ep_id = str(abs_info.get("episode_id") or "").strip()
    if item_id and ep_id:
        keys.append(("abs", item_id, ep_id))
    norm_title = title.strip().lower()
    norm_show = show_title.strip().lower()
    if norm_title:
        keys.append(("title", norm_show, norm_title))
    if sid:
        keys.append(("sid", sid))
    if remote_path:
        keys.append(("path", remote_path))
    return keys


def _podcast_mapping_traces(uid: str, limit: int = 5) -> list[dict]:
    candidates: list[tuple[str, str, str]] = []
    seen_keys: set[tuple] = set()
    edition_has_podcasts = False
    edition = storage.load_user_edition(uid)
    if isinstance(edition, dict):
        sections = edition.get("sections")
        if isinstance(sections, list):
            for section in sections:
                if not isinstance(section, dict):
                    continue
                items = section.get("items")
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    sc_raw = item.get("sidecar")
                    sc = sc_raw if isinstance(sc_raw, dict) else {}
                    is_podcast = (
                        item.get("kind") == "podcast"
                        or sc.get("type") == "podcast"
                        or section.get("kind") in ("podcast", "podcasts")
                    )
                    if not is_podcast:
                        continue
                    edition_has_podcasts = True
                    sid = str(sc.get("id") or "").lower()
                    sidecar = storage.read_podcast_sidecar(sid) if sid else None
                    title = str(item.get("title") or "")
                    show_title = str(item.get("source") or "")
                    remote_path = ""
                    abs_info = item.get("abs")
                    abs_info = abs_info if isinstance(abs_info, dict) else {}
                    if isinstance(sidecar, dict):
                        sc_abs = sidecar.get("abs")
                        if isinstance(sc_abs, dict):
                            abs_info = sc_abs
                        audio_info = sidecar.get("audio")
                        audio_info = audio_info if isinstance(audio_info, dict) else {}
                        title = title or str(abs_info.get("episode_title") or "")
                        show_title = show_title or str(abs_info.get("show_title") or "")
                        remote_path = str(audio_info.get("remote_path") or "")
                    keys = _episode_trace_keys(abs_info, show_title, title, sid, remote_path)
                    if any(k in seen_keys for k in keys):
                        continue
                    seen_keys.update(keys)
                    candidates.append((title, show_title, remote_path))
                    if len(candidates) >= limit:
                        break
                if len(candidates) >= limit:
                    break
    if not edition_has_podcasts and len(candidates) < limit:
        directory = storage.podcast_store_dir()
        entries: list[tuple[int, int, dict]] = []
        try:
            files = list(directory.glob("*.json"))
        except OSError:
            files = []
        for path in files:
            if path.name == "index.json":
                continue
            try:
                mtime_ns = path.stat().st_mtime_ns
            except OSError:
                continue
            sidecar = storage.read_json(path, None)
            if not isinstance(sidecar, dict):
                continue
            audio_info = sidecar.get("audio")
            audio_info = audio_info if isinstance(audio_info, dict) else {}
            has_remote = 1 if str(audio_info.get("remote_path") or "").strip() else 0
            entries.append((has_remote, mtime_ns, sidecar))
        entries.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
        for _has_remote, _mtime, sidecar in entries:
            if len(candidates) >= limit:
                break
            abs_info = sidecar.get("abs")
            abs_info = abs_info if isinstance(abs_info, dict) else {}
            audio_info = sidecar.get("audio")
            audio_info = audio_info if isinstance(audio_info, dict) else {}
            sid = str(sidecar.get("id") or "").lower()
            title = str(abs_info.get("episode_title") or "")
            show_title = str(abs_info.get("show_title") or "")
            remote_path = str(audio_info.get("remote_path") or "")
            keys = _episode_trace_keys(abs_info, show_title, title, sid, remote_path)
            if any(k in seen_keys for k in keys):
                continue
            seen_keys.update(keys)
            candidates.append((title, show_title, remote_path))
    traces: list[dict] = []
    remote_prefix = config.ABS_REMOTE_MEDIA_PREFIX
    local_mount = config.ABS_LOCAL_MEDIA_DIR
    for title, show_title, remote_path in candidates[:limit]:
        resolved, relative, reason = (
            podcast_ingest.resolve_local_audio_path_diagnostic(
                remote_path,
                remote_prefix=remote_prefix,
                local_mount=local_mount,
            )
        )
        prefix_matched = bool(relative) and reason not in (
            "no_audio_path",
            "prefix_mismatch",
        )
        expected_local_path = ""
        exists = False
        readable = False
        if resolved is not None:
            expected_local_path = str(resolved)
            try:
                exists = resolved.is_file()
                readable = bool(exists and os.access(resolved, os.R_OK))
            except OSError:
                exists = False
                readable = False
        elif relative:
            try:
                expected_local_path = str(Path(local_mount) / relative)
            except (TypeError, ValueError):
                expected_local_path = ""
            if reason == "permission_denied" and expected_local_path:
                try:
                    expected_path = Path(expected_local_path)
                    exists = expected_path.is_file()
                    readable = bool(exists and os.access(expected_path, os.R_OK))
                except OSError:
                    exists = False
                    readable = False
        traces.append(
            {
                "title": title,
                "show_title": show_title,
                "abs_remote_path": remote_path,
                "remote_prefix": str(remote_prefix or ""),
                "prefix_matched": bool(prefix_matched),
                "expected_local_path": expected_local_path,
                "exists": bool(exists),
                "readable": bool(readable),
                "reason": reason,
            }
        )
    return traces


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
        self._request_id = observability.new_request_id()
        self._request_started = time.monotonic()
        self._etag_response = False
        self._etag_identity = ""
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

    def _accepts_gzip(self):
        raw = self.headers.get("Accept-Encoding", "") if self.headers else ""
        wildcard = None
        for part in raw.split(","):
            bits = part.strip().split(";")
            enc = bits[0].strip().lower()
            q = 1.0
            for param in bits[1:]:
                key, _, value = param.strip().partition("=")
                if key.strip().lower() == "q":
                    try:
                        q = float(value)
                    except ValueError:
                        q = 1.0
            if enc in ("gzip", "x-gzip"):
                return q > 0
            if enc == "*":
                wildcard = q
        return bool(wildcard and wildcard > 0)

    def _etag_matches(self, etag):
        raw = self.headers.get("If-None-Match", "") if self.headers else ""
        target = etag[2:] if etag.startswith("W/") else etag
        for part in raw.split(","):
            candidate = part.strip()
            if not candidate:
                continue
            if candidate == "*":
                return True
            value = candidate[2:] if candidate.startswith("W/") else candidate
            if value == target:
                return True
        return False

    def _send(
        self,
        data,
        ctype="text/html; charset=utf-8",
        status=200,
        cache=False,
        headers=None,
        compress=True,
    ):
        if isinstance(data, str):
            data = data.encode("utf-8")
        hdrs = dict(headers or {})
        cache_ctrl = hdrs.pop(
            "Cache-Control", "public, max-age=604800" if cache else "no-cache"
        )
        is_json = "application/json" in str(ctype or "").lower()
        if is_json and "Vary" not in hdrs:
            hdrs["Vary"] = "Accept-Encoding, Cookie"
        if (
            data
            and is_json
            and compress
            and status not in (204, 304)
            and len(data) >= COMPRESS_MIN_BYTES
            and not any(k.lower() == "content-encoding" for k in hdrs)
            and self._accepts_gzip()
        ):
            data = gzip.compress(data, compresslevel=6, mtime=0)
            hdrs["Content-Encoding"] = "gzip"
        try:
            secure_request = bool(config.COOKIE_SECURE) or bool(self._via_https())
        except Exception:
            secure_request = bool(config.COOKIE_SECURE)
        if secure_request and "Strict-Transport-Security" not in hdrs:
            hdrs["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if getattr(self, "_request_id", ""):
            hdrs.setdefault("X-Request-ID", self._request_id)
        self._maybe_linger_for_unread()
        self.send_response(status)
        if status not in (204, 304):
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

    def _send_stream(self, stream, ctype, size, *, filename="", headers=None):
        hdrs = dict(headers or {})
        cache_ctrl = hdrs.pop("Cache-Control", "no-cache")
        try:
            secure_request = bool(config.COOKIE_SECURE) or bool(self._via_https())
        except Exception:
            secure_request = bool(config.COOKIE_SECURE)
        if secure_request and "Strict-Transport-Security" not in hdrs:
            hdrs["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if getattr(self, "_request_id", ""):
            hdrs.setdefault("X-Request-ID", self._request_id)
        self._maybe_linger_for_unread()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(int(size)))
        self.send_header("Cache-Control", cache_ctrl)
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        for k, v in {**BASE_HEADERS, **hdrs}.items():
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        shutil.copyfileobj(stream, self.wfile, 64 * 1024)

    def _json(self, payload, status=200, headers=None):
        body = json.dumps(payload, default=str).encode("utf-8")
        hdrs = dict(headers or {})
        request_path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if request_path == "/api/settings":
            hdrs.setdefault("Cache-Control", "private, no-store")
        else:
            hdrs.setdefault("Cache-Control", "private, no-cache")
        identity = str(getattr(self, "_etag_identity", "") or "")
        use_etag = (
            bool(getattr(self, "_etag_response", False))
            and bool(identity)
            and status == 200
            and getattr(self, "command", "") in ("GET", "HEAD")
        )
        if use_etag:
            digest = hashlib.sha256(identity.encode("utf-8") + b"\0" + body).hexdigest()[:24]
            etag = f'W/"{digest}"'
            hdrs.setdefault("ETag", etag)
            if self._etag_matches(etag):
                self._send(
                    b"",
                    "application/json; charset=utf-8",
                    status=304,
                    headers=hdrs,
                    compress=False,
                )
                return
        skip_compress = isinstance(payload, dict) and "csrf" in payload
        self._send(
            body,
            "application/json; charset=utf-8",
            status=status,
            headers=hdrs,
            compress=not skip_compress,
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
            headers={"Content-Security-Policy": _csp_from_bytes(html)},
        )

    # ---- request cookies / auth ----------------------------------------

    def _client_ip(self):
        ip = self.client_address[0]
        if not _is_trusted_proxy(ip):
            return ip
        hops = [h.strip() for h in self.headers.get("X-Forwarded-For", "").split(",")]
        for raw_hop in reversed([h for h in hops if h]):
            try:
                addr = ipaddress.ip_address(raw_hop)
            except ValueError:
                # Ignore spoofed/non-IP tokens so they cannot bypass login
                # rate limiting by inventing a fresh client key.
                continue
            hop = str(addr)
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

    def _reissue_session(self, uid: str) -> tuple[dict[str, str], str]:
        user = auth.get_user(uid) or {}
        token = auth.create_session(
            uid,
            str(user.get("role") or "user"),
            ip=self._client_ip(),
            user_agent=self.headers.get("User-Agent", ""),
        )
        sess = auth.verify_session(token) or {}
        csrf = str(sess.get("csrf") or "")
        headers = {
            "Set-Cookie": self._cookie_header(token, int(config.COOKIE_TTL_SECONDS))
        }
        return headers, csrf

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

    def log_request(self, code="-", size="-"):
        requestline = str(getattr(self, "requestline", "") or "")
        if "?" in requestline:
            requestline = requestline.split("?", 1)[0] + "?<redacted>"
        try:
            client = self._client_ip()
        except Exception:
            client = self.client_address[0]
        try:
            status = int(code)
        except (TypeError, ValueError):
            status = 0
        duration_ms = observability.slow_request_ms(
            getattr(self, "_request_started", None)
        )
        level = "warning" if duration_ms >= observability.SLOW_REQUEST_SECONDS * 1000.0 else "info"
        observability.log_event(
            "http_request",
            level=level,
            request_id=getattr(self, "_request_id", ""),
            client=client,
            method=str(self.command or ""),
            path=requestline,
            status=status,
            size=str(size),
            duration_ms=duration_ms,
        )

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
        self._etag_response = path in ETAG_PATHS

        if path.startswith("/fonts/"):
            self._file(path.lstrip("/"), cache=True)
            return
        if path in ("/favicon.ico", "/favicon.svg", "/apple-touch-icon.png") or path.startswith(
            "/favicon-"
        ):
            self._file(path.lstrip("/"), cache=True)
            return
        if path in ("/manifest.webmanifest", "/sw.js"):
            self._file(path.lstrip("/"), cache=False)
            return
        if path == "/login":
            self._serve_login_page()
            return
        if path == "/api/me":
            self._handle_me()
            return
        if path == "/healthz":
            self._json({"ok": True})
            return
        if path == "/readyz":
            result = observability.readiness()
            public = {
                "ok": bool(result.get("ok")),
                "checked_at": result.get("checked_at", ""),
                "checks": {
                    str(name): bool(check.get("ok"))
                    for name, check in (result.get("checks") or {}).items()
                },
            }
            self._json(public, 200 if public["ok"] else 503)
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
            if not session:
                self._json(
                    {"ok": False, "error": "Authentication required.", "reason": "unauthenticated"},
                    401,
                )
                return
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
        self._etag_identity = hashlib.sha256(str(uid).encode("utf-8")).hexdigest()[:16]
        if path == "/edition.json" or path == "/api/edition":
            self._json(_edition_view(uid))
            return
        if path == "/api/tasks":
            view_mode = (qs.get("view", [""])[0] or "").strip().lower()
            compact = view_mode in ("summary", "compact") or (
                qs.get("compact", [""])[0] or ""
            ).strip().lower() in ("1", "true", "yes")
            self._json(_tasks_payload(session, compact=compact))
            return
        if path.startswith("/api/article/"):
            self._serve_sidecar(uid, "article", path[len("/api/article/") :])
            return
        if path.startswith("/api/podcast/") and path.endswith("/audio"):
            self._handle_podcast_audio(uid, path[len("/api/podcast/") : -len("/audio")])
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
        if path == "/api/account/sessions":
            self._json({
                "ok": True,
                "sessions": auth.list_sessions(uid, str(session.get("sid") or "")),
            })
            return
        if path == "/api/notes":
            raw_url = (qs.get("url", [""])[0] or "").strip()
            if raw_url:
                canonical = storage.validate_read_url(raw_url)
                if not canonical:
                    self._json({"ok": False, "error": "Invalid or unsupported URL."}, 400)
                    return
                sid = storage.article_sidecar_id(canonical)
                self._json({
                    "ok": True,
                    "url": canonical,
                    "sidecar_id": sid,
                    "item": reader_notes.get_note(uid, sid),
                })
                return
            try:
                limit = int(qs.get("limit", ["100"])[0] or 100)
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "limit must be an integer."}, 400)
                return
            if limit < 1 or limit > 500:
                self._json({"ok": False, "error": "limit must be 1-500."}, 400)
                return
            self._json({"ok": True, "items": reader_notes.list_notes(uid, limit=limit)})
            return
        if path == "/api/saved/export":
            fmt = (qs.get("format", ["markdown"])[0] or "markdown").strip().lower()
            try:
                exported = reader_notes.export_saved(uid, fmt)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            self._send(
                exported["content"],
                exported["content_type"],
                headers={"Content-Disposition": f'attachment; filename="{exported["filename"]}"'},
            )
            return
        if path == "/api/saved":
            q = (qs.get("q", [""])[0] or "").strip()
            tag = (qs.get("tag", [""])[0] or "").strip()
            sort = (qs.get("sort", ["recent"])[0] or "recent").strip().lower()
            try:
                raw_limit = qs.get("limit", ["50"])[0]
                limit = int(raw_limit) if raw_limit not in ("", None) else 50
                offset = int(qs.get("offset", ["0"])[0] or 0)
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "limit and offset must be integers."}, 400)
                return
            if limit < 1 or limit > 200 or offset < 0:
                self._json({"ok": False, "error": "limit must be 1-200 and offset must be non-negative."}, 400)
                return
            if sort not in ("recent", "oldest", "title"):
                self._json({"ok": False, "error": "sort must be recent, oldest or title."}, 400)
                return
            if len(tag) > 32:
                self._json({"ok": False, "error": "tag must be 32 characters or fewer."}, 400)
                return
            items, total = _library_page(
                storage.load_user_saved(uid),
                q=q, tag=tag, sort=sort, limit=limit, offset=offset, time_key="saved_at",
                sort_fields=("saved_at", "title"),
            )
            self._json({
                "ok": True,
                "items": items,
                "total": total,
                "all_total": _safe_library_count(storage.load_user_saved, uid),
                "limit": limit,
                "offset": offset,
                "sort": sort,
                "tag": tag.lower(),
                "has_more": offset + len(items) < total,
            })
            return
        if path == "/api/archive":
            q = (qs.get("q", [""])[0] or "").strip()
            tag = (qs.get("tag", [""])[0] or "").strip()
            sort = (qs.get("sort", ["recent"])[0] or "recent").strip().lower()
            try:
                limit = int(qs.get("limit", ["50"])[0] or 50)
                offset = int(qs.get("offset", ["0"])[0] or 0)
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "limit and offset must be integers."}, 400)
                return
            if limit < 1 or limit > 200 or offset < 0:
                self._json({"ok": False, "error": "limit must be 1-200 and offset must be non-negative."}, 400)
                return
            if sort not in ("recent", "oldest", "title"):
                self._json({"ok": False, "error": "sort must be recent, oldest or title."}, 400)
                return
            if len(tag) > 32:
                self._json({"ok": False, "error": "tag must be 32 characters or fewer."}, 400)
                return
            items, total = _library_page(
                storage.load_user_archive(uid),
                q=q, tag=tag, sort=sort, limit=limit, offset=offset, time_key="archived_at",
                sort_fields=("archived_at", "published_at", "title"),
            )
            self._json({
                "ok": True,
                "items": items,
                "total": total,
                "all_total": _safe_library_count(storage.load_user_archive, uid),
                "limit": limit,
                "offset": offset,
                "sort": sort,
                "tag": tag.lower(),
                "has_more": offset + len(items) < total,
            })
            return
        if path == "/api/search":
            q = (qs.get("q", [""])[0] or "").strip()
            if len(q) > 200:
                self._json({"ok": False, "error": "Search query is too long."}, 400)
                return
            scope = (qs.get("scope", ["all"])[0] or "all").strip().lower()
            if scope not in ("all", "archive", "saved", "edition"):
                self._json({"ok": False, "error": "scope must be all, archive, saved, or edition."}, 400)
                return
            try:
                limit = int(qs.get("limit", ["30"])[0] or 30)
                offset = int(qs.get("offset", ["0"])[0] or 0)
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "limit and offset must be integers."}, 400)
                return
            if limit < 1 or limit > 100 or offset < 0:
                self._json({"ok": False, "error": "limit must be 1-100 and offset must be non-negative."}, 400)
                return
            if not q:
                self._json({"ok": True, "query": "", "scope": scope, "items": [], "total": 0,
                            "limit": limit, "offset": offset})
                return
            edition_items, podcast_items, archive, saved = _search_sources(uid)
            result = search_index.search_articles(
                uid, q, scope=scope, limit=limit, offset=offset,
                edition_items=edition_items, archive=archive, saved=saved,
                podcasts=podcast_items,
            )
            self._json({"ok": True, "query": q, **result})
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
        if path == "/api/admin/ai":
            if not self._require_admin(session):
                return
            self._json(_ai_effective_view())
            return
        if path == "/api/admin/ai/models":
            if not self._require_admin(session):
                return
            if qs.get("asr_api_key") or qs.get("llm_api_key"):
                self._json(
                    {
                        "ok": False,
                        "error": "API keys are not accepted in query parameters; use POST /api/admin/ai/discover.",
                    },
                    400,
                )
                return
            draft = {}
            for key in ("asr_base_url", "llm_base_url"):
                if qs.get(key):
                    draft[key] = qs[key][-1]
            self._json(_discover_ai_models(draft))
            return
        if path == "/api/admin/backup":
            if not self._require_admin(session):
                return
            self._handle_backup_download(session)
            return
        if path == "/api/admin/login-attempts":
            if not self._require_admin(session):
                return
            self._json({"ok": True, "attempts": login_throttle.list_entries()})
            return
        if path == "/api/admin/audit":
            if not self._require_admin(session):
                return
            try:
                limit = int(qs.get("limit", ["100"])[0] or 100)
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "limit must be an integer."}, 400)
                return
            if limit < 1 or limit > 500:
                self._json({"ok": False, "error": "limit must be 1-500."}, 400)
                return
            self._json({"ok": True, "items": observability.read_audit(limit=limit)})
            return
        if path == "/api/diagnostics":
            if not self._require_admin(session):
                return
            self._json(self._diagnostics_payload(session))
            return
        if path == "/api/asr/test":
            if not self._require_admin(session):
                return
            self._json(asr_client.probe_asr())
            return
        if path == "/api/llm/test":
            if not self._require_admin(session):
                return
            self._json(asr_client.probe_llm())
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
            auth.revoke_session(uid, str(session.get("sid") or ""))
            observability.audit("logout", actor=uid, ip=self._client_ip())
            self._json(
                {"ok": True},
                headers={"Set-Cookie": self._cookie_header("", 0)},
            )
            return
        if path == "/api/account/sessions/revoke":
            sid = str(payload.get("session_id") or payload.get("id") or "").strip()
            if not sid:
                self._json({"ok": False, "error": "session_id is required."}, 400)
                return
            current = bool(sid == session.get("sid"))
            revoked = auth.revoke_session(uid, sid)
            if not revoked:
                self._json({"ok": False, "error": "Session not found."}, 404)
                return
            observability.audit(
                "session_revoked",
                actor=uid,
                ip=self._client_ip(),
                details={"current": current},
            )
            headers = {"Set-Cookie": self._cookie_header("", 0)} if current else None
            self._json({"ok": True, "revoked": sid, "current": current}, headers=headers)
            return
        if path == "/api/account/sessions/revoke-all":
            result = auth.revoke_all_sessions(uid)
            if not result.get("ok"):
                self._json({"ok": False, "error": "Account not found."}, 404)
                return
            observability.audit(
                "sessions_revoked_all",
                actor=uid,
                ip=self._client_ip(),
                details={"revoked": int(result.get("revoked") or 0)},
            )
            self._json(
                {"ok": True, "revoked": int(result.get("revoked") or 0)},
                headers={"Set-Cookie": self._cookie_header("", 0)},
            )
            return
        if path in ("/api/refresh", "/refresh"):
            force = bool(payload.get("force"))
            started, retry_in = _start_refresh(uid, force=force)
            payload_out: dict = {
                "ok": True,
                "started": started,
                "running": bool(_refresh_snapshot(uid).get("running")),
            }
            if retry_in:
                payload_out["cooldown"] = True
                payload_out["retry_in"] = retry_in
            self._json(payload_out)
            return
        if path == "/api/state/read":
            self._handle_state_read(session, payload)
            return
        if path == "/api/state/saved":
            self._handle_state_saved(session, payload)
            return
        if path == "/api/state/note":
            raw_url = str(payload.get("url") or "").strip()
            canonical = storage.validate_read_url(raw_url) if raw_url else ""
            if not canonical:
                self._json({"ok": False, "error": "Invalid or unsupported URL."}, 400)
                return
            sid = storage.article_sidecar_id(canonical)
            raw_sid = str(payload.get("sidecar_id") or "").strip().lower()
            if raw_sid and raw_sid != sid:
                self._json({"ok": False, "error": "sidecar_id does not match url."}, 400)
                return
            if "note" not in payload and "bookmark" not in payload:
                self._json({"ok": False, "error": "Provide note or bookmark."}, 400)
                return
            existing = reader_notes.get_note(uid, sid) or {}
            if "note" in payload:
                try:
                    note_value = reader_notes.normalize_note(payload.get("note"))
                except ValueError as exc:
                    self._json({"ok": False, "error": str(exc)}, 400)
                    return
            else:
                note_value = str(existing.get("note") or "")
            if "bookmark" in payload:
                bookmark_value = payload.get("bookmark")
                if not isinstance(bookmark_value, bool):
                    self._json({"ok": False, "error": "bookmark must be true or false."}, 400)
                    return
            else:
                bookmark_value = bool(existing.get("bookmark"))
            entry = reader_notes.set_note(uid, sid, canonical, note_value, bookmark_value)
            self._json({"ok": True, "url": canonical, "sidecar_id": sid, "item": entry})
            return
        if path == "/api/state/tags":
            raw_sid = str(payload.get("sidecar_id") or "").strip().lower()
            if not _HEX_ID_RE.fullmatch(raw_sid):
                self._json({"ok": False, "error": "A valid sidecar_id is required."}, 400)
                return
            library = str(payload.get("library") or "saved").strip().lower()
            if library not in ("saved", "archive"):
                self._json({"ok": False, "error": "library must be saved or archive."}, 400)
                return
            raw_tags = payload.get("tags")
            if not isinstance(raw_tags, list) or len(raw_tags) > 10:
                self._json({"ok": False, "error": "tags must be a list of up to 10 entries."}, 400)
                return
            tags = []
            seen_tags = set()
            for raw in raw_tags:
                if not isinstance(raw, str):
                    self._json({"ok": False, "error": "Each tag must be a string."}, 400)
                    return
                tag = " ".join(raw.strip().lower().split())
                if not tag:
                    continue
                if len(tag) > 32 or not re.fullmatch(r"[a-z0-9][a-z0-9 _-]{0,31}", tag):
                    self._json({
                        "ok": False,
                        "error": "Tags must be 1-32 lowercase letters, numbers, spaces, _ or -.",
                    }, 400)
                    return
                if tag not in seen_tags:
                    seen_tags.add(tag)
                    tags.append(tag)
            try:
                entry = storage.set_library_tags(uid, library, raw_sid, tags)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            if entry is None:
                self._json({"ok": False, "error": "Saved or archived story not found."}, 404)
                return
            observability.audit(
                "article_tags_updated",
                actor=uid,
                ip=self._client_ip(),
                details={"library": library, "sidecar_id": raw_sid, "count": len(tags)},
            )
            self._json({
                "ok": True,
                "library": library,
                "tags": tags,
                "item": _library_article_view(
                    entry, raw_sid,
                    time_key="saved_at" if library == "saved" else "archived_at",
                ),
            })
            return
        if path == "/api/archive/clear":
            removed = storage.clear_user_archive(uid)
            observability.audit(
                "archive_cleared",
                actor=uid,
                ip=self._client_ip(),
                details={"removed": removed},
            )
            self._json({"ok": True, "removed": removed})
            return
        if path.startswith("/api/podcast/") and path.endswith("/resummarize"):
            raw_sid = path[len("/api/podcast/") : -len("/resummarize")]
            self._handle_podcast_resummarize(session, raw_sid)
            return
        if path == "/api/feeds/discover":
            if not _discover_limiter().allow(uid):
                self._json({
                    "ok": False,
                    "error": "Too many feed discovery requests. Wait a moment and try again.",
                }, 429)
                return
            raw_url = str(payload.get("url") or payload.get("site_url") or "").strip()
            if not raw_url:
                self._json({"ok": False, "error": "A page URL is required."}, 400)
                return
            try:
                found = feed_discover.discover_feeds(raw_url)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            except security.UnsafeURLError:
                self._json({"ok": False, "error": "That URL cannot be fetched."}, 400)
                return
            except security.ContentTooLarge:
                self._json({"ok": False, "error": "That page is too large to scan for feeds."}, 400)
                return
            except security.FetchError:
                self._json({"ok": False, "error": "Could not reach that site to look for feeds."}, 502)
                return
            self._json({"ok": True, **found})
            return
        if path == "/api/tasks/bulk":
            if not self._require_admin(session):
                return
            action = str(payload.get("action") or "").strip().lower()
            if action not in ("retry", "dismiss"):
                self._json({"ok": False, "error": "action must be retry or dismiss."}, 400)
                return
            raw_ids = payload.get("task_ids")
            if not isinstance(raw_ids, list) or not raw_ids:
                self._json({"ok": False, "error": "task_ids must be a non-empty list."}, 400)
                return
            ids = []
            seen = set()
            for raw in raw_ids:
                sid = str(raw or "").strip()
                if sid and sid not in seen:
                    seen.add(sid)
                    ids.append(sid)
            if not ids or len(ids) > 200:
                self._json({"ok": False, "error": "Select between 1 and 200 tasks."}, 400)
                return
            results = []
            changed = 0
            for task_id in ids:
                existing = storage.get_task(task_id)
                if not existing:
                    results.append({"task_id": task_id, "ok": False, "error": "Task not found."})
                    continue
                if existing.get("status") not in ("failed", "pending"):
                    results.append({
                        "task_id": task_id,
                        "ok": False,
                        "error": "Only failed or retrying tasks can be changed.",
                    })
                    continue
                if action == "retry":
                    updated = storage.retry_task(task_id)
                    ok = bool(updated)
                else:
                    ok = bool(storage.dismiss_task(task_id))
                if ok:
                    changed += 1
                results.append({
                    "task_id": task_id,
                    "ok": ok,
                    "error": None if ok else f"Task could not be {action}ed.",
                })
            observability.audit(
                "tasks_bulk_action",
                actor=uid,
                ip=self._client_ip(),
                details={"action": action, "requested": len(ids), "changed": changed},
            )
            self._json({
                "ok": True,
                "action": action,
                "changed": changed,
                "results": results,
            })
            return
        if path == "/api/tasks/retry":
            if not self._require_admin(session):
                return
            task_id = str(payload.get("task_id") or payload.get("id") or "").strip()
            if not task_id:
                self._json({"ok": False, "error": "task_id is required."}, 400)
                return
            existing = storage.get_task(task_id)
            if not existing:
                self._json({"ok": False, "error": "Task not found."}, 404)
                return
            if existing.get("status") not in ("failed", "pending"):
                self._json(
                    {"ok": False, "error": "Only failed or retrying tasks can be retried."},
                    409,
                )
                return
            updated = storage.retry_task(task_id)
            if not updated:
                self._json({"ok": False, "error": "Task could not be retried."}, 409)
                return
            self._json({
                "ok": True,
                "task": _public_task_view(
                    updated,
                    uid=uid,
                    is_admin=True,
                    now_ts=time.time(),
                    live_stage=None,
                ),
            })
            return
        if path == "/api/tasks/dismiss":
            if not self._require_admin(session):
                return
            task_id = str(payload.get("task_id") or payload.get("id") or "").strip()
            if not task_id:
                self._json({"ok": False, "error": "task_id is required."}, 400)
                return
            existing = storage.get_task(task_id)
            if not existing:
                self._json({"ok": False, "error": "Task not found."}, 404)
                return
            if existing.get("status") not in ("failed", "pending"):
                self._json(
                    {"ok": False, "error": "Only failed or retrying tasks can be dismissed."},
                    409,
                )
                return
            removed = storage.dismiss_task(task_id)
            if not removed:
                self._json({"ok": False, "error": "Task could not be dismissed."}, 409)
                return
            self._json({"ok": True, "dismissed": task_id, "task_id": task_id})
            return
        if path == "/api/settings":
            self._handle_update_settings(session, payload)
            return
        if path == "/api/settings/password":
            self._handle_change_password(session, payload)
            return
        if path == "/api/abs/test":
            self._handle_abs_test(session, payload)
            return
        if path == "/api/asr/test":
            if not self._require_admin(session):
                return
            self._json(_probe_with_draft("asr", payload))
            return
        if path == "/api/llm/test":
            if not self._require_admin(session):
                return
            self._json(_probe_with_draft("llm", payload))
            return
        if path == "/api/admin/ai":
            if not self._require_admin(session):
                return
            view, errors = _save_ai_runtime_config(payload)
            if errors:
                self._json({"ok": False, "errors": errors, "error": errors[0]}, 400)
                return
            observability.audit(
                "ai_config_updated", actor=uid, ip=self._client_ip()
            )
            self._json(view)
            return
        if path == "/api/admin/ai/discover":
            if not self._require_admin(session):
                return
            draft = {
                key: payload.get(key)
                for key in ("asr_base_url", "asr_api_key", "llm_base_url", "llm_api_key")
                if key in payload
            }
            self._json(_discover_ai_models(draft))
            return
        if path == "/api/admin/login-attempts/reset":
            if not self._require_admin(session):
                return
            if payload.get("all") is True:
                cleared = login_throttle.clear_all()
                target_label = "all"
            else:
                target = str(
                    payload.get("username")
                    or payload.get("user_id")
                    or payload.get("id")
                    or ""
                ).strip()
                if not target:
                    self._json({"ok": False, "error": "A username is required."}, 400)
                    return
                cleared = 1 if login_throttle.clear(target) else 0
                target_label = target
            observability.audit(
                "login_throttle_cleared",
                actor=uid,
                ip=self._client_ip(),
                details={"target": target_label, "cleared": cleared},
            )
            self._json({"ok": True, "cleared": cleared})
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
                self._handle_admin_password(session, target, payload)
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
                self._handle_admin_password(session, uid_target, payload)
                return
            if len(parts) == 2 and parts[1] == "role":
                self._handle_admin_role(session, uid_target, payload)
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
            observability.audit(
                "user_deleted",
                actor=session["uid"],
                ip=self._client_ip(),
                details={"target": uid_target},
            )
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
        username = str(payload.get("username") or payload.get("user") or "").strip()[:128]
        if not _login_slots.acquire(blocking=False):
            observability.audit("login_rate_limited", actor=username, ip=client_ip)
            if form_mode:
                self._redirect("/login?error=rate-limited", 303)
            else:
                self._json({"ok": False, "error": "Too many sign-in attempts."}, 429)
            return
        try:
            with _login_gate:
                self._handle_login_locked(payload, client_ip, username, form_mode)
        finally:
            _login_slots.release()

    def _handle_login_locked(self, payload: dict, client_ip: str, username: str, form_mode: bool):
        if _login_rate_exceeded(client_ip):
            observability.audit(
                "login_rate_limited",
                actor=username,
                ip=client_ip,
            )
            if form_mode:
                self._redirect("/login?error=rate-limited", 303)
            else:
                self._json({"ok": False, "error": "Too many sign-in attempts."}, 429)
            return
        password = str(payload.get("password") or "")
        account_key = username.strip().lower()
        retry_in = login_throttle.remaining_seconds(account_key) if account_key else 0
        if retry_in > 0:
            observability.audit(
                "login_account_locked",
                actor=username,
                ip=client_ip,
                details={"retry_in": retry_in},
            )
            if form_mode:
                self._redirect("/login?error=rate-limited", 303)
            else:
                self._json(
                    {
                        "ok": False,
                        "error": "Too many sign-in attempts. Try again shortly.",
                        "retry_in": retry_in,
                    },
                    429,
                    headers={"Retry-After": str(retry_in)},
                )
            return
        rec = auth.verify_user(username, password) if username else None
        if not rec:
            _record_login_failure(client_ip)
            if account_key:
                lock = login_throttle.record_failure(account_key, ip=client_ip)
                if lock.get("locked_seconds"):
                    observability.audit(
                        "login_account_locked",
                        actor=username,
                        ip=client_ip,
                        details={"retry_in": int(lock.get("locked_seconds") or 0)},
                    )
            observability.audit("login_failed", actor=username, ip=client_ip)
            if form_mode:
                self._redirect("/login?error=invalid", 303)
            else:
                self._json({"ok": False, "error": "Invalid username or password."}, 401)
            return
        _clear_login_failures(client_ip)
        if account_key:
            login_throttle.clear(account_key)
        observability.audit("login", actor=rec["user_id"], ip=client_ip)
        token = auth.create_session(
            rec["user_id"],
            rec["role"],
            ip=client_ip,
            user_agent=self.headers.get("User-Agent", ""),
        )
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
        allowed = _edition_sidecar_ids(edition, kind)
        if kind == "article":
            try:
                allowed |= storage.archive_sidecar_ids(uid)
                allowed |= storage.saved_sidecar_ids(uid)
            except Exception:
                pass
        if sid not in allowed:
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
        if kind == "podcast" and _resolve_podcast_audio_path(sidecar) is not None:
            sidecar = dict(sidecar)
            sidecar["audio_streamable"] = True
            sidecar["audio_stream_url"] = f"/api/podcast/{sid}/audio"
        self._json(sidecar)

    def _send_audio_range(self, path: Path, start: int, length: int, ctype: str,
                          status: int, headers: dict | None = None):
        hdrs = dict(headers or {})
        cache_ctrl = hdrs.pop("Cache-Control", "private, no-store")
        try:
            secure_request = bool(config.COOKIE_SECURE) or bool(self._via_https())
        except Exception:
            secure_request = bool(config.COOKIE_SECURE)
        if secure_request and "Strict-Transport-Security" not in hdrs:
            hdrs["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if getattr(self, "_request_id", ""):
            hdrs.setdefault("X-Request-ID", self._request_id)
        hdrs.setdefault("Accept-Ranges", "bytes")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache_ctrl)
        for k, v in {**BASE_HEADERS, **hdrs}.items():
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if length <= 0:
            return
        with contextlib.suppress(OSError):
            with open(path, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

    def _handle_podcast_audio(self, uid: str, raw_sid: str):
        sid = urllib.parse.unquote(raw_sid).lower()
        if not _HEX_ID_RE.fullmatch(sid):
            self._json({"ok": False, "error": "Not found."}, 404)
            return
        edition = storage.load_user_edition(uid)
        if not isinstance(edition, dict):
            edition = _empty_edition(uid)
        allowed = _edition_sidecar_ids(edition, "podcast")
        try:
            allowed |= storage.archive_sidecar_ids(uid)
            allowed |= storage.saved_sidecar_ids(uid)
        except Exception:
            pass
        if sid not in allowed:
            self._json({"ok": False, "error": "Forbidden."}, 403)
            return
        try:
            sidecar = storage.read_podcast_sidecar(sid)
        except ValueError:
            sidecar = None
        if not isinstance(sidecar, dict):
            self._json({"ok": False, "error": "Not found."}, 404)
            return
        path = _resolve_podcast_audio_path(sidecar)
        if path is None:
            self._json({"ok": False, "error": "Audio file is not available."}, 404)
            return
        try:
            size = int(path.stat().st_size)
        except OSError:
            self._json({"ok": False, "error": "Audio file is not available."}, 404)
            return
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        range_header = self.headers.get("Range", "") if self.headers else ""
        if range_header:
            parsed = _parse_byte_range(range_header, size)
            if parsed is None:
                self._send(
                    b"",
                    "application/json; charset=utf-8",
                    416,
                    headers={
                        "Content-Range": f"bytes */{size}",
                        "Accept-Ranges": "bytes",
                    },
                )
                return
            start, end = parsed
            self._send_audio_range(
                path,
                start,
                end - start + 1,
                ctype,
                206,
                {"Content-Range": f"bytes {start}-{end}/{size}"},
            )
            return
        self._send_audio_range(path, 0, size, ctype, 200)

    def _handle_podcast_resummarize(self, session: dict, raw_sid: str):
        uid = session["uid"]
        is_admin = session.get("role") == "admin"
        sid = urllib.parse.unquote(raw_sid).lower()
        if not _HEX_ID_RE.fullmatch(sid):
            self._json({"ok": False, "error": "Not found."}, 404)
            return
        edition = storage.load_user_edition(uid)
        if not isinstance(edition, dict):
            edition = _empty_edition(uid)
        if sid not in _edition_sidecar_ids(edition, "podcast"):
            self._json({"ok": False, "error": "Forbidden."}, 403)
            return
        limiter = _resummarize_limiter()
        if limiter.exceeded(uid):
            self._json(
                {"ok": False, "error": "Too many summary requests. Wait a moment and try again."},
                429,
            )
            return
        config.sync_ai_runtime()
        if not str(config.LLM_BASE_URL or "").strip():
            msg = (
                "LLM_BASE_URL is not configured. Set an LLM endpoint in Settings -> AI & System."
                if is_admin
                else "AI summarization is not configured yet. Ask an administrator to set it up."
            )
            self._json({"ok": False, "error": msg, "reason": "llm_unconfigured"}, 400)
            return
        if not _resummarize_semaphore.acquire(blocking=False):
            self._json(
                {"ok": False, "error": "Another summary regeneration is already running. Try again shortly."},
                429,
            )
            return
        limiter.record(uid)
        scope_uid = None if config.SHARED_TRANSCRIPT_CACHE else uid
        try:
            updated = podcast_ingest.resummarize_sidecar(sid, user_id=scope_uid)
        except FileNotFoundError:
            self._json({"ok": False, "error": "Transcript sidecar not found."}, 404)
            return
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc)}, 409)
            return
        except Exception as exc:  # noqa: BLE001
            raw_msg = " ".join(str(exc).split())
            if len(raw_msg) > 220:
                raw_msg = raw_msg[:217] + "..."
            err = (
                raw_msg or "AI summarization failed."
                if is_admin
                else "Could not regenerate summary right now — ask an admin to check the AI server connection."
            )
            self._json({"ok": False, "error": err, "reason": "llm_failed"}, 502)
            return
        finally:
            _resummarize_semaphore.release()
        try:
            backlog_worker._patch_podcast_edition(
                sid,
                {"canonical_url": updated.get("canonical_url")},
                sidecar=updated,
                candidate_users=None if config.SHARED_TRANSCRIPT_CACHE else [uid],
            )
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"post-resummarize edition patch failed: {exc}\n")
        self._json({"ok": True, "sidecar": updated})

    # ---- /read ---------------------------------------------------------

    def _handle_state_read(self, session: dict, payload: dict):
        uid = session["uid"]
        if not isinstance(payload, dict):
            self._json({"ok": False, "error": "Bad request."}, 400)
            return
        read = _strict_bool(payload.get("read"))
        if read is None:
            self._json({"ok": False, "error": "The read flag must be a boolean."}, 400)
            return
        if "urls" in payload:
            raw_urls = payload.get("urls")
            if not isinstance(raw_urls, list):
                self._json({"ok": False, "error": "urls must be a list."}, 400)
                return
            if len(raw_urls) > 200:
                self._json(
                    {"ok": False, "error": "At most 200 URLs may be updated at once."},
                    400,
                )
                return
            targets = raw_urls
        elif "url" in payload:
            raw_url = payload.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                self._json({"ok": False, "error": "A URL is required."}, 400)
                return
            targets = [raw_url]
        else:
            self._json({"ok": False, "error": "A url or urls field is required."}, 400)
            return
        for target in targets:
            if not storage.validate_read_url(target):
                self._json({"ok": False, "error": "Invalid or unsupported URL."}, 400)
                return
        try:
            updated = storage.update_user_read_urls(uid, targets, read)
        except ValueError:
            self._json({"ok": False, "error": "Invalid or unsupported URL."}, 400)
            return
        self._json({
            "ok": True,
            "read": read,
            "read_urls": updated,
            "count": len(updated),
        })

    def _handle_state_saved(self, session: dict, payload: dict):
        uid = session["uid"]
        if not isinstance(payload, dict):
            self._json({"ok": False, "error": "Bad request."}, 400)
            return
        saved = payload.get("saved")
        if not isinstance(saved, bool):
            self._json({"ok": False, "error": "The saved flag must be a boolean."}, 400)
            return
        raw_sid = payload.get("sidecar_id")
        raw_url = payload.get("url")
        sid = ""
        canonical = ""
        if isinstance(raw_sid, str) and raw_sid.strip():
            sid = raw_sid.strip().lower()
            if not _HEX_ID_RE.fullmatch(sid):
                self._json({"ok": False, "error": "Invalid sidecar id."}, 400)
                return
        if raw_url is not None and raw_url != "":
            if not isinstance(raw_url, str):
                self._json({"ok": False, "error": "Invalid or unsupported URL."}, 400)
                return
            canonical = storage.validate_read_url(raw_url)
            if not canonical:
                self._json({"ok": False, "error": "Invalid or unsupported URL."}, 400)
                return
            derived = storage.article_sidecar_id(canonical)
            if sid and sid != derived:
                self._json({"ok": False, "error": "sidecar_id does not match url."}, 400)
                return
            sid = derived
        elif not sid:
            self._json({"ok": False, "error": "A url or sidecar_id is required."}, 400)
            return
        if saved:
            meta = _find_user_article_metadata(uid, sid, canonical)
            if not meta:
                self._json({"ok": False, "error": "Article not found in this account's edition or archive."}, 404)
                return
            if not storage.article_sidecar_path(sid).is_file():
                self._json({"ok": False, "error": "This article is not available to save yet."}, 400)
                return
            try:
                items = storage.set_user_saved(uid, sid, meta, saved=True)
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": f"Could not save article: {exc}"}, 500)
                return
            self._json({
                "ok": True,
                "saved": True,
                "item": _library_article_view(items.get(sid) or {}, sid, time_key="saved_at"),
                "total": len(items),
            })
            return
        try:
            remaining = storage.set_user_saved(uid, sid, saved=False)
        except Exception as exc:  # noqa: BLE001
            self._json({"ok": False, "error": f"Could not update saved list: {exc}"}, 500)
            return
        self._json({
            "ok": True,
            "saved": False,
            "item": None,
            "total": len(remaining) if isinstance(remaining, dict) else 0,
        })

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
        mapping = _user_read_allowlist(uid, edition)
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

        refresh = str(qs.get("refresh", [""])[0] or "").strip().lower() in (
            "1", "true", "yes", "on"
        )
        cached_sidecar = None
        cached_sid = sids[0] if sids else auto_sid
        if not refresh:
            for cand in sids:
                try:
                    found = storage.read_article_sidecar(cand)
                except ValueError:
                    found = None
                if isinstance(found, dict):
                    raw_prov = found.get("provenance")
                    prov = raw_prov if isinstance(raw_prov, dict) else {}
                    status = prov.get("status") or found.get("status")
                    if status in ("ok", "paywalled", "blocked", "degraded"):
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
            fn = getattr(extractor, "extract_article", None)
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
            status = payload.get("provenance", {}).get("status") or "error"
            try:
                _patch_edition_after_read(uid, edition, item, sidecar, write_id, str(status))
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"could not update edition item after read: {exc}\n")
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
                if key == "abs_url" and val and not podcast_ingest.abs_url_allowed_for_user(uid, val):
                    errors.append("Audiobookshelf API URL is not allowed for this account.")
                clean[key] = val
        if "abs_library_ids" in payload:
            val, errs = _normalize_library_ids(payload.get("abs_library_ids"))
            errors += errs
            clean["abs_library_ids"] = val
        if "abs_token_env" in payload:
            val = str(payload.get("abs_token_env") or "").strip()
            if val and not _ABS_ENV_RE.fullmatch(val):
                errors.append("ABS token env name must match ABS_TOKEN_[A-Z0-9_]+.")
            elif val and not auth.abs_token_env_allowed(uid, val):
                errors.append(
                    "ABS token env must be this account's own ABS_TOKEN_<USERNAME> or an admin-selected variable."
                )
            clean["abs_token_env"] = val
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
        if "reading_rules" in payload:
            try:
                clean["reading_rules"] = reading_rules.validate(payload.get("reading_rules"))
            except ValueError as exc:
                errors.append(str(exc))
        if "podcast_filters" in payload:
            pf = payload.get("podcast_filters")
            if pf is not None and not isinstance(pf, dict):
                errors.append("Podcast filters must be an object.")
            else:
                clean["podcast_filters"] = pf if isinstance(pf, dict) else {}
        if "timezone" in payload:
            tz, tz_errors = _validate_timezone(payload.get("timezone"))
            errors += tz_errors
            clean["timezone"] = tz
        for key, label in (
            ("hide_unreadable_articles", "Hide unreadable articles"),
            ("require_full_text", "Require full text"),
            ("block_remote_images", "Block remote article images"),
        ):
            if key in payload:
                value = payload.get(key)
                if not isinstance(value, bool):
                    errors.append(f"{label} must be true or false.")
                else:
                    clean[key] = value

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
            data["updated"] = storage.now_iso()
            save()

        observability.audit(
            "settings_updated",
            actor=uid,
            ip=self._client_ip(),
            details={"keys": sorted(clean.keys())},
        )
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
        observability.audit("password_changed", actor=uid, ip=self._client_ip())
        headers, fresh_csrf = self._reissue_session(uid)
        self._json({"ok": True, "csrf": fresh_csrf}, headers=headers)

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
        if clean and clean.get("abs_token_env") and not auth.abs_token_env_allowed(
            session["uid"], str(clean.get("abs_token_env"))
        ):
            errors.append(
                "ABS token env must be this account's own ABS_TOKEN_<USERNAME> or an admin-selected variable."
            )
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
            observability.audit(
                "settings_imported",
                actor=session["uid"],
                ip=self._client_ip(),
            )
        n_feeds = sum(len(sec.get("feeds") or []) for sec in clean["sections"])
        result = {
            "ok": True,
            "draft": clean,
            "notes": notes,
            "summary": {"categories": len(clean["sections"]), "feeds": n_feeds},
            "saved": bool(apply_changes),
        }
        self._json(result)

    # ---- Integration diagnostics --------------------------------------

    def _handle_backup_download(self, session: dict | None = None):
        try:
            with tempfile.TemporaryFile() as fh:
                backup.write_archive(fh, root=storage.news_dir())
                size = fh.tell()
                fh.seek(0)
                stamp = time.strftime("%Y-%m-%d-%H%M%S")
                observability.audit(
                    "backup_downloaded",
                    actor=str((session or {}).get("uid") or ""),
                    ip=self._client_ip(),
                )
                self._send_stream(
                    fh,
                    "application/gzip",
                    size,
                    filename=f"daily-marrow-backup-{stamp}.tar.gz",
                )
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"backup download failed: {exc}\n")
            self._json({"ok": False, "error": "Could not create backup archive."}, 500)

    def _diagnostics_payload(self, session: dict) -> dict:
        uid = session["uid"]
        settings = storage.load_user_settings(uid)
        if not isinstance(settings, dict):
            settings = {}
        asr = asr_client.probe_asr()
        llm = asr_client.probe_llm()
        media = Path(config.ABS_LOCAL_MEDIA_DIR)
        mount = {
            "path": str(media),
            "exists": False,
            "is_dir": False,
            "readable": False,
            "error": None,
            "remote_prefix": str(config.ABS_REMOTE_MEDIA_PREFIX or ""),
            "entry_count": 0,
            "is_empty": True,
        }
        media_entries: list[Path] = []
        try:
            mount["exists"] = media.exists()
            mount["is_dir"] = media.is_dir()
            if mount["is_dir"]:
                try:
                    media_entries = list(media.iterdir())
                    mount["readable"] = os.access(media, os.R_OK | os.X_OK)
                except OSError as exc:
                    mount["error"] = str(exc)
                    media_entries = []
            elif not mount["exists"]:
                mount["error"] = "Directory does not exist."
            else:
                mount["error"] = "Path is not a directory."
        except OSError as exc:
            mount["error"] = str(exc)
            media_entries = []
        mount["entry_count"] = len(media_entries)
        mount["is_empty"] = len(media_entries) == 0
        if session.get("role") == "admin":
            mount["sample_entries"] = sorted(
                entry.name for entry in media_entries
            )[:8]
            mount["podcast_mapping"] = _podcast_mapping_traces(uid)
        backlog = {
            "path": str(storage.backlog_path()),
            "exists": storage.backlog_path().is_file(),
            "total": 0,
            "pending": 0,
            "running": 0,
            "done": 0,
            "failed": 0,
        }
        try:
            for task in storage.list_tasks():
                backlog["total"] += 1
                st = str(task.get("status") or "")
                if st in backlog:
                    backlog[st] += 1
        except Exception as exc:  # noqa: BLE001
            backlog["error"] = str(exc)
        try:
            trafilatura_ok = importlib.util.find_spec("trafilatura") is not None
        except Exception:
            trafilatura_ok = False
        token_configured = auth.has_abs_token_configured(uid, settings)
        return {
            "ok": True,
            "asr": asr,
            "llm": llm,
            "ffmpeg": bool(shutil.which("ffmpeg")),
            "trafilatura": trafilatura_ok,
            "audio_mount": mount,
            "backlog": backlog,
            "abs": {
                "url": str(settings.get("abs_url") or ""),
                "public_url": str(settings.get("abs_public_url") or ""),
                "token_configured": bool(token_configured),
            },
            "extractor_chain": list(getattr(config, "EXTRACTOR_CHAIN", []) or []),
            "readiness": observability.readiness(),
        }

    # ---- ABS test ------------------------------------------------------

    def _handle_abs_test(self, session: dict, payload: dict | None = None):
        uid = session["uid"]
        if not _abs_test_limiter().allow(uid):
            self._json(
                {"ok": False, "error": "Too many Audiobookshelf connection tests. Wait a moment and try again."},
                429,
            )
            return
        saved = storage.load_user_settings(uid)
        settings = dict(saved) if isinstance(saved, dict) else {}
        override_token = ""
        if isinstance(payload, dict):
            for key in ("abs_url", "abs_public_url", "abs_token_env"):
                if key in payload:
                    settings[key] = str(payload.get(key) or "").strip()
            if "abs_library_ids" in payload:
                settings["abs_library_ids"] = payload.get("abs_library_ids")
            override_token = str(payload.get("abs_token") or "").strip()
            if settings.get("abs_token_env"):
                env_name = str(settings.get("abs_token_env"))
                if not _ABS_ENV_RE.fullmatch(env_name):
                    self._json(
                        {"ok": False, "error": "ABS token env name must match ABS_TOKEN_[A-Z0-9_]+"},
                        400,
                    )
                    return
                if not auth.abs_token_env_allowed(uid, env_name):
                    self._json(
                        {"ok": False, "error": "That ABS token variable is not available to this account."},
                        403,
                    )
                    return
        token = override_token or auth.resolve_user_abs_token(uid, settings)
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
        parts = urllib.parse.urlsplit(base)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            self._json(
                {"ok": False, "error": "Audiobookshelf API URL must start with http:// or https://."},
                400,
            )
            return
        allowed, allow_private = podcast_ingest.abs_url_policy_for_user(uid, base)
        if not allowed:
            self._json(
                {"ok": False, "error": "Audiobookshelf URL is not allowed for this account."},
                403,
            )
            return
        cls = getattr(podcast_ingest, "AudiobookshelfClient", None)
        if cls is None:
            self._json(
                {"ok": False, "error": "podcast_ingest module is unavailable."}, 503
            )
            return
        try:
            client = cls(base, token, timeout=20, allow_private=allow_private)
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
        observability.audit(
            "user_created",
            actor=session["uid"],
            ip=self._client_ip(),
            details={"target": uid, "role": role},
        )
        user = auth.get_user(uid) or {"user_id": uid, "username": username, "role": role}
        self._json({"ok": True, "user": user})

    def _handle_admin_password(self, session: dict, target_uid: str, payload: dict):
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
        observability.audit(
            "user_password_reset",
            actor=session["uid"],
            ip=self._client_ip(),
            details={"target": target["user_id"]},
        )
        if target["user_id"] == session.get("uid"):
            headers, fresh_csrf = self._reissue_session(target["user_id"])
            self._json({"ok": True, "csrf": fresh_csrf}, headers=headers)
            return
        self._json({"ok": True})

    def _handle_admin_role(self, session: dict, target_uid: str, payload: dict):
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
        if ok:
            observability.audit(
                "user_role_changed",
                actor=session["uid"],
                ip=self._client_ip(),
                details={"target": target["user_id"], "role": role},
            )
        user = auth.get_user(target["user_id"])
        if ok and target["user_id"] == session.get("uid"):
            headers, fresh_csrf = self._reissue_session(target["user_id"])
            self._json(
                {"ok": True, "user": user, "csrf": fresh_csrf},
                headers=headers,
            )
            return
        self._json({"ok": bool(ok), "user": user})


# --------------------------------------------------------------------------
# Server / main
# --------------------------------------------------------------------------


class ThreadingServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="DailyMarrow+ server")
    parser.add_argument("--host", default=None, help="bind address")
    parser.add_argument("--port", type=int, default=None, help="bind port")
    args = parser.parse_args(argv)

    Path(config.NEWS_DIR).mkdir(parents=True, exist_ok=True)
    lock = storage.InstanceLock(storage.news_dir() / ".server.lock")
    if not lock.acquire():
        sys.stderr.write(
            f"another DailyMarrow server is already using {storage.news_dir()}\n"
        )
        return 1
    try:
        schema = storage.migrate_storage_schemas()
        if not schema.get("ok"):
            for problem in schema.get("problems") or []:
                sys.stderr.write(
                    f"unsupported storage schema in {problem.get('path')}: "
                    f"found {problem.get('found')!r}, supported {problem.get('supported')!r}"
                    + (f" ({problem.get('error')})" if problem.get("error") else "")
                    + "\n"
                )
            return 1
        if schema.get("migrated"):
            observability.log_event(
                "storage_schema_migrated", documents=int(schema.get("migrated") or 0)
            )
        host = args.host if args.host is not None else str(config.HOST)
        port = int(args.port) if args.port is not None else int(config.PORT)

        auth.warn_insecure_defaults()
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
        threads = _start_background_threads(stop_event)
        print(f"DailyMarrow listening on http://{host}:{port}/", flush=True)
        print(f"Data folder: {storage.news_dir()}", flush=True)
        observability.log_event(
            "server_started", host=host, port=port, data_dir=str(storage.news_dir())
        )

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
            for thread in threads:
                if thread is not None:
                    thread.join(timeout=5.0)
            observability.log_event("server_stopped")
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
