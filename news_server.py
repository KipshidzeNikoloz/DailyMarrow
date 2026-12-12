#!/usr/bin/env python3
"""Daily Marrow -- news site server (port 5551).

Public (no auth): serves the magazine front-end + edition.json. POST /refresh
re-runs the fetcher in the background, throttled to one run per refresh
cooldown (default 900 s) so the site is safe to expose to the web behind
nginx: a stranger cannot hammer the upstream feeds through the refresh button.

Admin (password): /settings edits the feed list and refresh timings. They are
saved to NEWS_DIR/settings.json and take effect without a restart.
"""

import base64
import hashlib
import hmac
import html.parser
import http.client
import importlib.util
import http.server
import io
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
import xml.etree.ElementTree as ET
from pathlib import Path

HOME = Path.home()
APP_DIR = Path(__file__).resolve().parent
# NEWS_DIR holds the generated edition.json (writable, may be a Docker volume).
# Same default as news_fetch.py; it is also put in the environment so the
# fetcher this server starts always writes to the same place.
def default_news_dir(home):
    """~/.daily-marrow, or ~/.hermes/news where an older install keeps its data.

    A folder counts only when it holds settings.json or edition.json, so an
    empty ~/.daily-marrow (made by hand, or by a stray run) does not hide the
    settings and admin password an older install keeps in ~/.hermes/news.
    Keep in step with news_fetch.default_news_dir.
    """
    new, old = home / ".daily-marrow", home / ".hermes" / "news"

    def has_data(d):
        return (d / "settings.json").is_file() or (d / "edition.json").is_file()

    return old if has_data(old) and not has_data(new) else new


NEWS_DIR = Path(os.environ.get("NEWS_DIR") or default_news_dir(HOME)).resolve()
os.environ["NEWS_DIR"] = str(NEWS_DIR)
# STATIC_DIR holds index.html, fonts/ and favicons. Defaults to the folder this
# script lives in when it has index.html (repo checkout / Docker image),
# otherwise falls back to NEWS_DIR (older layout with everything in one dir).
STATIC_DIR = Path(os.environ.get(
    "NEWS_STATIC_DIR",
    APP_DIR if (APP_DIR / "index.html").is_file() else NEWS_DIR)).resolve()
# the fetcher that ships next to this script
FETCHER = Path(os.environ.get("NEWS_FETCHER", APP_DIR / "news_fetch.py")).resolve()
PORT = int(os.environ.get("NEWS_PORT", "5551"))
HOST = os.environ.get("NEWS_HOST", "0.0.0.0")
SETTINGS_PATH = NEWS_DIR / "settings.json"
# Diversions keeps the comic and photo images it shows here
DIVERSIONS_IMG = NEWS_DIR / "diversions" / "img"

# diversions.py ships next to this script
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
import diversions  # noqa: E402


def _parse_proxies(spec):
    nets = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            sys.stderr.write("NEWS_TRUSTED_PROXIES: ignoring %r\n" % part)
    return nets


# Reverse proxies whose X-Forwarded-For is believed (IPs or CIDR ranges).
# Behind nginx on the Docker host, add the bridge range, e.g. 172.16.0.0/12.
TRUSTED_PROXIES = _parse_proxies(os.environ.get("NEWS_TRUSTED_PROXIES", "127.0.0.1,::1"))


def _is_trusted_proxy(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_PROXIES)

_refresh_lock = threading.Lock()
_refresh_state = {"running": False, "last_rc": None, "last_started": 0.0}


# ---------------------------------------------------------------- reader mode
# On-demand article extraction for the in-page modal. SECURITY MODEL (the
# server is public and web-facing): only URLs that are already item links in
# the current edition.json may be fetched (exact match), https only, hosts must
# resolve to global IPs, every redirect hop re-validated, response capped,
# per-IP rate limit, global concurrency cap, parsed-not-passthrough output:
# the reply is rebuilt from scratch (text + img src only) so page scripts and
# paywall chrome cannot reach the client.

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
MAX_BYTES = 2_600_000
READ_TIMEOUT = 12
READ_TTL = 45 * 60
READ_CACHE_MAX = 80
RATE_WINDOW = 60.0
RATE_MAX = 20  # /read requests per minute per IP

DROP_TAGS = {"script", "style", "noscript", "iframe", "svg", "canvas", "form",
             "input", "button", "select", "textarea", "nav", "header",
             "footer", "aside", "video", "audio"}
DROP_CLASS = re.compile(
    r"(paywall|pay-wall|regwall|metering|subscri|newslett|advert|promo|"
    r"related|most-pop|comments|cookie|gdpr|consent|registration|"
    r"unlock|interstitial|overlay|modal|popup|outbrain|taboola)", re.I)
CAND_CLASS = re.compile(
    r"(article-?body|articlebody|article__body|story-?body|story[-_]?text|"
    r"entry-?content|post-?content|article[-_]?content|text__article|"
    r"paragraphs|article-wrapper)", re.I)
VOID_TAGS = {"img", "br", "hr", "source", "track", "area", "base", "col",
             "embed", "param", "wbr"}
JUNK_LINE = re.compile(r"(subscribe|sign (up|in)|log ?in|register|"
                       r"newslett|follow us|share this|read more:|"
                       r"this article (is|has been)|your browser)", re.I)

_edition_guard = threading.Lock()
_edition_state = {"mtime": 0.0, "links": set(), "hosts": set(), "generated": ""}
_read_cache = {}          # url -> (expiry_ts, payload)
_read_lock = threading.Lock()
_read_semaphore = threading.BoundedSemaphore(3)
_bucket_lock = threading.Lock()
_buckets = {}             # ip -> deque-like list of timestamps


def _iter_sections(containers):
    """yield item dicts from loosely-shaped edition structures"""
    for cont in containers:
        if isinstance(cont, dict):
            cont = list(cont.values())
        if not isinstance(cont, list):
            continue
        for sec in cont:
            if isinstance(sec, dict):
                if "items" in sec:
                    for it in sec.get("items") or []:
                        if isinstance(it, dict):
                            yield it
                elif "link" in sec:
                    yield sec
            elif isinstance(sec, list):
                for it in sec:
                    if isinstance(it, dict):
                        yield it


def _esc(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").
            replace(">", "&gt;").replace('"', "&quot;"))


def _reader_ok(link):
    """news_fetch.reader_ok: the one list of sites the reader skips. Without
    the fetcher module the reader stays off (there is no edition either)."""
    return _fetch_mod is not None and _fetch_mod.reader_ok(link)


def _edition_index():
    """(re)build the fetch-allowlist from edition.json when it changed."""
    try:
        stat = os.stat(NEWS_DIR / "edition.json")
    except OSError:
        return _edition_state
    with _edition_guard:
        if stat.st_mtime != _edition_state["mtime"]:
            links, hosts, generated = set(), set(), ""
            try:
                ed = json.loads((NEWS_DIR / "edition.json").read_text("utf-8"))
                generated = str(ed.get("generated") or "")
                groups = [ed.get("sections"), ed.get("curated")]
                for sec in _iter_sections(groups):
                    u = sec.get("link", "")
                    if not isinstance(u, str) or not _reader_ok(u):
                        continue
                    links.add(u)
                    hosts.add(urllib.parse.urlparse(u).netloc.lower())
            except Exception:
                pass
            _edition_state.update(mtime=stat.st_mtime, links=links, hosts=hosts, generated=generated)
    return _edition_state


class _PrivateHost(OSError):
    """A reader fetch would have reached a non-public address."""


def _resolve_public(host, port=None):
    """getaddrinfo results for host, or None if any address is not global.
    Lookup failures raise OSError, as getaddrinfo does."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return None
        if not ip.is_global:
            return None
    return infos or None


def _host_is_public(host):
    try:
        return _resolve_public(host) is not None
    except OSError:
        return False


def _connect_public(host, port, timeout):
    """Resolve host ONCE, refuse if any address is not public, then connect
    to one of exactly those addresses. Checking and then letting the socket
    resolve again would let a DNS server answer "public" to the check and
    "127.0.0.1" to the connect (DNS rebinding)."""
    infos = _resolve_public(host, port)
    if infos is None:
        raise _PrivateHost("%s does not resolve to public addresses" % host)
    err = None
    for family, socktype, proto, _, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            err = exc
            sock.close()
    raise err


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to the checked address. TLS still uses the hostname for SNI and
    certificate verification, so pinning the IP does not weaken either."""

    def connect(self):
        sock = _connect_public(self.host, self.port, self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PinnedHTTPSConnection, req, context=self._context)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    # Every hop opens a new _PinnedHTTPSConnection, which does the public
    # address check; this only keeps redirects on https and on edition hosts.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = urllib.parse.urlparse(newurl).netloc.lower()
        if not newurl.startswith("https://") or not _edition_index()["hosts"] & {host}:
            raise urllib.error.HTTPError(newurl, 403, "redirect outside allowlist", None, None)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _reader_opener():
    # No proxies: an HTTPS_PROXY from the environment would make the socket go
    # to the proxy, not to the checked address. Plain http is never opened
    # (edition links are https only and _SafeRedirect refuses http).
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _PinnedHTTPSHandler(), _SafeRedirect())


class _Node:
    __slots__ = ("tag", "attrs", "children", "dropped")
    def __init__(self, tag, attrs=None, dropped=False):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []
        self.dropped = dropped


class _TreeBuilder(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.stack = [self.root]
        self.skip_depth = 0

    def _inside_drop(self):
        return self.skip_depth > 0

    def handle_starttag(self, tag, attrs):
        ad = dict(attrs)
        cls = ad.get("class", "") + " " + ad.get("id", "")
        if tag in DROP_TAGS or DROP_CLASS.search(cls):
            if tag in VOID_TAGS:
                return  # void junk: no node, no state
            node = _Node(tag, ad, dropped=True)
            self.stack[-1].children.append(node)
            self.stack.append(node)
            self.skip_depth += 1
            return
        node = _Node(tag, ad)
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        if self._inside_drop() or tag in DROP_TAGS:
            return
        self.stack[-1].children.append(_Node(tag, dict(attrs)))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                for x in self.stack[i:]:
                    if x.dropped:
                        self.skip_depth = max(0, self.skip_depth - 1)
                del self.stack[i:]
                return

    def handle_data(self, data):
        if not self._inside_drop() and data and data.strip(" \t\r\n"):
            self.stack[-1].children.append(data)


def _best_srcset(v):
    best, bw = "", -1
    for part in v.split(","):
        bits = part.strip().split()
        if not bits:
            continue
        w = 0
        if len(bits) > 1:
            tail = bits[1].rstrip("wx")
            if tail.isdigit():
                w = int(tail)
        if w > bw:
            best, bw = bits[0], w
    return best


def _img_url(node, base):
    cand = ""
    for key in ("data-src", "data-original-src", "data-lazy-src",
                "data-Original", "data-srcset", "srcset", "src"):
        v = node.attrs.get(key, "")
        if not v or v.startswith("data:"):
            continue
        cand = _best_srcset(v) if "set" in key else v
        break
    if not cand:
        return ""
    return urllib.parse.urljoin(base, cand).strip()


def _gather(node, base):
    """collect (blocks, words) from a content node"""
    blocks = []
    words = [0]

    def inline(n):
        out = []
        imgs = []
        def walk(x):
            if isinstance(x, str):
                out.append(x)
                return
            if x.tag == "img":
                u = _img_url(x, base)
                if u:
                    imgs.append(u)
                return
            if x.tag == "br":
                out.append(" ")
                return
            for c in x.children:
                walk(c)
        for c in node_children(n):
            walk(c)
        return re.sub(r"\s+", " ", "".join(out)).strip(), imgs

    def node_children(n):
        return n.children

    def find_img(n):
        if isinstance(n, str):
            return ""
        if n.tag == "img":
            return _img_url(n, base)
        if n.tag == "source":
            return _best_srcset(n.attrs.get("srcset", ""))
        for c in n.children:
            u = find_img(c)
            if u:
                return u
        return ""

    def find_cap(n):
        if isinstance(n, str):
            return ""
        if n.tag == "figcaption":
            return inline(n)[0]
        for c in n.children:
            t = find_cap(c)
            if t:
                return t
        return ""

    def emit(n, depth=0):
        if depth > 40 or len(blocks) > 260 or words[0] > 90000:
            return
        if isinstance(n, str):
            return
        if n.tag == "img":
            u = _img_url(n, base)
            if u:
                blocks.append(("i", u))
            return
        if n.tag in ("picture", "figure"):
            u = find_img(n)
            cap = find_cap(n) if n.tag == "figure" else ""
            if u:
                blocks.append(("i", u, cap))
            elif cap:
                blocks.append(("p", _esc(cap)))
            return
        if n.tag in ("p", "h2", "h3", "h4", "h5", "blockquote", "li", "pre"):
            text, imgs = inline(n)
            if text and len(text) > 2 and not (len(text) < 45 and JUNK_LINE.search(text)):
                kind = "h" if n.tag in ("h2", "h3", "h4", "h5") else ("q" if n.tag == "blockquote" else "p")
                blocks.append((kind, _esc(text)))
                words[0] += len(text)
            for u in imgs:
                blocks.append(("i", u))
            return
        for c in n.children:
            if not isinstance(c, str):
                emit(c, depth + 1)

    emit(node)
    return blocks, words[0]


def _find_content(root, base):
    """pick the article container, then serialize it"""
    all_nodes = []
    def scan(n):
        for c in n.children:
            if isinstance(c, str):
                continue
            all_nodes.append(c)
            scan(c)
    scan(root)

    def text_len(n):
        def w(x):
            if isinstance(x, str):
                return len(x)
            return sum(w(c) for c in x.children)
        return w(n)

    def link_ratio(n):
        total = [0]
        linked = [0]
        def w(x):
            if isinstance(x, str):
                total[0] += len(x)
                return
            if x.tag == "a":
                linked[0] += text_len(x)
            for c in x.children:
                w(c)
        w(n)
        return (linked[0] / max(1, total[0]))

    candidates = [n for n in all_nodes
                  if n.tag in ("article", "section", "div", "main")
                  and (CAND_CLASS.search(n.attrs.get("class", "") + " " +
                                        n.attrs.get("id", ""))
                       or n.attrs.get("itemprop") == "articleBody")]
    scored = []
    for n in candidates:
        t = text_len(n)
        if t > 150:
            scored.append((t, n))
    if not scored:
        paras = {}
        def parent_of_para():
            def w(n, parents):
                if n.tag == "p":
                    key = tuple(id(p) for p in parents[-2:])
                    paras.setdefault(key, [parents[-1] if parents else n, 0])
                    paras[key][1] += text_len(n)
                for c in n.children:
                    if isinstance(c, str):
                        continue
                    w(c, parents + [n])
            w(root, [])
        parent_of_para()
        for _, (host, chars) in paras.items():
            if chars > 400 and host is not None:
                scored.append((chars * (1 - link_ratio(host)), host))
    if not scored:
        return None
    _, best = max(scored, key=lambda x: x[0])
    return best


def _extract(html_text, base):
    tb = _TreeBuilder()
    try:
        tb.feed(html_text)
        tb.close()
    except Exception:
        return {"ok": False, "reason": "parse-failed"}
    try:
        node = _find_content(tb.root, base)
        if node is None:
            return {"ok": False, "reason": "no-content"}
        blocks, words = _gather(node, base)
        meta = _meta_from_root(tb.root)
    except RecursionError:
        # the tree walks are recursive; unclosed tags can nest past the limit
        return {"ok": False, "reason": "parse-failed"}
    if words < 500:
        return {"ok": False, "reason": "short-or-gated", "title": meta.get("title", "")}
    parts = []
    for b in blocks:
        if b[0] == "i":
            cap = ("<figcaption>" + _esc(b[2]) + "</figcaption>") if len(b) > 2 and b[2] else ""
            parts.append('<figure class="rfig"><img loading="lazy" src="' + _esc(b[1]) + '" alt="">' + cap + "</figure>")
        elif b[0] == "h":
            parts.append("<h3>" + b[1] + "</h3>")
        elif b[0] == "q":
            parts.append("<blockquote>" + b[1] + "</blockquote>")
        else:
            parts.append("<p>" + b[1] + "</p>")
    meta.update({"ok": True, "words": words, "html": "".join(parts)})
    return meta


def _meta_from_root(root):
    out = {"title": "", "byline": ""}
    metas = []
    def scan(n):
        for c in n.children:
            if isinstance(c, str):
                continue
            if c.tag == "meta":
                metas.append(c)
            scan(c)
    scan(root)
    def pick(props):
        for m in metas:
            key = (m.attrs.get("property") or m.attrs.get("name") or "").lower()
            if key in props and m.attrs.get("content"):
                return m.attrs["content"].strip()
        return ""
    out["title"] = pick(["og:title", "twitter:title"])
    if not out["title"]:
        def find(n, tag):
            if isinstance(n, str):
                return ""
            if n.tag == tag:
                return "".join(x if isinstance(x, str) else find(x, tag) for x in n.children)
            for c in n.children:
                r = find(c, tag)
                if r:
                    return r
            return ""
        out["title"] = find(root, "title")
    t = re.sub(r"\s+", " ", out["title"]).strip()
    t = re.split(r"\s+[|\u2013-]\s+(?=[^|\u2013-]{1,32}$)", t)[0] if len(t) > 60 else t
    out["title"] = _esc(t[:220])
    by = pick(["article:author", "author", "twitter:creator", "parsely-author"])
    if by.startswith(("http://", "https://", "/")):
        by = ""
    out["byline"] = _esc(by[:120])
    return out


def _fetch_article(url):
    if not _read_semaphore.acquire(blocking=False):
        return {"ok": False, "reason": "busy"}
    try:
        # Feed publishers write these links. The opener's connections refuse
        # loopback, LAN and link-local targets on every hop, first included.
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "en-AU,en;q=0.9",
            "Accept-Encoding": "gzip",
            "Connection": "close",
        })
        opener = _reader_opener()
        with opener.open(req, timeout=READ_TIMEOUT) as resp:
            raw = resp.read(MAX_BYTES + 1)
            ctype = resp.headers.get("Content-Type", "")
            cenc = resp.headers.get("Content-Encoding") or ""
        if len(raw) > MAX_BYTES:
            return {"ok": False, "reason": "too-large"}
        if raw[:2] == b"\x1f\x8b" or "gzip" in cenc:
            # capped: a small gzip body can otherwise inflate to gigabytes
            try:
                raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, MAX_BYTES + 1)
            except zlib.error:
                pass
            if len(raw) > MAX_BYTES:
                return {"ok": False, "reason": "too-large"}
        if "html" not in ctype and "<html" not in raw[:4000].decode("latin-1", "replace").lower():
            return {"ok": False, "reason": "not-html"}
        return _extract(raw.decode("utf-8", errors="replace"), url)
    except urllib.error.HTTPError as exc:
        return {"ok": False, "reason": "http-" + str(exc.code)}
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, _PrivateHost):
            return {"ok": False, "reason": "private-host"}
        return {"ok": False, "reason": "fetch-failed"}
    except _PrivateHost:
        return {"ok": False, "reason": "private-host"}
    except Exception:
        return {"ok": False, "reason": "fetch-failed"}
    finally:
        _read_semaphore.release()


def _prune(buckets, window, now):
    """Drop IPs with no hits left in the window (call with _bucket_lock held).
    Only stale entries go, so a flood of new IPs cannot reset live limits."""
    if len(buckets) > 5000:
        for k in [k for k, v in buckets.items() if not v or now - v[-1] >= window]:
            del buckets[k]


def _rate_ok(ip):
    now = time.time()
    with _bucket_lock:
        hits = [t for t in _buckets.get(ip, []) if now - t < RATE_WINDOW]
        if len(hits) >= RATE_MAX:
            _buckets[ip] = hits
            return False
        hits.append(now)
        _buckets[ip] = hits
        _prune(_buckets, RATE_WINDOW, now)
        return True


# ------------------------------------------------------------------ settings
# Runtime settings live in NEWS_DIR/settings.json (next to edition.json, so the
# Docker volume keeps them). Environment variables only supply the starting
# values: once a value is saved from /settings, the saved value wins.

def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


ENV_DEFAULTS = {
    "fetch_ttl_seconds": _env_int("FETCH_TTL_SECONDS", 3600),
    "refresh_cooldown_seconds": _env_int("NEWS_REFRESH_COOLDOWN", 900),
}
ENV_ADMIN_PASSWORD = os.environ.get("NEWS_ADMIN_PASSWORD", "")
SECTION_KINDS = ("news", "curated")
# generous ceilings: they only keep a print from running for hours
MAX_SECTIONS = 100
MAX_FEEDS = 1000
_settings_lock = threading.Lock()


def _load_fetch_module():
    """news_fetch.py from the app folder, for its built-in feed list."""
    try:
        spec = importlib.util.spec_from_file_location("news_fetch", APP_DIR / "news_fetch.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception as exc:
        sys.stderr.write("could not load news_fetch.py defaults: %s\n" % exc)
        return None


_fetch_mod = _load_fetch_module()


def _default_sections():
    if _fetch_mod is None:
        return []
    return _fetch_mod.sections_to_json(_fetch_mod.DEFAULT_SECTIONS)


def _catalog():
    """Country desks and sports the settings page offers as tick-boxes."""
    if _fetch_mod is None or not hasattr(_fetch_mod, "catalog_json"):
        return {"countries": [], "sports": [], "sport_desk": None}
    return _fetch_mod.catalog_json()


class _SettingsUnreadable(Exception):
    pass


def _load_settings():
    """settings.json as a dict, {} when there is none yet. Raises
    _SettingsUnreadable when the file exists but cannot be used, so callers
    that write it back never replace it (and the password in it) with {}."""
    try:
        data = json.loads(SETTINGS_PATH.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        raise _SettingsUnreadable(str(exc)) from exc
    if not isinstance(data, dict):
        raise _SettingsUnreadable("it is not a JSON object")
    return data


def _read_settings():
    """Lenient read for display and timings: an unreadable file counts as empty."""
    try:
        return _load_settings()
    except _SettingsUnreadable as exc:
        sys.stderr.write("settings.json unreadable, ignoring it: %s\n" % exc)
        return {}


def _settings_problem():
    """Why settings.json cannot be used, or "" when it is fine (or absent)."""
    try:
        _load_settings()
        return ""
    except _SettingsUnreadable as exc:
        return str(exc)


def _write_settings(data):
    NEWS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS_PATH)


def _setting(key):
    val = _read_settings().get(key)
    return val if isinstance(val, int) else ENV_DEFAULTS[key]


def _cooldown():
    return _setting("refresh_cooldown_seconds")


def _int_in(val, lo, hi):
    if isinstance(val, bool):
        return None
    if isinstance(val, float) and val.is_integer():
        val = int(val)
    if isinstance(val, int) and lo <= val <= hi:
        return val
    return None


def _num_in(val, lo, hi):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return val if lo <= val <= hi else None


def _validate_sections(raw):
    """Clean the feed list sent by the settings page. Returns (sections, errors)."""
    errors = []
    if not isinstance(raw, list) or not raw:
        return None, ["Add at least one category."]
    if len(raw) > MAX_SECTIONS:
        return None, ["At most %d categories." % MAX_SECTIONS]
    out, ids, n_feeds, live = [], set(), 0, False
    for i, sec in enumerate(raw, 1):
        if not isinstance(sec, dict):
            errors.append("Section %d is malformed." % i)
            continue
        title = str(sec.get("title", "")).strip()[:60]
        label = title or "Section %d" % i
        sid = str(sec.get("id", "")).strip().lower()
        if not sid:
            sid = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        if not title:
            errors.append("%s needs a title." % label)
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", sid or ""):
            errors.append("%s: the id may only use a-z, 0-9 and hyphens." % label)
        elif sid in ids:
            errors.append("%s: the id \u201c%s\u201d is used twice." % (label, sid))
        ids.add(sid)
        kind = sec.get("kind", "news")
        if kind not in SECTION_KINDS:
            errors.append("%s: unknown kind." % label)
        cap = _int_in(sec.get("cap"), 1, 60)
        if cap is None:
            errors.append("%s: show between 1 and 60 stories." % label)
        enabled = sec.get("enabled", True)
        if not isinstance(enabled, bool):
            errors.append("%s: on/off must be true or false." % label)
        feeds, names = [], set()
        raw_feeds = sec.get("feeds", [])
        if not isinstance(raw_feeds, list):
            errors.append("%s: the feed list is malformed." % label)
            raw_feeds = []
        for j, f in enumerate(raw_feeds, 1):
            if not isinstance(f, dict):
                errors.append("%s, feed %d is malformed." % (label, j))
                continue
            name = str(f.get("name", "")).strip()[:80]
            url = str(f.get("url", "")).strip()
            age = _num_in(f.get("max_age_hours"), 1, 24 * 365)
            flabel = "%s, %s" % (label, name or "feed %d" % j)
            if not name:
                errors.append("%s needs a name." % flabel)
            elif name.lower() in names:
                errors.append("%s: two feeds in this section share that name." % flabel)
            names.add(name.lower())
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc or len(url) > 2000:
                errors.append("%s: the URL must start with http:// or https://." % flabel)
            if age is None:
                errors.append("%s: max age must be 1 to 8760 hours." % flabel)
            f_on = f.get("enabled", True)
            if not isinstance(f_on, bool):
                errors.append("%s: on/off must be true or false." % flabel)
            feeds.append({"name": name, "url": url, "max_age_hours": age, "enabled": f_on is not False})
            live = live or (enabled is not False and f_on is not False)
        n_feeds += len(feeds)
        out.append({"id": sid, "title": title, "kind": kind, "cap": cap,
                    "enabled": enabled is not False, "feeds": feeds})
    if n_feeds > MAX_FEEDS:
        errors.append("At most %d feeds in total." % MAX_FEEDS)
    if not errors and not live:
        errors.append("Turn on at least one category that has a feed turned on.")
    return (None if errors else out), errors


def _settings_view():
    """Everything the settings page shows (never the password hash)."""
    data = _read_settings()
    saved = data.get("sections")
    errors = {}
    try:
        ed = json.loads((NEWS_DIR / "edition.json").read_text("utf-8"))
        structured = ed.get("feed_errors")
        if isinstance(structured, list):
            for e in structured:
                if isinstance(e, dict):
                    errors["%s/%s" % (e.get("section", ""), e.get("source", ""))] = str(e.get("error", ""))
        else:  # editions printed before feed_errors existed
            for line in ed.get("errors") or []:
                key, _, msg = str(line).partition(": ")
                errors[key] = msg
        generated = ed.get("generated_human", "")
        generated_iso = ed.get("generated", "")
    except Exception:
        generated = generated_iso = ""
    return {
        "fetch_ttl_seconds": _setting("fetch_ttl_seconds"),
        "refresh_cooldown_seconds": _setting("refresh_cooldown_seconds"),
        "sections": saved if saved else _default_sections(),
        "custom_feeds": bool(saved),
        "catalog": _catalog(),
        "weather": _weather_location(data),
        "diversions": diversions.settings_from(data),
        "diversions_options": {
            "pieces": [[p, diversions.PIECE_NAMES[p]] for p in diversions.PIECES],
            "comics": [[c, diversions.COMIC_NAMES[c]] for c in diversions.COMICS],
        },
        "feed_errors": errors,
        "edition_generated": generated,
        # the page formats this in the visitor's own time zone; the server's
        # clock is usually UTC in Docker
        "edition_generated_iso": generated_iso,
        "refresh": dict(_refresh_state),
        "password_from_env": bool(ENV_ADMIN_PASSWORD),
        "updated": data.get("updated", ""),
        "server": {
            "NEWS_PORT": PORT, "NEWS_HOST": HOST, "NEWS_DIR": str(NEWS_DIR),
            "NEWS_STATIC_DIR": str(STATIC_DIR), "NEWS_FETCHER": str(FETCHER),
        },
    }


# ------------------------------------------------------------------ weather
# A small forecast row under the dateline. The location is chosen in settings
# (none by default, and then the row stays hidden). The server asks Open-Meteo
# (free, no key, CC BY 4.0) at most every WEATHER_TTL seconds and shares the
# answer with every visitor, so readers' addresses never reach a third party
# and the page's CSP can stay connect-src 'self'.

WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
WEATHER_TTL = 30 * 60          # fetch a fresh forecast this often
WEATHER_STALE_MAX = 3 * 3600   # after a failed fetch, keep showing one this old
WEATHER_RETRY = 5 * 60         # and wait this long before trying again
WEATHER_DAYS = 5
WEATHER_TIMEOUT = 8
WEATHER_MAX_BYTES = 256 * 1024
WEATHER_UNITS = ("celsius", "fahrenheit")
_weather_lock = threading.Lock()
_weather_cache = {"key": None, "data": None, "fetched": 0.0, "tried": 0.0}

# WMO weather interpretation codes, as Open-Meteo reports them, in words
_WMO = {
    0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Fog",
    51: "Drizzle", 53: "Drizzle", 55: "Drizzle", 56: "Freezing drizzle", 57: "Freezing drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Showers", 81: "Showers", 82: "Heavy showers", 85: "Snow showers", 86: "Snow showers",
    95: "Storms", 96: "Storms, hail", 99: "Storms, hail",
}


def _http_json(url, params):
    """GET a JSON document from one of the fixed Open-Meteo hosts."""
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": "DailyMarrow/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=WEATHER_TIMEOUT) as r:
        raw = r.read(WEATHER_MAX_BYTES + 1)
    if len(raw) > WEATHER_MAX_BYTES:
        raise ValueError("response too large")
    return json.loads(raw.decode("utf-8"))


def _weather_location(data=None):
    """The saved location, or None when the weather row is off."""
    loc = (data if data is not None else _read_settings()).get("weather")
    return loc if isinstance(loc, dict) and loc.get("name") else None


def _validate_weather(raw):
    """Settings-page weather choice -> (value to save or None to clear, errors)."""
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
    return {"name": name.strip(), "latitude": round(float(lat), 4),
            "longitude": round(float(lon), 4), "unit": unit}, []


def _shape_forecast(raw, loc):
    """Open-Meteo's answer -> the small document the front page reads.
    Raises ValueError when the answer is not what we asked for."""
    daily = raw.get("daily") if isinstance(raw, dict) else None
    if not isinstance(daily, dict):
        raise ValueError("no daily forecast")
    cols = [daily.get(k) for k in ("time", "weather_code", "temperature_2m_max",
                                   "temperature_2m_min", "precipitation_probability_max")]
    if not all(isinstance(c, list) for c in cols) or not cols[0]:
        raise ValueError("daily forecast is incomplete")

    def num(v):
        return round(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    days = []
    for date, code, hi, lo, rain in zip(*cols):
        if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise ValueError("bad date in forecast")
        days.append({"date": date, "sky": _WMO.get(code, ""), "hi": num(hi), "lo": num(lo),
                     "rain": num(rain)})
    now = raw.get("current") if isinstance(raw.get("current"), dict) else {}
    return {
        "enabled": True,
        "place": loc["name"].split(",")[0].strip(),
        "unit": "F" if loc["unit"] == "fahrenheit" else "C",
        "now": {"temp": num(now.get("temperature_2m")), "sky": _WMO.get(now.get("weather_code"), "")},
        "days": days[:WEATHER_DAYS],
        "as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": {"name": "Open-Meteo", "url": "https://open-meteo.com/"},
    }


def _fetch_forecast(loc):
    raw = _http_json(WEATHER_URL, {
        "latitude": loc["latitude"], "longitude": loc["longitude"],
        "current": "temperature_2m,weather_code",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "temperature_unit": loc["unit"], "timezone": "auto", "forecast_days": WEATHER_DAYS,
    })
    return _shape_forecast(raw, loc)


def _weather():
    """The forecast for /weather.json: cached, refetched every WEATHER_TTL,
    and a recent one kept through an Open-Meteo outage."""
    loc = _weather_location()
    if loc is None:
        return {"enabled": False}
    key = (loc["latitude"], loc["longitude"], loc["unit"], loc["name"])
    with _weather_lock:
        c = _weather_cache
        now = time.time()
        if c["key"] != key:
            c.update(key=key, data=None, fetched=0.0, tried=0.0)
        fresh = c["data"] is not None and now - c["fetched"] < WEATHER_TTL
        if not fresh and now - c["tried"] >= WEATHER_RETRY:
            c["tried"] = now
            try:
                c["data"] = _fetch_forecast(loc)
                c["fetched"] = now
            except Exception as exc:
                sys.stderr.write("weather fetch failed: %s\n" % exc)
        if c["data"] is not None and now - c["fetched"] < WEATHER_STALE_MAX:
            return c["data"]
        return {"enabled": True, "unavailable": True}


def _geocode(query):
    """Place search for the settings page: [{name, latitude, longitude}]."""
    raw = _http_json(GEOCODE_URL, {"name": query, "count": 8, "language": "en", "format": "json"})
    out = []
    for r in (raw.get("results") or []) if isinstance(raw, dict) else []:
        if not isinstance(r, dict):
            continue
        lat = _num_in(r.get("latitude"), -90, 90)
        lon = _num_in(r.get("longitude"), -180, 180)
        if lat is None or lon is None or not isinstance(r.get("name"), str):
            continue
        parts = [r.get("name"), r.get("admin1"), r.get("country")]
        label = ", ".join(p for i, p in enumerate(parts)
                          if isinstance(p, str) and p and p not in parts[:i])
        out.append({"name": label[:120], "latitude": lat, "longitude": lon})
    return out


# ------------------------------------------------------------ backup (XML)
# Settings back up to an OPML 2.0 file: categories are outlines holding feed
# outlines, so any feed reader can import the feeds too. What OPML has no
# words for (ids, story caps, on/off, max ages, timings, weather) rides along
# in the dm: namespace. The admin password is never written to it. Import
# also takes plain OPML from other readers and fills in defaults.

DM_NS = "urn:daily-marrow:settings:1"
SETTINGS_BODY_MAX = 4 * 1024 * 1024
IMPORT_DEFAULT_CAP = 10
IMPORT_DEFAULT_AGE = 48
ET.register_namespace("dm", DM_NS)


def _dm(name):
    return "{%s}%s" % (DM_NS, name)


def _effective_settings(data):
    """settings.json with the defaults filled in, as the backup records it."""
    return {
        "fetch_ttl_seconds": _setting("fetch_ttl_seconds"),
        "refresh_cooldown_seconds": _setting("refresh_cooldown_seconds"),
        "sections": data.get("sections") or _default_sections(),
        "weather": _weather_location(data),
        "diversions": diversions.settings_from(data),
    }


def _settings_xml(data):
    eff = _effective_settings(data)
    root = ET.Element("opml", {"version": "2.0"})
    head = ET.SubElement(root, "head")
    ET.SubElement(head, "title").text = "Daily Marrow settings"
    ET.SubElement(head, "dateCreated").text = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
    ET.SubElement(head, _dm("settings"), {
        "fetchTtlSeconds": str(eff["fetch_ttl_seconds"]),
        "refreshCooldownSeconds": str(eff["refresh_cooldown_seconds"]),
    })
    w = eff["weather"]
    if w:
        ET.SubElement(head, _dm("weather"), {
            "name": w["name"], "latitude": str(w["latitude"]),
            "longitude": str(w["longitude"]), "unit": w.get("unit", "celsius")})
    dv = eff["diversions"]
    ET.SubElement(head, _dm("diversions"), {
        "comic": dv["comic"], "show": " ".join(p for p in diversions.PIECES if dv["show"][p])})
    body = ET.SubElement(root, "body")
    for sec in eff["sections"]:
        cat = ET.SubElement(body, "outline", {
            "text": sec["title"], "title": sec["title"],
            _dm("id"): sec["id"], _dm("kind"): sec.get("kind", "news"),
            _dm("cap"): str(sec["cap"]),
            _dm("enabled"): "true" if sec.get("enabled", True) else "false"})
        for f in sec.get("feeds") or []:
            age = f["max_age_hours"]
            ET.SubElement(cat, "outline", {
                "type": "rss", "text": f["name"], "title": f["name"], "xmlUrl": f["url"],
                _dm("maxAgeHours"): str(int(age) if float(age).is_integer() else age),
                _dm("enabled"): "true" if f.get("enabled", True) else "false"})
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


class _ImportError(ValueError):
    pass


def _xml_number(val, cast=float):
    try:
        return cast(val) if val not in (None, "") else None
    except ValueError:
        return None


def _parse_settings_xml(raw):
    """An uploaded backup (or any OPML file) -> (draft settings, notes).
    The draft is not saved: the settings page shows it for review first.
    Raises _ImportError with a reason the page can show."""
    if len(raw) > SETTINGS_BODY_MAX:
        raise _ImportError("The file is larger than 4 MB.")
    # OPML never needs a DTD; refusing one rules out entity expansion tricks
    if re.search(rb"<!(DOCTYPE|ENTITY)", raw, re.I):
        raise _ImportError("The file declares a DOCTYPE or entities, which a settings file never needs.")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise _ImportError("The file is not valid XML (%s)." % exc) from exc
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
            draft["weather"] = None  # a Daily Marrow backup made with the weather off
        elif w is not None:
            draft["weather"] = {"name": w.get("name", ""), "unit": w.get("unit", "celsius"),
                                "latitude": _xml_number(w.get("latitude")),
                                "longitude": _xml_number(w.get("longitude"))}
        dv = head.find(_dm("diversions"))
        if dv is not None:
            on = (dv.get("show") or "").split()
            draft["diversions"] = {"comic": dv.get("comic", "xkcd"),
                                   "show": {p: p in on for p in diversions.PIECES}}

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
            sid = "%s-%d" % (base[:28], n)
            n += 1
        ids.add(sid)
        cap = _xml_number(el.get(_dm("cap")), int) if el is not None else None
        sec = {"id": sid, "title": title,
               "kind": (el.get(_dm("kind")) if el is not None else None) or "news",
               "cap": cap if cap is not None else IMPORT_DEFAULT_CAP,
               "enabled": (el.get(_dm("enabled")) if el is not None else None) != "false",
               "feeds": []}
        by_key[key] = sec
        sections.append(sec)
        return sec

    def walk(el, folder):
        nonlocal skipped
        for child in el.findall("outline"):
            url = (child.get("xmlUrl") or "").strip()
            if not url:
                # a folder: its feeds go to the nearest folder that is a category.
                # Top-level folders are categories; deeper ones fold into theirs.
                if folder is None:
                    category(child)  # keep empty categories from our own backups
                walk(child, child if folder is None else folder)
                continue
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                skipped += 1
                continue
            sec = category(folder)
            name = (child.get("title") or child.get("text") or parsed.netloc).strip()[:80] or parsed.netloc
            taken = {f["name"].lower() for f in sec["feeds"]}
            if any(f["url"] == url for f in sec["feeds"]):
                continue
            base, n = name, 2
            while name.lower() in taken:
                name = "%s (%d)" % (base[:74], n)
                n += 1
            age = _xml_number(child.get(_dm("maxAgeHours")))
            sec["feeds"].append({"name": name, "url": url,
                                 "max_age_hours": age if age is not None else IMPORT_DEFAULT_AGE,
                                 "enabled": child.get(_dm("enabled")) != "false"})

    walk(root.find("body"), None)
    if not any(s["feeds"] for s in sections):
        raise _ImportError("The file has no RSS or Atom feeds in it.")
    draft["sections"] = sections
    if skipped:
        notes.append("%d %s without an http(s) address %s skipped."
                     % (skipped, "entry" if skipped == 1 else "entries", "was" if skipped == 1 else "were"))
    return draft, notes


def _check_import(draft):
    """Run an imported draft through the same checks as a save.
    Returns (clean draft, errors)."""
    errors = []
    out = {}
    sections, sec_errors = _validate_sections(draft["sections"])
    errors += sec_errors
    out["sections"] = sections
    if "fetch_ttl_seconds" in draft:
        ttl = _int_in(draft["fetch_ttl_seconds"], 0, 7 * 86400)
        if ttl is None or 0 < ttl < 300:
            errors.append("Edition max age in the file must be off, or between 5 minutes and 7 days.")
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
    return (None if errors else out), errors


# ------------------------------------------------------------- admin access
# One admin password guards /settings. It comes from NEWS_ADMIN_PASSWORD when
# set, otherwise it is chosen on first visit using a one-time setup code that
# the server prints to its log (so a stranger who finds the page first cannot
# claim it). Sessions are random tokens held in memory, sent as an HttpOnly,
# SameSite=Strict cookie; every admin POST also needs a custom header, which
# a cross-site form or fetch cannot send without a CORS preflight we refuse.

# OWASP's 2023 figure for PBKDF2-SHA256. Hashes made with fewer rounds are
# upgraded the next time that password signs in.
PBKDF2_ITERS = 600_000
SESSION_TTL = 12 * 3600
SESSION_COOKIE = "dm_admin"
ADMIN_HEADER = "X-Daily-Marrow"
_sessions = {}            # token -> expiry
_session_lock = threading.Lock()
_setup_code = {"code": ""}
_login_buckets = {}
LOGIN_WINDOW = 600.0
LOGIN_MAX = 10            # attempts per IP per 10 minutes


def _hash_password(password, salt=None, iters=PBKDF2_ITERS):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
    return {"salt": salt.hex(), "hash": digest.hex(), "iterations": iters}


def _password_set():
    if ENV_ADMIN_PASSWORD:
        return True
    try:
        return bool(_load_settings().get("admin"))
    except _SettingsUnreadable:
        # it may well hold a password: never drop back to first-run setup
        return True


def _upgrade_hash(password):
    """Re-hash a stored password made with fewer rounds than PBKDF2_ITERS."""
    if ENV_ADMIN_PASSWORD:
        return
    with _settings_lock:
        try:
            data = _load_settings()
        except _SettingsUnreadable:
            return
        rec = data.get("admin") or {}
        try:
            if int(rec.get("iterations", 0)) >= PBKDF2_ITERS:
                return
        except (TypeError, ValueError):
            pass
        data["admin"] = _hash_password(password)
        _write_settings(data)


def _check_password(password):
    if ENV_ADMIN_PASSWORD:
        return hmac.compare_digest(password.encode("utf-8"), ENV_ADMIN_PASSWORD.encode("utf-8"))
    rec = _read_settings().get("admin") or {}
    try:
        trial = _hash_password(password, bytes.fromhex(rec["salt"]), int(rec["iterations"]))
        return hmac.compare_digest(trial["hash"], rec["hash"])
    except Exception:
        return False


def _ensure_setup_code():
    """Print a one-time setup code when no admin password exists yet."""
    if _password_set():
        _setup_code["code"] = ""
        return
    if not _setup_code["code"]:
        _setup_code["code"] = "-".join(secrets.token_hex(2) for _ in range(3))
    print("Settings are locked until an admin password is chosen. Open /settings "
          "and enter this setup code: %s" % _setup_code["code"], flush=True)


def _new_session():
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _session_lock:
        for k in [k for k, exp in _sessions.items() if exp < now]:
            del _sessions[k]
        if len(_sessions) > 50:
            del _sessions[min(_sessions, key=_sessions.get)]
        _sessions[token] = now + SESSION_TTL
    return token


def _login_rate_ok(ip):
    now = time.time()
    with _bucket_lock:
        hits = [t for t in _login_buckets.get(ip, []) if now - t < LOGIN_WINDOW]
        ok = len(hits) < LOGIN_MAX
        if ok:
            hits.append(now)
        _login_buckets[ip] = hits
        _prune(_login_buckets, LOGIN_WINDOW, now)
        return ok


def _start_refresh(force=False):
    """Run the fetcher in the background. Returns (started, retry_in_seconds).

    force skips the cooldown (used by the admin after saving new feeds)."""
    cooldown = _cooldown()
    with _refresh_lock:
        if _refresh_state["running"]:
            return False, 0
        elapsed = time.time() - _refresh_state["last_started"]
        if elapsed < cooldown and not force:
            return False, int(cooldown - elapsed)
        _refresh_state["running"] = True
        _refresh_state["last_started"] = time.time()

    def run():
        try:
            rc = subprocess.run([sys.executable, str(FETCHER)], timeout=600).returncode
            _refresh_state["last_rc"] = rc
        except Exception:
            _refresh_state["last_rc"] = -1
        finally:
            _refresh_state["running"] = False

    threading.Thread(target=run, daemon=True).start()
    return True, 0


def _auto_fetch_if_stale():
    """Fetch if edition.json is missing or older than the edition max age.

    A max age of 0 turns automatic fetching off (Refresh still works)."""
    ttl = _setting("fetch_ttl_seconds")
    edition_path = NEWS_DIR / "edition.json"
    if not edition_path.exists():
        # retried each minute until one lands, still bound by the cooldown
        if _start_refresh()[0]:
            print("No edition.json found, fetching now...", flush=True)
        return
    if ttl <= 0 or _refresh_state["running"]:
        return
    age = time.time() - edition_path.stat().st_mtime
    if age > ttl:
        started, _ = _start_refresh()
        if started:
            print("edition.json is %ds old (> %ds), fetching..." % (age, ttl), flush=True)


def _auto_fetch_loop():
    """Keep the edition fresh while the server runs, checking once a minute."""
    while True:
        time.sleep(60)
        try:
            _auto_fetch_if_stale()
        except Exception as exc:
            sys.stderr.write("auto-fetch check failed: %s\n" % exc)


# Response hardening. Every response gets the basic headers below; HTML pages
# also get a Content-Security-Policy. The pages' inline <script> blocks are
# allowed by their SHA-256 hash, so anything injected later (say, through the
# reader's extracted article HTML) cannot run script. Images may come from any
# feed or article host; everything else must come from this server.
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
_INLINE_SCRIPT = re.compile(rb"<script>(.*?)</script>", re.S)
_csp_cache = {}  # path -> (mtime, header)


def _csp_for(target, data):
    """CSP header for an HTML file, with hashes of its inline scripts."""
    mtime = target.stat().st_mtime
    hit = _csp_cache.get(target)
    if hit and hit[0] == mtime:
        return hit[1]
    # Browsers hash the script after turning CRLF and lone CR into LF (the
    # HTML spec's input preprocessing), so a checkout with Windows line
    # endings (Git for Windows' default) must be hashed the same way
    hashes = "".join(
        " 'sha256-%s'" % base64.b64encode(hashlib.sha256(
            m.group(1).replace(b"\r\n", b"\n").replace(b"\r", b"\n")).digest()).decode()
        for m in _INLINE_SCRIPT.finditer(data))
    header = CSP_TEMPLATE % hashes
    _csp_cache[target] = (mtime, header)
    return header


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "DailyMarrow/1.0"
    protocol_version = "HTTP/1.1"
    # idle or trickling keep-alive connections are dropped instead of each
    # holding a thread forever
    timeout = 30
    # After a reply that left the request body unread, closing the socket with
    # those bytes still queued makes the OS send a TCP reset, which can wipe
    # out the reply in flight: the client sees "connection reset" instead of
    # our 400/403. So in that case finish sending, then swallow what the
    # client is still uploading (within these limits) before closing, the
    # "lingering close" nginx and Apache do.
    LINGER_SECONDS = 2
    LINGER_BYTES = 1024 * 1024
    _linger = False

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

    def _send(self, data, ctype="text/html; charset=utf-8", status=200, cache=False, headers=None):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=604800" if cache else "no-cache")
        for k, v in {**BASE_HEADERS, **(headers or {})}.items():
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _file(self, rel, cache=False, base=None):
        base = base or STATIC_DIR
        if ".." in rel.split("/"):
            self._send("Not found.\n", "text/plain", 404)
            return
        target = (base / rel).resolve()
        if base not in target.parents and target != base:
            self._send("Not found.\n", "text/plain", 404)
            return
        if not target.is_file():
            self._send("Not found.\n", "text/plain", 404)
            return
        ct, _ = mimetypes.guess_type(str(target))
        data = target.read_bytes()
        headers = None
        if target.suffix == ".html":
            headers = {"Content-Security-Policy": _csp_for(target, data)}
        self._send(data, ct or "application/octet-stream", cache=cache, headers=headers)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"

        if path.startswith("/fonts/"):
            self._file(path.lstrip("/"), cache=True)
            return
        # favicons are long-cache assets shared by every page load
        if path in ("/favicon.ico", "/favicon.svg", "/apple-touch-icon.png") or path.startswith("/favicon-"):
            self._file(path.lstrip("/"), cache=True)
            return
        if path == "/read":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            self._read(qs.get("url", [""])[0])
            return
        if path == "/":
            self._file("index.html")
            return
        if path == "/edition.json":
            self._file("edition.json", base=NEWS_DIR)
            return
        if path == "/refresh-status":
            # "edition" lets an open front page notice that a newer one is out
            status = dict(_refresh_state, edition=_edition_index()["generated"])
            self._send(json.dumps(status), "application/json")
            return
        if path == "/weather.json":
            self._send(json.dumps(_weather()), "application/json")
            return
        if path == "/diversions.json":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            day = diversions.pick_date(qs.get("date", [""])[0])
            data = _read_settings()
            out = diversions.build(day, diversions.settings_from(data), _weather_location(data), DIVERSIONS_IMG)
            self._send(json.dumps(out), "application/json")
            return
        if path == "/diversions/words.json":
            self._send(json.dumps({"words": diversions.valid_words()}), "application/json", cache=True)
            return
        if path.startswith("/diversions/img/"):
            name = path[len("/diversions/img/"):]
            if not diversions.IMG_RE.match(name):
                self._send("Not found.\n", "text/plain", 404)
                return
            self._file(name, cache=True, base=DIVERSIONS_IMG)
            return
        if path == "/settings":
            self._file("settings.html")
            return
        if path == "/api/settings/export":
            if not self._authed():
                self._json({"ok": False, "error": "Please sign in again."}, 401)
                return
            name = "daily-marrow-settings-%s.xml" % time.strftime("%Y-%m-%d")
            self._send(_settings_xml(_read_settings()), "application/xml; charset=utf-8",
                       headers={"Content-Disposition": 'attachment; filename="%s"' % name})
            return
        if path == "/api/weather/search":
            if not self._authed():
                self._json({"ok": False, "error": "Please sign in again."}, 401)
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("q", [""])[0].strip()
            if not 2 <= len(q) <= 80:
                self._json({"ok": False, "error": "Type at least two letters of a place name."}, 400)
                return
            try:
                self._json({"ok": True, "results": _geocode(q)})
            except Exception as exc:
                sys.stderr.write("place search failed: %s\n" % exc)
                self._json({"ok": False, "error": "The place search is not answering. Try again shortly."}, 502)
            return
        if path == "/api/settings":
            if not self._authed():
                self._json({"auth": False, "setup": not _password_set()}, 401)
                return
            view = _settings_view()
            view["auth"] = True
            self._json(view)
            return
        # nothing else is public: STATIC_DIR may be the app folder, which also
        # holds the server source (and .git in a checkout)
        self._send("Not found.\n", "text/plain", 404)

    def _client_ip(self):
        # Behind a reverse proxy the real visitor is in X-Forwarded-For. Only
        # believe it when the direct client is a trusted proxy, and read it
        # from the right: proxies append, so the left end is whatever the
        # visitor chose to send. The first untrusted hop is the visitor.
        ip = self.client_address[0]
        if not _is_trusted_proxy(ip):
            return ip
        hops = [h.strip() for h in self.headers.get("X-Forwarded-For", "").split(",")]
        for hop in reversed([h for h in hops if h]):
            if not _is_trusted_proxy(hop):
                return hop
            ip = hop
        return ip

    def _unread_body(self):
        """The request body is not being read: close after replying, or its
        bytes would be parsed as the next request on this connection."""
        try:
            unread = int(self.headers.get("Content-Length") or 0) != 0
        except ValueError:
            unread = True
        if unread or self.headers.get("Transfer-Encoding"):
            self.close_connection = self._linger = True

    def _read(self, url):
        url = url.split("#")[0]
        idx = _edition_index()
        if url not in idx["links"]:
            self._send(json.dumps({"ok": False, "reason": "not-in-edition"}),
                       "application/json", status=403)
            return
        if not _rate_ok(self._client_ip()):
            self._send(json.dumps({"ok": False, "reason": "rate-limited"}),
                       "application/json", status=429)
            return
        now = time.time()
        with _read_lock:
            hit = _read_cache.get(url)
            if hit and hit[0] > now:
                payload = hit[1]
            else:
                payload = None
        if payload is None:
            payload = _fetch_article(url)
            # cache only settled answers: "busy" or a network blip must not
            # break the story for every reader until the TTL runs out
            if payload.get("ok") or payload.get("reason") == "short-or-gated":
                with _read_lock:
                    if len(_read_cache) >= READ_CACHE_MAX:
                        for k in sorted(_read_cache, key=lambda k: _read_cache[k][0])[: READ_CACHE_MAX // 2]:
                            _read_cache.pop(k, None)
                    _read_cache[url] = (now + READ_TTL, payload)
        body = json.dumps(payload, default=str)
        self._send(body, "application/json",
                   status=200 if payload.get("ok") or payload.get("reason") == "short-or-gated" else 502)

    # ---------------------------------------------------------------- admin
    def _json(self, payload, status=200, headers=None):
        self._send(json.dumps(payload), "application/json", status, headers=headers)

    def _session_token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == SESSION_COOKIE:
                return v
        return ""

    def _authed(self):
        token = self._session_token()
        if not token:
            return False
        with _session_lock:
            exp = _sessions.get(token)
            if exp and exp > time.time():
                return True
            _sessions.pop(token, None)
        return False

    def _via_https(self):
        """The visitor reached a trusted proxy over HTTPS (X-Forwarded-Proto).
        The server itself only speaks plain HTTP."""
        if not _is_trusted_proxy(self.client_address[0]):
            return False
        return self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https"

    def _cookie(self, token, max_age):
        # Secure only over HTTPS: browsers drop Secure cookies set over http,
        # which would make signing in impossible on a plain LAN setup
        return {"Set-Cookie": "%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d%s"
                % (SESSION_COOKIE, token, max_age, "; Secure" if self._via_https() else "")}

    def _body_bytes(self, limit):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > limit:
            return None
        return self.rfile.read(n)

    def _body_json(self, limit=512 * 1024):
        raw = self._body_bytes(limit)
        if raw is None:
            return None
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def _admin_post(self, path):
        if self.headers.get(ADMIN_HEADER) != "1":
            self._unread_body()
            self._json({"ok": False, "error": "Missing request header."}, 403)
            return
        big = path in ("/api/settings", "/api/settings/import") and self._authed()
        limit = SETTINGS_BODY_MAX if big else 512 * 1024
        if path == "/api/settings/import":
            raw = self._body_bytes(limit)
            body = {} if raw is not None else None
        else:
            body = self._body_json(limit)
        if body is None:
            # may have bailed out before reading the body
            self.close_connection = self._linger = True
            self._json({"ok": False, "error": "Bad request."}, 400)
            return

        if path != "/api/settings/logout":
            problem = _settings_problem()
            if problem:
                # signing in would fail on a missing hash and saving would
                # overwrite the file, password included: refuse both
                self._json({"ok": False, "error": (
                    "settings.json on the server cannot be read (%s), so nothing can be "
                    "signed in to or saved. Fix the file, or delete it to start again: the "
                    "built-in feeds come back and a new setup code is printed on restart."
                    % problem)}, 503)
                return

        if path == "/api/settings/login":
            if not _login_rate_ok(self._client_ip()):
                self._json({"ok": False, "error": "Too many attempts. Wait a few minutes."}, 429)
                return
            if _password_set():
                password = str(body.get("password", ""))
                if not _check_password(password):
                    self._json({"ok": False, "error": "That password is not right."}, 403)
                    return
                _upgrade_hash(password)
            else:
                code = str(body.get("setup_code", "")).strip().lower()
                new = str(body.get("new_password", ""))
                if not _setup_code["code"] or not hmac.compare_digest(code, _setup_code["code"]):
                    self._json({"ok": False, "error": "That setup code is not right. "
                                "It is printed in the server log."}, 403)
                    return
                if len(new) < 8:
                    self._json({"ok": False, "error": "Choose a password of at least 8 characters."}, 400)
                    return
                with _settings_lock:
                    data = _load_settings()
                    data["admin"] = _hash_password(new)
                    _write_settings(data)
                _setup_code["code"] = ""
            self._json({"ok": True}, headers=self._cookie(_new_session(), SESSION_TTL))
            return

        if path == "/api/settings/logout":
            with _session_lock:
                _sessions.pop(self._session_token(), None)
            self._json({"ok": True}, headers=self._cookie("", 0))
            return

        if not self._authed():
            self._json({"ok": False, "error": "Please sign in again."}, 401)
            return

        if path == "/api/settings":
            errors = []
            ttl = _int_in(body.get("fetch_ttl_seconds"), 0, 7 * 86400)
            if ttl is None or 0 < ttl < 300:
                errors.append("Edition max age must be off, or between 5 minutes and 7 days.")
            cooldown = _int_in(body.get("refresh_cooldown_seconds"), 60, 86400)
            if cooldown is None:
                errors.append("Refresh cooldown must be between 1 minute and 24 hours.")
            sections = None
            if body.get("sections") is not None:
                sections, sec_errors = _validate_sections(body.get("sections"))
                errors += sec_errors
            # absent: leave the weather location as it is; null: turn it off
            weather, weather_errors = _validate_weather(body.get("weather"))
            errors += weather_errors
            # absent: leave the Diversions choices as they are
            div = None
            if "diversions" in body:
                div, div_errors = diversions.validate(body.get("diversions"))
                errors += div_errors
            if errors:
                self._json({"ok": False, "errors": errors}, 400)
                return
            with _settings_lock:
                data = _load_settings()
                data["fetch_ttl_seconds"] = ttl
                data["refresh_cooldown_seconds"] = cooldown
                if sections is None:
                    data.pop("sections", None)  # back to the built-in feed list
                else:
                    data["sections"] = sections
                if "weather" in body:
                    if weather is None:
                        data.pop("weather", None)
                    else:
                        data["weather"] = weather
                if div is not None:
                    data["diversions"] = div
                data["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                _write_settings(data)
            started = False
            if body.get("refresh_now"):
                started, _ = _start_refresh(force=True)
            view = _settings_view()
            view.update(ok=True, auth=True, refresh_started=started)
            self._json(view)
            return

        if path == "/api/settings/import":
            try:
                draft, notes = _parse_settings_xml(raw)
            except _ImportError as exc:
                self._json({"ok": False, "errors": [str(exc)]}, 400)
                return
            clean, errors = _check_import(draft)
            if errors:
                self._json({"ok": False, "errors": ["The file was read, but: " + e for e in errors[:20]]}, 400)
                return
            n = sum(len(sec["feeds"]) for sec in clean["sections"])
            self._json({"ok": True, "draft": clean, "notes": notes,
                        "summary": {"categories": len(clean["sections"]), "feeds": n}})
            return

        if path == "/api/settings/password":
            if ENV_ADMIN_PASSWORD:
                self._json({"ok": False, "error": "The password is set by NEWS_ADMIN_PASSWORD "
                            "and can only be changed there."}, 400)
                return
            if not _check_password(str(body.get("current", ""))):
                self._json({"ok": False, "error": "The current password is not right."}, 403)
                return
            new = str(body.get("new", ""))
            if len(new) < 8:
                self._json({"ok": False, "error": "Choose a password of at least 8 characters."}, 400)
                return
            with _settings_lock:
                data = _load_settings()
                data["admin"] = _hash_password(new)
                _write_settings(data)
            # sign out every other browser
            token = self._session_token()
            with _session_lock:
                for k in [k for k in _sessions if k != token]:
                    del _sessions[k]
            self._json({"ok": True})
            return

        self._json({"ok": False, "error": "Not found."}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/settings"):
            self._admin_post(path)
            return
        self._unread_body()
        if path == "/refresh":
            started, retry_in = _start_refresh()
            payload = {"started": started, "running": _refresh_state["running"]}
            if retry_in:
                payload["cooldown"] = True
                payload["retry_in"] = retry_in
            self._send(json.dumps(payload), "application/json")
            return
        self._send("Not found.\n", "text/plain", 404)

    def parse_request(self):
        # a keep-alive connection reuses this handler: forget the previous
        # request's headers, so a malformed one is never logged under them
        self.headers = None
        return super().parse_request()

    def log_message(self, fmt, *args):
        # the visitor, not the reverse proxy in front (same rule as the rate
        # limits); a request that failed before its headers were read has
        # only the direct peer
        try:
            who = self._client_ip() if self.headers is not None else self.client_address[0]
        except Exception:
            who = self.client_address[0]
        sys.stderr.write("%s - %s\n" % (who, fmt % args))


class ThreadingServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    NEWS_DIR.mkdir(parents=True, exist_ok=True)
    mimetypes.add_type("font/woff2", ".woff2")
    mimetypes.add_type("application/json", ".json")
    mimetypes.add_type("image/vnd.microsoft.icon", ".ico")
    try:
        srv = ThreadingServer((HOST, PORT), Handler)
    except OSError as exc:
        sys.stderr.write("cannot bind %s:%d: %s\n" % (HOST, PORT, exc))
        return 1
    print("Daily Marrow listening on http://%s:%d/" % (HOST, PORT), flush=True)
    print("Data folder: %s" % NEWS_DIR, flush=True)
    _ensure_setup_code()
    # Auto-fetch on startup if edition is missing or stale, then keep checking
    _auto_fetch_if_stale()
    threading.Thread(target=_auto_fetch_loop, daemon=True).start()

    # `docker stop` sends SIGTERM. As PID 1, Python would ignore it and get
    # killed after the 10 s grace period; exit cleanly and at once instead.
    def _stop(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _stop)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
