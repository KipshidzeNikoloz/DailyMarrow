#!/usr/bin/env python3
"""Shared SSRF guards, safe HTTP fetching, robots.txt, HTML sanitising,
rate limiting, and path containment helpers."""

from __future__ import annotations

import contextlib
import gzip
import html
import html.parser
import http.client
import ipaddress
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import config

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 DailyMarrow/2.0"
)


class UnsafeURLError(ValueError):
    """URL rejected by the SSRF / scheme policy."""


class FetchError(OSError):
    """Network / transport failure while fetching a URL."""


class ContentTooLarge(FetchError):
    """Response exceeded the configured byte cap."""


@dataclass
class FetchResult:
    url: str
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    content_type: str = ""
    redirect_history: list[str] = field(default_factory=list)

    def text(self) -> str:
        charset = "utf-8"
        for part in self.content_type.split(";")[1:]:
            key, _, value = part.strip().partition("=")
            if key.lower() == "charset" and value:
                charset = value.strip().strip("\"'")
                break
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")

    def header(self, name: str, default: str = "") -> str:
        target = name.lower()
        for key, value in self.headers.items():
            if key.lower() == target:
                return value
        return default


# --------------------------------------------------------------------------
# SSRF policy
# --------------------------------------------------------------------------


def _ip_is_public(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    allow_loopback: bool = False,
    allow_private: bool = False,
) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # These are never acceptable, even when a private/self-hosted target is
    # explicitly allowed (cloud metadata, multicast, unspecified).
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False
    if allow_private:
        if ip.is_loopback:
            return True
        # Reserved ranges (240.0.0.0/4, 255.255.255.255, ...) can also report
        # is_private=True, so reject them before allowing private targets.
        if ip.is_reserved:
            return False
        if ip.is_private:
            return True
        return bool(ip.is_global)
    if ip.is_loopback and allow_loopback:
        return True
    if ip.is_private or ip.is_loopback or ip.is_reserved:
        return False
    return bool(ip.is_global)


def _resolve_public_infos(
    host: str,
    port: int | None,
    allow_loopback: bool = False,
    allow_private: bool = False,
) -> tuple[list[tuple], str]:
    if not host:
        raise UnsafeURLError("URL has no host")
    # Literal IP addresses skip DNS.
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        if not _ip_is_public(literal, allow_loopback, allow_private):
            raise UnsafeURLError(f"{host} is not a public address")
        family = socket.AF_INET6 if literal.version == 6 else socket.AF_INET
        sockaddr = (str(literal), port or 0)
        if literal.version == 6:
            sockaddr = (str(literal), port or 0, 0, 0)
        return [(family, socket.SOCK_STREAM, 0, "", sockaddr)], str(literal)

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise FetchError(f"DNS lookup failed for {host}: {exc}") from exc
    if not infos:
        raise FetchError(f"DNS lookup returned no addresses for {host}")
    first_ip = ""
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError as exc:
            raise UnsafeURLError(f"unparseable address for {host}") from exc
        if not _ip_is_public(ip, allow_loopback, allow_private):
            raise UnsafeURLError(f"{host} resolves to non-public address {ip}")
        if not first_ip:
            first_ip = str(ip)
    return infos, first_ip


def _validate_url(
    url: str,
    allow_loopback: bool = False,
    resolve_dns: bool = True,
    allow_private: bool = False,
) -> tuple[urllib.parse.SplitResult, str, list[tuple] | None]:
    if not isinstance(url, str) or not url.strip():
        raise UnsafeURLError("empty URL")
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError as exc:
        raise UnsafeURLError(f"malformed URL: {exc}") from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise UnsafeURLError(f"unsupported scheme: {parts.scheme!r}")
    if parts.username is not None or parts.password is not None:
        raise UnsafeURLError("credentials in URL are not allowed")
    host = parts.hostname
    if not host:
        raise UnsafeURLError("URL has no host")
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeURLError(f"invalid port: {exc}") from exc
    if port is not None and not (0 < port < 65536):
        raise UnsafeURLError("invalid port")
    if resolve_dns:
        infos, ip = _resolve_public_infos(host, port, allow_loopback, allow_private)
        return parts, ip, infos
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        if not _ip_is_public(literal, allow_loopback, allow_private):
            raise UnsafeURLError(f"{host} is not a public address")
        return parts, str(literal), None
    host_lower = host.lower()
    if (
        host_lower in ("localhost", "localhost.localdomain")
        or host_lower.endswith(".localhost")
    ) and not allow_loopback and not allow_private:
        raise UnsafeURLError(f"{host} is not a public address")
    return parts, "", None


def validate_public_url(
    url: str,
    allow_loopback: bool = False,
    resolve_dns: bool = True,
    allow_private: bool = False,
) -> tuple[urllib.parse.SplitResult, str]:
    """Validate a URL for outbound fetching.

    Returns ``(parsed_url, resolved_ip)``.  Raises :class:`UnsafeURLError` if
    the scheme is not http(s), the URL embeds credentials, or any DNS answer
    is not globally routable.  With ``resolve_dns=False`` (used for injected
    test fetchers), syntax, literal IPs and localhost names are still checked
    but hostnames are not resolved.  With ``allow_private=True`` LAN/loopback
    addresses are permitted, but link-local metadata, multicast, reserved and
    unspecified addresses are still rejected.
    """
    parts, ip, _infos = _validate_url(
        url,
        allow_loopback=allow_loopback,
        resolve_dns=resolve_dns,
        allow_private=allow_private,
    )
    return parts, ip


def _sockaddr_with_port(sockaddr, port: int):
    if not isinstance(sockaddr, tuple):
        return sockaddr
    if len(sockaddr) == 2:
        return (sockaddr[0], port)
    if len(sockaddr) >= 4:
        return (sockaddr[0], port, sockaddr[2], sockaddr[3])
    return (sockaddr[0], port, *sockaddr[2:])


def _connect_pinned(
    host: str,
    port: int,
    timeout: float,
    allow_loopback: bool,
    *,
    infos: list[tuple] | None = None,
    allow_private: bool = False,
) -> socket.socket:
    if infos is None:
        infos, _ip = _resolve_public_infos(
            host, port, allow_loopback, allow_private
        )
    last_error: OSError | None = None
    for family, socktype, proto, _canon, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(_sockaddr_with_port(sockaddr, port))
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise FetchError(f"could not connect to {host}: {last_error}")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    allow_loopback = False
    allow_private = False
    resolved_infos: list[tuple] | None = None

    def connect(self) -> None:
        timeout = float(self.timeout) if isinstance(self.timeout, (int, float)) else 12.0
        self.sock = _connect_pinned(
            self.host,
            self.port,
            timeout,
            self.allow_loopback,
            infos=self.resolved_infos,
            allow_private=self.allow_private,
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    allow_loopback = False
    allow_private = False
    resolved_infos: list[tuple] | None = None

    def connect(self) -> None:
        timeout = float(self.timeout) if isinstance(self.timeout, (int, float)) else 12.0
        sock = _connect_pinned(
            self.host,
            self.port,
            timeout,
            self.allow_loopback,
            infos=self.resolved_infos,
            allow_private=self.allow_private,
        )
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)  # type: ignore[attr-defined]


def _decode_body(raw: bytes, headers: dict[str, str], max_bytes: int) -> bytes:
    enc = ""
    for key, value in headers.items():
        if key.lower() == "content-encoding":
            enc = value.lower().strip()
            break
    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
        try:
            raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, max_bytes + 1)
        except (zlib.error, gzip.BadGzipFile):
            return raw
    elif enc == "deflate":
        try:
            raw = zlib.decompressobj().decompress(raw, max_bytes + 1)
        except zlib.error:
            return raw
    return raw


def safe_fetch_url(
    url: str,
    timeout: float | None = None,
    max_bytes: int | None = None,
    max_redirects: int = 4,
    headers: dict[str, str] | None = None,
    allow_loopback: bool = False,
    allow_private: bool = False,
    validate_redirect_host=None,
    method: str = "GET",
    body: bytes | None = None,
) -> FetchResult:
    """Fetch ``url`` with DNS pinning, SSRF validation on every hop, and a
    hard response-size cap.  HTTP statuses (including 4xx/5xx) are returned
    in the result; only transport/policy errors raise."""
    timeout = float(config.EXTRACT_TIMEOUT_SECONDS if timeout is None else timeout)
    max_bytes = int(config.EXTRACT_MAX_BYTES if max_bytes is None else max_bytes)
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "close",
    }
    if headers:
        req_headers.update(headers)

    current_url = url
    history: list[str] = []
    redirects = 0
    while True:
        parts, _ip, resolved_infos = _validate_url(
            current_url,
            allow_loopback=allow_loopback,
            allow_private=allow_private,
        )
        if validate_redirect_host is not None and not validate_redirect_host(current_url):
            raise UnsafeURLError(f"redirect host not allowed: {parts.netloc}")
        scheme = parts.scheme.lower()
        host = parts.hostname or ""
        port = parts.port or (443 if scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        conn: http.client.HTTPConnection
        if scheme == "https":
            ctx = ssl.create_default_context()
            conn = _PinnedHTTPSConnection(host, port, timeout=timeout, context=ctx)
            conn.allow_loopback = allow_loopback  # type: ignore[attr-defined]
            conn.allow_private = allow_private  # type: ignore[attr-defined]
            conn.resolved_infos = resolved_infos  # type: ignore[attr-defined]
        else:
            conn = _PinnedHTTPConnection(host, port, timeout=timeout)
            conn.allow_loopback = allow_loopback  # type: ignore[attr-defined]
            conn.allow_private = allow_private  # type: ignore[attr-defined]
            conn.resolved_infos = resolved_infos  # type: ignore[attr-defined]
        try:
            conn.request(method, path, body=body, headers={**req_headers, "Host": parts.netloc})
            resp = conn.getresponse()
            status = resp.status
            resp_headers = dict(resp.getheaders())
            if status in (301, 302, 303, 307, 308):
                location = resp.getheader("Location") or ""
                # drain a little to be polite, then close
                with contextlib.suppress(OSError):
                    resp.read(4096)
                conn.close()
                if not location:
                    raise FetchError(f"redirect from {current_url} without Location")
                if redirects >= max_redirects:
                    raise FetchError(f"too many redirects fetching {url}")
                next_url = urllib.parse.urljoin(current_url, location)
                history.append(current_url)
                current_url = next_url
                redirects += 1
                if status == 303:
                    method = "GET"
                    body = None
                continue
            raw = resp.read(max_bytes + 1)
            ctype = resp.getheader("Content-Type") or ""
        except (UnsafeURLError, FetchError):
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            raise FetchError(f"fetch failed for {current_url}: {exc}") from exc
        finally:
            with contextlib.suppress(OSError):
                conn.close()
        if len(raw) > max_bytes:
            raise ContentTooLarge(f"response larger than {max_bytes} bytes")
        decoded = _decode_body(raw, resp_headers, max_bytes)
        if len(decoded) > max_bytes:
            raise ContentTooLarge(f"decompressed response larger than {max_bytes} bytes")
        return FetchResult(
            url=current_url,
            status=status,
            headers=resp_headers,
            body=decoded,
            content_type=ctype,
            redirect_history=history,
        )


def safe_download_to_file(
    url: str,
    dest_path: str | Path,
    *,
    timeout: float = 60.0,
    max_bytes: int | None = None,
    headers: dict[str, str] | None = None,
    allow_loopback: bool = False,
    allow_private: bool = False,
    max_redirects: int = 0,
) -> dict:
    """Stream ``url`` directly to ``dest_path`` with SSRF validation.

    Response bodies are written in 64 KiB chunks so large audio files are
    never buffered in memory.  Partial files are removed on any failure.
    HTTP error statuses are returned (not raised); transport/policy errors and
    oversized downloads raise.
    """
    if max_bytes is None:
        max_bytes = int(getattr(config, "ABS_AUDIO_HTTP_MAX_MB", 500) or 500) * 1024 * 1024
    max_bytes = int(max_bytes)
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    if headers:
        req_headers.update(headers)

    current_url = url
    history: list[str] = []
    redirects = 0
    while True:
        parts, _ip, resolved_infos = _validate_url(
            current_url,
            allow_loopback=allow_loopback,
            allow_private=allow_private,
        )
        scheme = parts.scheme.lower()
        host = parts.hostname or ""
        port = parts.port or (443 if scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        conn: http.client.HTTPConnection
        if scheme == "https":
            ctx = ssl.create_default_context()
            conn = _PinnedHTTPSConnection(host, port, timeout=timeout, context=ctx)
            conn.allow_loopback = allow_loopback  # type: ignore[attr-defined]
            conn.allow_private = allow_private  # type: ignore[attr-defined]
            conn.resolved_infos = resolved_infos  # type: ignore[attr-defined]
        else:
            conn = _PinnedHTTPConnection(host, port, timeout=timeout)
            conn.allow_loopback = allow_loopback  # type: ignore[attr-defined]
            conn.allow_private = allow_private  # type: ignore[attr-defined]
            conn.resolved_infos = resolved_infos  # type: ignore[attr-defined]
        try:
            try:
                conn.request("GET", path, headers={**req_headers, "Host": parts.netloc})
                resp = conn.getresponse()
                status = resp.status
                resp_headers = dict(resp.getheaders())
                ctype = resp.getheader("Content-Type") or ""
                if status in (301, 302, 303, 307, 308):
                    location = resp.getheader("Location") or ""
                    with contextlib.suppress(OSError):
                        resp.read(4096)
                    if not location:
                        raise FetchError(f"redirect from {current_url} without Location")
                    if redirects >= max_redirects:
                        raise FetchError(f"too many redirects downloading {url}")
                    next_url = urllib.parse.urljoin(current_url, location)
                    history.append(current_url)
                    current_url = next_url
                    redirects += 1
                    continue
                content_length = resp.getheader("Content-Length")
                if content_length:
                    try:
                        declared = int(content_length)
                    except (TypeError, ValueError):
                        declared = 0
                    if declared > max_bytes:
                        raise ContentTooLarge(
                            f"response larger than {max_bytes} bytes"
                        )
                total = 0
                with open(dest, "wb") as fh:
                    while True:
                        chunk = resp.read(64 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise ContentTooLarge(
                                f"response larger than {max_bytes} bytes"
                            )
                        fh.write(chunk)
                return {
                    "url": current_url,
                    "path": str(dest),
                    "status": status,
                    "headers": resp_headers,
                    "content_type": ctype,
                    "bytes_written": total,
                    "bytes": total,
                    "size": total,
                    "redirect_history": history,
                }
            except Exception:
                with contextlib.suppress(OSError):
                    if dest.exists():
                        dest.unlink()
                raise
        except (UnsafeURLError, FetchError):
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            raise FetchError(f"download failed for {current_url}: {exc}") from exc
        finally:
            with contextlib.suppress(OSError):
                conn.close()


# --------------------------------------------------------------------------
# robots.txt
# --------------------------------------------------------------------------


def _robots_pattern_regex(pattern: str) -> re.Pattern[str]:
    anchored_end = pattern.endswith("$")
    body = pattern[:-1] if anchored_end else pattern
    parts = [re.escape(part) for part in body.split("*")]
    regex = "^" + ".*".join(parts) + ("$" if anchored_end else "")
    return re.compile(regex)


class _RobotsPolicy:
    """Small RFC 9309 style robots.txt matcher (longest match wins)."""

    def __init__(self, groups: list[tuple[list[str], list[tuple[str, bool, re.Pattern[str]]]]]):
        self.groups = groups

    @classmethod
    def parse(cls, text: str) -> _RobotsPolicy:
        groups: list[tuple[list[str], list[tuple[str, bool, re.Pattern[str]]]]] = []
        agents: list[str] = []
        rules: list[tuple[str, bool, re.Pattern[str]]] = []

        def flush() -> None:
            nonlocal agents, rules
            if agents:
                groups.append((agents, rules))
            agents, rules = [], []

        for raw_line in text.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, _, value = line.partition(":")
            key = key.strip().lower()
            value = value.strip()
            if key == "user-agent":
                if rules:
                    flush()
                if value:
                    agents.append(value.lower())
            elif key in ("allow", "disallow"):
                if not agents:
                    continue
                if not value:
                    # Empty Disallow means allow-all; empty Allow has no effect.
                    continue
                rules.append((value, key == "allow", _robots_pattern_regex(value)))
        flush()
        return cls(groups)

    def can_fetch(self, user_agent: str, path: str) -> bool:
        ua = (user_agent or "").lower()
        product = ua.split("/", 1)[0]
        specific_rules: list[tuple[str, bool, re.Pattern[str]]] = []
        wildcard_rules: list[tuple[str, bool, re.Pattern[str]]] = []
        for agents, rules in self.groups:
            if any(agent != "*" and (agent in ua or agent == product) for agent in agents):
                specific_rules.extend(rules)
            if "*" in agents:
                wildcard_rules.extend(rules)
        rules = specific_rules if specific_rules else wildcard_rules
        best_len = -1
        best_allow = True
        for pattern, allow, regex in rules:
            if regex.match(path):
                length = len(pattern)
                if length > best_len or (length == best_len and allow):
                    best_len = length
                    best_allow = allow
        return best_allow


class RobotsCache:
    """TTL-cached robots.txt checker using safe_fetch_url for retrieval."""

    def __init__(
        self,
        fetcher=None,
        ttl: float | None = None,
        respect: bool | None = None,
        allow_loopback: bool = False,
        user_agent: str = USER_AGENT,
        max_entries: int = 2000,
    ):
        self.fetcher = fetcher
        self.ttl = float(config.ROBOTS_CACHE_TTL_SECONDS if ttl is None else ttl)
        self.respect = bool(config.RESPECT_ROBOTS_TXT if respect is None else respect)
        self.allow_loopback = allow_loopback
        self.user_agent = user_agent
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, _RobotsPolicy]] = {}
        self._origin_locks: dict[str, threading.Lock] = {}
        self._max_entries = max(1, int(max_entries))

    def _load(self, origin: str) -> _RobotsPolicy | None:
        robots_url = origin.rstrip("/") + "/robots.txt"
        try:
            if self.fetcher is not None:
                result = self.fetcher(robots_url)
                if isinstance(result, tuple):
                    status, body = result
                    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
                elif isinstance(result, FetchResult):
                    status, text = result.status, result.text()
                elif isinstance(result, str):
                    status, text = 200, result
                else:
                    status, text = getattr(result, "status", 200), getattr(result, "text", lambda: str(result))()
            else:
                result = safe_fetch_url(
                    robots_url,
                    timeout=min(float(config.EXTRACT_TIMEOUT_SECONDS), 8.0),
                    max_bytes=512 * 1024,
                    allow_loopback=self.allow_loopback,
                )
                status, text = result.status, result.text()
        except Exception:
            return None
        if status in (404, 410):
            return _RobotsPolicy([])
        if status >= 400:
            return None
        return _RobotsPolicy.parse(text)

    def _evict_stale_locked(self, now: float) -> None:
        if len(self._cache) < self._max_entries:
            return
        stale = [key for key, (expiry, _p) in self._cache.items() if expiry <= now]
        for key in stale:
            self._cache.pop(key, None)
            self._origin_locks.pop(key, None)
        while len(self._cache) >= self._max_entries:
            oldest = min(self._cache, key=lambda k: self._cache[k][0])
            self._cache.pop(oldest, None)
            self._origin_locks.pop(oldest, None)

    def _evict_origin_locks_locked(self) -> None:
        limit = self._max_entries
        if len(self._origin_locks) < limit:
            return
        # Drop locks for origins that never reached the cache (unreachable
        # robots.txt) before evicting cached origins.
        for origin in list(self._origin_locks):
            if len(self._origin_locks) < limit:
                return
            if origin not in self._cache:
                self._origin_locks.pop(origin, None)
        while len(self._origin_locks) >= limit:
            oldest = next(iter(self._origin_locks))
            self._origin_locks.pop(oldest, None)

    def _origin_lock(self, origin: str) -> threading.Lock:
        with self._lock:
            lock = self._origin_locks.get(origin)
            if lock is None:
                self._evict_origin_locks_locked()
                lock = threading.Lock()
                self._origin_locks[origin] = lock
            return lock

    def can_fetch(self, url: str) -> bool:
        if not self.respect:
            return True
        parts = urllib.parse.urlsplit(url)
        if not parts.scheme or not parts.netloc:
            return True
        origin = f"{parts.scheme}://{parts.netloc}"
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(origin)
            if entry and entry[0] > now:
                policy = entry[1]
            else:
                policy = None
        if policy is None:
            # Single-flight per origin: only one thread fetches robots.txt,
            # the rest wait and reuse the freshly cached policy.
            with self._origin_lock(origin):
                with self._lock:
                    entry = self._cache.get(origin)
                    if entry and entry[0] > now:
                        policy = entry[1]
                    else:
                        policy = None
                if policy is None:
                    policy = self._load(origin)
                    if policy is None:
                        # Unreachable robots.txt: do not block on a network blip.
                        return True
                    with self._lock:
                        self._evict_stale_locked(now)
                        self._cache[origin] = (now + self.ttl, policy)
        try:
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            return policy.can_fetch(self.user_agent, path)
        except Exception:
            return True


# --------------------------------------------------------------------------
# HTML sanitisation
# --------------------------------------------------------------------------

_SANITIZE_ALLOWED = {
    "p", "br", "hr", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
    "blockquote", "a", "code", "pre", "strong", "em", "b", "i", "img",
    "figure", "figcaption",
}
_SANITIZE_VOID = {"br", "hr", "img"}
_SANITIZE_DROP_CONTENT = {
    "script", "style", "iframe", "object", "embed", "svg", "math",
    "form", "input", "button", "select", "textarea", "noscript",
    "template", "canvas", "video", "audio",
}
_SANITIZE_DROP_VOID = {"input", "embed", "param", "source", "track", "meta", "link", "base", "area", "col", "wbr"}
_SAFE_SCHEMES = ("http://", "https://")


def _safe_url(value: str | None) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    lower = value.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:", "file:")):
        return ""
    if value.startswith("//") or value.startswith("/\\"):
        return ""
    if lower.startswith(("/", "#")):
        return value
    if lower.startswith(_SAFE_SCHEMES):
        return value
    return ""


class _Sanitizer(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.drop_depth = 0
        self.open_tags: list[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if self.drop_depth:
            if tag in _SANITIZE_DROP_CONTENT and tag not in _SANITIZE_DROP_VOID:
                self.drop_depth += 1
            return
        if tag in _SANITIZE_DROP_CONTENT:
            if tag not in _SANITIZE_DROP_VOID:
                self.drop_depth = 1
            return
        if tag not in _SANITIZE_ALLOWED:
            return
        ad = dict(attrs)
        if tag == "a":
            href = _safe_url(ad.get("href", ""))
            if href:
                self.out.append(f'<a href="{html.escape(href, quote=True)}" rel="noopener noreferrer">')
                self.open_tags.append(tag)
            else:
                self.out.append("<a>")
                self.open_tags.append(tag)
            return
        if tag == "img":
            src = _safe_url(ad.get("src", ""))
            if not src:
                return
            alt = html.escape((ad.get("alt") or "")[:300], quote=True)
            self.out.append(f'<img loading="lazy" src="{html.escape(src, quote=True)}" alt="{alt}">')
            return
        if tag in _SANITIZE_VOID:
            self.out.append(f"<{tag}>")
            return
        self.out.append(f"<{tag}>")
        self.open_tags.append(tag)

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if tag in _SANITIZE_DROP_CONTENT:
            return
        self.handle_starttag(tag, attrs)
        if tag in _SANITIZE_ALLOWED and tag not in _SANITIZE_VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.drop_depth:
            if tag in _SANITIZE_DROP_CONTENT and tag not in _SANITIZE_DROP_VOID:
                self.drop_depth -= 1
            return
        if tag not in _SANITIZE_ALLOWED or tag in _SANITIZE_VOID:
            return
        # close matching open tag (and anything left open inside it)
        if tag in self.open_tags:
            while self.open_tags:
                top = self.open_tags.pop()
                self.out.append(f"</{top}>")
                if top == tag:
                    break

    def handle_data(self, data):
        if self.drop_depth:
            return
        self.out.append(html.escape(data, quote=False))


def sanitize_article_html(raw_html: str) -> str:
    """Return a minimal allow-listed HTML fragment safe for the reader modal."""
    if not raw_html:
        return ""
    parser = _Sanitizer()
    try:
        parser.feed(raw_html)
        parser.close()
    except Exception:
        return ""
    while parser.open_tags:
        parser.out.append(f"</{parser.open_tags.pop()}>")
    return "".join(parser.out)


# --------------------------------------------------------------------------
# Rate limiting & path containment
# --------------------------------------------------------------------------


class TokenBucketRateLimiter:
    """Thread-safe sliding-window limiter: ``limit`` hits per ``window`` sec."""

    def __init__(self, limit: int, window: float = 60.0):
        self.limit = int(limit)
        self.window = float(window)
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < self.window]
            if len(hits) >= self.limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            if len(self._hits) > 5000:
                for stale in [k for k, v in self._hits.items() if not v or now - v[-1] >= self.window]:
                    self._hits.pop(stale, None)
            return True

    def exceeded(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < self.window]
            self._hits[key] = hits
            return len(hits) >= self.limit

    def record(self, key: str) -> bool:
        return self.allow(key)

    def clear(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


def safe_join_under(root_dir: str | Path, target_path: str | Path) -> Path | None:
    """Resolve ``target_path`` and return it only if contained in ``root_dir``.

    Relative targets are joined under the root.  Symlinks and ``..`` escapes
    are resolved before the containment check; anything outside returns None.
    """
    try:
        root = Path(os.path.realpath(os.fspath(root_dir)))
        target = Path(os.fspath(target_path))
        if not target.is_absolute():
            target = root / target
        resolved = Path(os.path.realpath(os.fspath(target)))
        if resolved == root or root in resolved.parents:
            return resolved
    except (OSError, ValueError):
        return None
    return None
