"""Discover RSS/Atom feed URLs from a web page via safe HTTP fetching."""

from __future__ import annotations

import html.parser
import urllib.parse

import config
import security

MAX_DISCOVER_BYTES = 512 * 1024
MAX_DISCOVER_FEEDS = 20
FEED_TYPES = (
    "application/rss+xml",
    "application/atom+xml",
    "application/feed+json",
    "application/rdf+xml",
)
DIRECT_FEED_TYPES = frozenset(FEED_TYPES) | {
    "application/xml",
    "text/xml",
}


class _FeedLinkParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "link":
            return
        data = {str(k or "").lower(): str(v or "") for k, v in attrs}
        rels = data.get("rel", "").lower().split()
        ctype = data.get("type", "").lower().split(";")[0].strip()
        href = data.get("href", "").strip()
        if "alternate" not in rels or not href:
            return
        if ctype not in FEED_TYPES:
            return
        self.links.append({
            "url": href,
            "title": " ".join(data.get("title", "").split())[:120],
            "type": ctype,
        })


def _safe_http_url(value: str) -> str:
    raw = str(value or "").strip()
    if not raw or len(raw) > 2048:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    if parts.username is not None or parts.password is not None:
        return ""
    return urllib.parse.urlunsplit(parts)


def parse_discovery_links(raw_html: str | bytes, base_url: str) -> list[dict]:
    """Return deduplicated alternate RSS/Atom links resolved against *base_url*."""
    if isinstance(raw_html, bytes):
        text = raw_html.decode("utf-8", errors="replace")
    else:
        text = str(raw_html or "")
    parser = _FeedLinkParser()
    try:
        parser.feed(text)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed HTML should not break discovery
        pass
    out = []
    seen = set()
    for item in parser.links:
        resolved = _safe_http_url(urllib.parse.urljoin(base_url, item["url"]))
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)
        out.append({
            "url": resolved,
            "title": item.get("title") or "",
            "type": item.get("type") or "",
        })
        if len(out) >= MAX_DISCOVER_FEEDS:
            break
    return out


def discover_feeds(url: str) -> dict:
    """Fetch a site page safely and return discovered feed links."""
    target = _safe_http_url(url)
    if not target:
        raise ValueError("Enter a full http:// or https:// page address.")
    result = security.safe_fetch_url(
        target,
        timeout=min(float(getattr(config, "EXTRACT_TIMEOUT_SECONDS", 12.0) or 12.0), 20.0),
        max_bytes=MAX_DISCOVER_BYTES,
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    final_url = _safe_http_url(getattr(result, "url", "") or target) or target
    if int(getattr(result, "status", 0) or 0) >= 400:
        raise ValueError(f"Page returned HTTP {result.status}.")
    ctype = str(getattr(result, "content_type", "") or "").lower()
    ctype_base = ctype.split(";", 1)[0].strip()
    body = getattr(result, "body", b"") or b""
    if ctype_base in DIRECT_FEED_TYPES:
        return {
            "url": final_url,
            "feeds": [{
                "url": final_url,
                "title": "",
                "type": ctype_base or "application/xml",
            }],
        }
    feeds = parse_discovery_links(body, final_url)
    if not feeds and body.lstrip()[:1] == b"<":
        lower = body[:1024].lower()
        if b"<rss" in lower or b"<feed" in lower or b"<rdf:rdf" in lower:
            feeds = [{"url": final_url, "title": "", "type": "application/xml"}]
    return {"url": final_url, "feeds": feeds}
