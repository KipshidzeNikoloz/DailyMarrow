"""Per-user keyword include/exclude rules and per-feed mute rules."""

from __future__ import annotations

import urllib.parse

MAX_TERMS = 50
MAX_TERM_LENGTH = 80
MAX_MUTED_FEEDS = 200
MAX_URL_LENGTH = 2048


def _clean_terms(raw, label: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{label} must be a list of keywords.")
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"{label} must contain text keywords.")
        term = " ".join(item.strip().lower().split())
        if not term:
            continue
        if len(term) > MAX_TERM_LENGTH:
            raise ValueError(f"{label} keywords must be {MAX_TERM_LENGTH} characters or fewer.")
        if term not in seen:
            seen.add(term)
            out.append(term)
        if len(out) > MAX_TERMS:
            raise ValueError(f"{label} supports up to {MAX_TERMS} keywords.")
    return out


def _clean_feeds(raw) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("muted_feeds must be a list of feed URLs.")
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("muted_feeds must contain URLs.")
        value = item.strip()
        if not value:
            continue
        if len(value) > MAX_URL_LENGTH:
            raise ValueError("Feed URLs must be 2048 characters or fewer.")
        try:
            parts = urllib.parse.urlsplit(value)
        except ValueError as exc:
            raise ValueError("Muted feeds must be full http:// or https:// URLs.") from exc
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            raise ValueError("Muted feeds must be full http:// or https:// URLs.")
        if parts.username is not None or parts.password is not None:
            raise ValueError("Muted feed URLs cannot contain credentials.")
        if value not in seen:
            seen.add(value)
            out.append(value)
        if len(out) > MAX_MUTED_FEEDS:
            raise ValueError(f"muted_feeds supports up to {MAX_MUTED_FEEDS} URLs.")
    return out


def normalize(raw) -> dict:
    """Return a clean rules dict; tolerate corrupt stored data by returning empties."""
    if not isinstance(raw, dict):
        return {"include": [], "exclude": [], "muted_feeds": []}
    try:
        return {
            "include": _clean_terms(raw.get("include"), "include"),
            "exclude": _clean_terms(raw.get("exclude"), "exclude"),
            "muted_feeds": _clean_feeds(raw.get("muted_feeds")),
        }
    except ValueError:
        return {"include": [], "exclude": [], "muted_feeds": []}


def validate(raw) -> dict:
    if raw is None:
        return {"include": [], "exclude": [], "muted_feeds": []}
    if not isinstance(raw, dict):
        raise ValueError("Reading rules must be an object.")
    return {
        "include": _clean_terms(raw.get("include"), "include"),
        "exclude": _clean_terms(raw.get("exclude"), "exclude"),
        "muted_feeds": _clean_feeds(raw.get("muted_feeds")),
    }


def item_allowed(rules, feed_url: str, title: str, summary: str = "") -> bool:
    if not isinstance(rules, dict):
        return True
    include = rules.get("include") or []
    exclude = rules.get("exclude") or []
    muted = rules.get("muted_feeds") or []
    if feed_url and feed_url in muted:
        return False
    if not include and not exclude:
        return True
    haystack = f"{title or ''} {summary or ''}".lower()
    if any(term and term.lower() in haystack for term in exclude):
        return False
    if include and not any(term and term.lower() in haystack for term in include):
        return False
    return True
