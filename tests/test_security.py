"""Offline unit tests for SSRF guards, safe fetching, robots.txt, HTML
sanitization, rate limiting, and path containment in ``security.py``."""

from __future__ import annotations

import contextlib
import gzip
import http.server
import ipaddress
import socket
import sys
import tempfile
import threading
import unittest
import urllib.parse
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from unittest import mock

import config
import extractor
import podcast_ingest
import security

PUBLIC_IP = "93.184.216.34"


def _addrinfo(*ips: str, port: int = 0) -> list[tuple]:
    infos: list[tuple] = []
    for ip in ips:
        if ":" in ip:
            infos.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0)))
        else:
            infos.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)))
    return infos


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send(
        self, status: int, body: bytes = b"", headers: dict | None = None
    ) -> None:
        self.send_response(status)
        final_headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Content-Length": str(len(body)),
        }
        if headers:
            final_headers.update(headers)
        for key, value in final_headers.items():
            self.send_header(key, value)
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        self.server.hits.append(path)  # type: ignore[attr-defined]

        if path == "/ok":
            self._send(200, b"hello world", {"X-Test": "yes"})
        elif path == "/status/404":
            self._send(404, b"missing")
        elif path == "/status/403":
            self._send(403, b"forbidden")
        elif path == "/status/500":
            self._send(500, b"boom")
        elif path == "/large":
            size = int(query.get("n", ["4096"])[0])
            self._send(200, b"x" * size)
        elif path == "/gzip":
            compressed = gzip.compress(b"hello gzip decoded")
            self._send(
                200,
                compressed,
                {"Content-Encoding": "gzip", "Content-Type": "text/plain"},
            )
        elif path == "/gzip-large":
            compressed = gzip.compress(b"A" * 4096)
            self._send(200, compressed, {"Content-Encoding": "gzip"})
        elif path == "/deflate":
            compressed = zlib.compress(b"hello deflate decoded")
            self._send(200, compressed, {"Content-Encoding": "deflate"})
        elif path == "/redirect-start":
            self._send(301, b"", {"Location": "/redirect-end"})
        elif path == "/redirect-end":
            self._send(200, b"redirected")
        elif path == "/redirect-loop":
            self._send(302, b"", {"Location": "/redirect-loop"})
        elif path == "/redirect-loopback":
            port = getattr(self.server, "port", 0)
            self._send(302, b"", {"Location": f"http://127.0.0.1:{port}/ok"})
        elif path == "/redirect-private":
            self._send(302, b"", {"Location": "http://10.0.0.1/private"})
        elif path == "/redirect-file":
            self._send(302, b"", {"Location": "file:///etc/passwd"})
        else:
            self._send(404, b"not found")


class _ServedTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.daemon_threads = True
        cls.server.hits = []  # type: ignore[attr-defined]
        cls.port = cls.server.server_address[1]
        cls.server.port = cls.port  # type: ignore[attr-defined]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        self.server.hits.clear()  # type: ignore[attr-defined]

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


class ValidatePublicUrlTest(unittest.TestCase):
    def test_blocks_non_http_schemes_and_credentials(self):
        bad_urls = [
            "file:///etc/passwd",
            "gopher://example.com/",
            "ftp://example.com/file",
            "javascript:alert(1)",
            "http://user:pass@93.184.216.34/",
            "http://user@93.184.216.34/",
            "https://:pass@93.184.216.34/",
        ]
        for url in bad_urls:
            with self.subTest(url=url), self.assertRaises(security.UnsafeURLError):
                security.validate_public_url(url)

    def test_blocks_private_reserved_and_special_literal_addresses(self):
        unspecified = ".".join(str(0) for _ in range(4))
        bad_hosts = [
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "172.31.255.255",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            unspecified,
            "224.0.0.1",
            "240.0.0.1",
            "255.255.255.255",
            "198.18.0.1",
            "::1",
            "fc00::1",
            "fe80::1",
            "ff02::1",
            "::ffff:127.0.0.1",
        ]
        for host in bad_hosts:
            display = f"[{host}]" if ":" in host else host
            url = f"http://{display}/path"
            with self.subTest(host=host), self.assertRaises(security.UnsafeURLError):
                security.validate_public_url(url)

    def test_reserved_addresses_rejected_even_when_private_allowed(self):
        for host in ("240.0.0.1", "255.255.255.255"):
            with self.subTest(host=host):
                ip = ipaddress.ip_address(host)
                self.assertFalse(security._ip_is_public(ip, allow_private=True))
                with self.assertRaises(security.UnsafeURLError):
                    security.validate_public_url(
                        f"http://{host}/", allow_private=True, resolve_dns=False
                    )
        self.assertTrue(
            security._ip_is_public(
                ipaddress.ip_address("192.168.1.10"), allow_private=True
            )
        )

    def test_loopback_allowed_only_when_explicitly_requested(self):
        for url, expected_ip in (
            ("http://127.0.0.1:8080/x", "127.0.0.1"),
            ("http://localhost:8080/x", "127.0.0.1"),
            ("http://[::1]:8080/x", "::1"),
        ):
            with self.subTest(url=url):
                with mock.patch.object(
                    security.socket,
                    "getaddrinfo",
                    return_value=_addrinfo(expected_ip),
                ) as getaddrinfo:
                    parts, ip = security.validate_public_url(url, allow_loopback=True)
                self.assertEqual(ip, expected_ip)
                self.assertEqual(parts.path, "/x")
                if "localhost" in url:
                    getaddrinfo.assert_called_once()
        # Even with loopback allowed, private non-loopback ranges stay blocked.
        with self.assertRaises(security.UnsafeURLError):
            security.validate_public_url("http://10.0.0.1/", allow_loopback=True)

    def test_global_public_literal_and_mocked_dns_pass(self):
        parts, ip = security.validate_public_url("https://93.184.216.34/story?id=1")
        self.assertEqual(parts.scheme, "https")
        self.assertEqual(parts.hostname, "93.184.216.34")
        self.assertEqual(parts.path, "/story")
        self.assertEqual(ip, PUBLIC_IP)

        with mock.patch.object(
            security.socket,
            "getaddrinfo",
            return_value=_addrinfo(PUBLIC_IP),
        ) as getaddrinfo:
            parts, ip = security.validate_public_url("https://example.com/a")
        self.assertEqual(parts.hostname, "example.com")
        self.assertEqual(ip, PUBLIC_IP)
        getaddrinfo.assert_called_once_with(
            "example.com", None, type=socket.SOCK_STREAM
        )

    def test_mixed_private_dns_answer_is_rejected(self):
        for answers in (
            _addrinfo(PUBLIC_IP, "127.0.0.1"),
            _addrinfo("127.0.0.1", PUBLIC_IP),
            _addrinfo(PUBLIC_IP, "10.0.0.5"),
            _addrinfo("::1"),
        ):
            with (
                self.subTest(answers=answers),
                mock.patch.object(security.socket, "getaddrinfo", return_value=answers),
                self.assertRaises(security.UnsafeURLError),
            ):
                security.validate_public_url("https://rebind.example/")

    def test_dns_failures_raise_fetch_error(self):
        with (
            mock.patch.object(
                security.socket,
                "getaddrinfo",
                side_effect=socket.gaierror("no such host"),
            ),
            self.assertRaises(security.FetchError),
        ):
            security.validate_public_url("https://missing.example/")

        with (
            mock.patch.object(security.socket, "getaddrinfo", return_value=[]),
            self.assertRaises(security.FetchError),
        ):
            security.validate_public_url("https://empty.example/")

    def test_invalid_urls_rejected(self):
        bad_urls = [
            None,
            "",
            "   ",
            "http://",
            "http:///path",
            "http://93.184.216.34:99999/",
            "http://93.184.216.34:notaport/",
            "http://[::1/",
        ]
        for url in bad_urls:
            with self.subTest(url=url), self.assertRaises(security.UnsafeURLError):
                security.validate_public_url(url)  # type: ignore[arg-type]


class SafeFetchUrlTest(_ServedTestCase):
    def test_statuses_headers_body_and_text(self):
        result = security.safe_fetch_url(
            self.url("/ok"), allow_loopback=True, timeout=2, max_bytes=1024
        )
        self.assertEqual(result.url, self.url("/ok"))
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body, b"hello world")
        self.assertEqual(result.text(), "hello world")
        self.assertIn("text/plain", result.content_type)
        self.assertEqual(result.header("x-test"), "yes")
        self.assertEqual(result.header("X-TEST"), "yes")
        self.assertEqual(result.header("missing", "fallback"), "fallback")
        self.assertEqual(result.redirect_history, [])

        for path, status, body in (
            ("/status/404", 404, b"missing"),
            ("/status/403", 403, b"forbidden"),
            ("/status/500", 500, b"boom"),
        ):
            with self.subTest(path=path):
                res = security.safe_fetch_url(
                    self.url(path), allow_loopback=True, timeout=2, max_bytes=1024
                )
                self.assertEqual(res.status, status)
                self.assertEqual(res.body, body)

    def test_byte_cap_plain_and_gzip(self):
        # Exactly at the cap is accepted.
        res = security.safe_fetch_url(
            self.url("/large?n=1024"),
            allow_loopback=True,
            timeout=2,
            max_bytes=1024,
        )
        self.assertEqual(len(res.body), 1024)

        with self.assertRaises(security.ContentTooLarge):
            security.safe_fetch_url(
                self.url("/large?n=1025"),
                allow_loopback=True,
                timeout=2,
                max_bytes=1024,
            )

        # Compressed payload is tiny but expands beyond the cap.
        with self.assertRaises(security.ContentTooLarge):
            security.safe_fetch_url(
                self.url("/gzip-large"),
                allow_loopback=True,
                timeout=2,
                max_bytes=512,
            )

    def test_gzip_and_deflate_decode(self):
        gz = security.safe_fetch_url(
            self.url("/gzip"), allow_loopback=True, timeout=2, max_bytes=1024
        )
        self.assertEqual(gz.body, b"hello gzip decoded")
        self.assertEqual(gz.text(), "hello gzip decoded")

        df = security.safe_fetch_url(
            self.url("/deflate"), allow_loopback=True, timeout=2, max_bytes=1024
        )
        self.assertEqual(df.body, b"hello deflate decoded")

    def test_redirect_followed_with_history(self):
        start = self.url("/redirect-start")
        res = security.safe_fetch_url(
            start, allow_loopback=True, timeout=2, max_bytes=1024
        )
        self.assertEqual(res.status, 200)
        self.assertEqual(res.body, b"redirected")
        self.assertEqual(res.url, self.url("/redirect-end"))
        self.assertEqual(res.redirect_history, [start])

    def test_redirect_loop_hits_max_redirects(self):
        with self.assertRaises(security.FetchError) as ctx:
            security.safe_fetch_url(
                self.url("/redirect-loop"),
                allow_loopback=True,
                timeout=2,
                max_bytes=1024,
                max_redirects=2,
            )
        self.assertIn("too many redirects", str(ctx.exception))
        self.assertEqual(self.server.hits.count("/redirect-loop"), 3)  # type: ignore[attr-defined]

    def test_redirect_to_private_or_unsupported_scheme_blocked(self):
        # From a loopback-allowed server, a redirect to a private range or a
        # file:// URL is rejected on the hop before any connection is made.
        for path in ("/redirect-private", "/redirect-file"):
            with self.subTest(path=path):
                self.server.hits.clear()  # type: ignore[attr-defined]
                with self.assertRaises(security.UnsafeURLError):
                    security.safe_fetch_url(
                        self.url(path), allow_loopback=True, timeout=2, max_bytes=1024
                    )
                self.assertEqual(self.server.hits, [path])  # type: ignore[attr-defined]

    def test_redirect_to_loopback_blocked_when_allow_loopback_false(self):
        # Start from a literal public IP (validated without DNS), but map its
        # TCP connection to the local test server.  The redirect targets
        # 127.0.0.1 and must be rejected because allow_loopback is False.
        port = self.port

        def fake_connect(conn):
            sock = socket.create_connection(
                ("127.0.0.1", port), timeout=float(conn.timeout or 2.0)
            )
            conn.sock = sock

        public_url = f"http://{PUBLIC_IP}:{port}/redirect-loopback"
        with (
            mock.patch.object(security._PinnedHTTPConnection, "connect", fake_connect),
            self.assertRaises(security.UnsafeURLError),
        ):
            security.safe_fetch_url(
                public_url,
                allow_loopback=False,
                timeout=2,
                max_bytes=1024,
            )
        self.assertEqual(self.server.hits, ["/redirect-loopback"])  # type: ignore[attr-defined]

    def test_validate_redirect_host_runs_each_hop(self):
        seen: list[str] = []

        def deny_after_start(url: str) -> bool:
            seen.append(url)
            return url.endswith("/redirect-start")

        with self.assertRaises(security.UnsafeURLError):
            security.safe_fetch_url(
                self.url("/redirect-start"),
                allow_loopback=True,
                timeout=2,
                max_bytes=1024,
                validate_redirect_host=deny_after_start,
            )
        self.assertGreaterEqual(len(seen), 2)
        self.assertTrue(seen[0].endswith("/redirect-start"))
        self.assertTrue(any(u.endswith("/redirect-end") for u in seen))
        self.assertEqual(self.server.hits, ["/redirect-start"])  # type: ignore[attr-defined]

        allowed_seen: list[str] = []
        res = security.safe_fetch_url(
            self.url("/redirect-start"),
            allow_loopback=True,
            timeout=2,
            max_bytes=1024,
            validate_redirect_host=lambda u: allowed_seen.append(u) or True,
        )
        self.assertEqual(res.status, 200)
        self.assertEqual(res.body, b"redirected")
        self.assertTrue(any(u.endswith("/redirect-start") for u in allowed_seen))
        self.assertTrue(any(u.endswith("/redirect-end") for u in allowed_seen))

    def test_loopback_blocked_by_default_with_no_env_override(self):
        with (
            mock.patch.dict(
                "os.environ",
                {
                    "ALLOW_LOOPBACK": "true",
                    "MARROW_ALLOW_LOOPBACK": "true",
                    "SAFE_FETCH_ALLOW_LOOPBACK": "true",
                },
            ),
            self.assertRaises(security.UnsafeURLError),
        ):
            security.safe_fetch_url(self.url("/ok"), timeout=2, max_bytes=1024)
        self.assertEqual(self.server.hits, [])  # type: ignore[attr-defined]

    def test_dns_validation_precedes_connect(self):
        with (
            mock.patch.object(
                security.socket,
                "getaddrinfo",
                return_value=_addrinfo(PUBLIC_IP, "127.0.0.1"),
            ),
            self.assertRaises(security.UnsafeURLError),
        ):
            security.safe_fetch_url("http://rebind.example/", timeout=2, max_bytes=1024)

    def test_pinned_connect_uses_checked_public_address(self):
        fake_sock = mock.Mock()
        with (
            mock.patch.object(
                security.socket,
                "getaddrinfo",
                return_value=_addrinfo(PUBLIC_IP, port=80),
            ) as getaddrinfo,
            mock.patch.object(
                security.socket, "socket", return_value=fake_sock
            ) as socket_cls,
        ):
            sock = security._connect_pinned("host.example", 80, 5.0, False)
        self.assertIs(sock, fake_sock)
        fake_sock.settimeout.assert_called_once_with(5.0)
        fake_sock.connect.assert_called_once_with((PUBLIC_IP, 80))
        getaddrinfo.assert_called_once_with("host.example", 80, type=socket.SOCK_STREAM)
        socket_cls.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, 6)

    def test_pinned_connect_rejects_mixed_answer_before_socket_creation(self):
        with (
            mock.patch.object(
                security.socket,
                "getaddrinfo",
                return_value=_addrinfo(PUBLIC_IP, "10.0.0.1", port=443),
            ),
            mock.patch.object(security.socket, "socket") as socket_cls,
            self.assertRaises(security.UnsafeURLError),
        ):
            security._connect_pinned("host.example", 443, 5.0, False)
        socket_cls.assert_not_called()

    def test_pinned_connect_does_not_relookup_name(self):
        fake_sock = mock.Mock()
        with (
            mock.patch.object(
                security.socket,
                "getaddrinfo",
                side_effect=[
                    _addrinfo(PUBLIC_IP, port=80),
                    _addrinfo("127.0.0.1", port=80),
                ],
            ) as getaddrinfo,
            mock.patch.object(security.socket, "socket", return_value=fake_sock),
        ):
            security._connect_pinned("rebind.example", 80, 5.0, False)
        self.assertEqual(getaddrinfo.call_count, 1)
        fake_sock.connect.assert_called_once_with((PUBLIC_IP, 80))


class SafeDownloadToFileTest(_ServedTestCase):
    def test_streams_to_disk_and_reports_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "nested" / "audio.bin"
            result = security.safe_download_to_file(
                self.url("/ok"),
                dest,
                allow_loopback=True,
                timeout=2,
                max_bytes=1024,
            )
            self.assertEqual(result["status"], 200)
            self.assertEqual(result["bytes_written"], len(b"hello world"))
            self.assertEqual(result["path"], str(dest))
            self.assertEqual(dest.read_bytes(), b"hello world")

    def test_oversized_download_raises_and_removes_partial_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "too-big.bin"
            with self.assertRaises(security.ContentTooLarge):
                security.safe_download_to_file(
                    self.url("/large?n=4096"),
                    dest,
                    allow_loopback=True,
                    timeout=2,
                    max_bytes=1024,
                )
            self.assertFalse(dest.exists())

    def test_redirect_default_zero_and_ssrf_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "redirect.bin"
            with self.assertRaises(security.FetchError):
                security.safe_download_to_file(
                    self.url("/redirect-start"),
                    dest,
                    allow_loopback=True,
                    timeout=2,
                    max_bytes=1024,
                )
            self.assertFalse(dest.exists())
            with self.assertRaises(security.UnsafeURLError):
                security.safe_download_to_file(
                    "file:///etc/passwd",
                    dest,
                    allow_private=True,
                )
            with self.assertRaises(security.UnsafeURLError):
                security.safe_download_to_file(
                    "http://169.254.169.254/latest/meta-data",
                    dest,
                    allow_private=True,
                )


class RobotsCacheTest(unittest.TestCase):
    ROBOTS = "User-agent: *\nDisallow: /private\nAllow: /private/public\n"

    def test_disallow_and_allow_rules(self):
        calls: list[str] = []

        def fetcher(url: str) -> security.FetchResult:
            calls.append(url)
            return security.FetchResult(
                url=url,
                status=200,
                headers={"Content-Type": "text/plain"},
                body=self.ROBOTS.encode("utf-8"),
                content_type="text/plain",
            )

        robots = security.RobotsCache(fetcher=fetcher, ttl=100, respect=True)
        self.assertFalse(robots.can_fetch("https://example.com/private"))
        self.assertTrue(robots.can_fetch("https://example.com/private/public"))
        self.assertTrue(robots.can_fetch("https://example.com/public"))
        self.assertEqual(calls, ["https://example.com/robots.txt"])

    def test_404_and_410_allow_all(self):
        for status in (404, 410):
            with self.subTest(status=status):
                calls: list[str] = []

                def fetcher(
                    url: str, _status=status, _calls: list[str] = calls
                ) -> tuple:
                    _calls.append(url)
                    return (_status, b"not found")

                robots = security.RobotsCache(fetcher=fetcher, ttl=100)
                self.assertTrue(robots.can_fetch("https://example.com/anything"))
                self.assertTrue(robots.can_fetch("https://example.com/private"))
                self.assertEqual(len(calls), 1)

    def test_fetch_failure_and_server_error_allow(self):
        def raising_fetcher(_url: str):
            raise OSError("network down")

        robots = security.RobotsCache(fetcher=raising_fetcher, ttl=100)
        self.assertTrue(robots.can_fetch("https://example.com/private"))

        robots_error = security.RobotsCache(
            fetcher=lambda _url: (503, "unavailable"), ttl=100
        )
        self.assertTrue(robots_error.can_fetch("https://example.com/private"))

    def test_ttl_caching_no_refetch_and_expiry(self):
        calls: list[str] = []

        def fetcher(url: str) -> str:
            calls.append(url)
            return self.ROBOTS

        fake_time = mock.Mock()
        fake_time.monotonic.side_effect = [1000.0, 1001.0, 1101.0]
        robots = security.RobotsCache(fetcher=fetcher, ttl=100)
        with mock.patch.object(security, "time", fake_time):
            self.assertFalse(robots.can_fetch("https://example.com/private"))
            self.assertFalse(robots.can_fetch("https://example.com/private"))
            self.assertEqual(len(calls), 1)
            # 101 seconds after the first fetch, the cached entry expires.
            self.assertFalse(robots.can_fetch("https://example.com/private"))
        self.assertEqual(len(calls), 2)

    def test_cache_is_per_origin(self):
        calls: list[str] = []

        def fetcher(url: str) -> str:
            calls.append(url)
            return self.ROBOTS

        robots = security.RobotsCache(fetcher=fetcher, ttl=100)
        self.assertFalse(robots.can_fetch("https://a.example/private"))
        self.assertFalse(robots.can_fetch("https://a.example/private"))
        self.assertFalse(robots.can_fetch("https://b.example/private"))
        self.assertEqual(
            calls,
            ["https://a.example/robots.txt", "https://b.example/robots.txt"],
        )

    def test_respect_false_bypasses_fetcher(self):
        fetcher = mock.Mock(side_effect=AssertionError("must not fetch"))
        robots = security.RobotsCache(fetcher=fetcher, ttl=100, respect=False)
        self.assertTrue(robots.can_fetch("https://example.com/private"))
        fetcher.assert_not_called()

    def test_fetcher_return_variants(self):
        body = self.ROBOTS.encode("utf-8")
        variants = {
            "string": self.ROBOTS,
            "tuple-bytes": (200, body),
            "tuple-str": (200, self.ROBOTS),
            "fetch-result": security.FetchResult(
                url="https://example.com/robots.txt",
                status=200,
                body=body,
                content_type="text/plain",
            ),
        }
        for name, payload in variants.items():
            with self.subTest(variant=name):
                robots = security.RobotsCache(
                    fetcher=lambda _url, _payload=payload: _payload,
                    ttl=100,
                )
                self.assertFalse(robots.can_fetch("https://example.com/private"))
                self.assertTrue(robots.can_fetch("https://example.com/private/public"))


class SanitizeHtmlTest(unittest.TestCase):
    def test_strips_active_content_and_event_attributes(self):
        raw = (
            "<p onclick='evil()' style='color:red' class='x'>Safe text</p>"
            "<script>alert('xss')</script>"
            "<style>body { color: red; }</style>"
            "<iframe src='https://evil.example/frame'>iframe fallback</iframe>"
            "<object data='https://evil.example/x'>object text</object>"
            "<svg><script>alert(2)</script></svg>"
            "<img src='https://cdn.example/img.png' onerror='evil()' alt='A'>"
            "<p>After active content</p>"
        )
        out = security.sanitize_article_html(raw)
        self.assertIn("<p>Safe text</p>", out)
        self.assertIn("<p>After active content</p>", out)
        for forbidden in (
            "<script",
            "alert('xss')",
            "alert(2)",
            "<style",
            "color: red",
            "<iframe",
            "iframe fallback",
            "<object",
            "object text",
            "<svg",
            "onclick",
            "onerror",
            "style=",
            "class=",
        ):
            self.assertNotIn(forbidden, out)
        self.assertIn("<img ", out)
        self.assertIn('src="https://cdn.example/img.png"', out)
        self.assertIn('alt="A"', out)
        self.assertIn('loading="lazy"', out)

    def test_url_schemes_are_filtered(self):
        raw = (
            "<p>"
            "<a href='javascript:alert(1)'>bad js</a>"
            "<a href='JaVaScRiPt:alert(2)'>bad case js</a>"
            "<a href='data:text/html,<script>x</script>'>bad data</a>"
            "<a href='vbscript:msgbox(1)'>bad vb</a>"
            "<a href='file:///etc/passwd'>bad file</a>"
            "<a href='https://example.com/a?x=1&amp;y=2' target='_blank'>good</a>"
            "<a href='/relative/path#frag'>relative</a>"
            "</p>"
            "<img src='javascript:alert(1)' alt='bad'>"
            "<img src='data:image/gif;base64,R0lGODlhAQABAAAAACw=' alt='bad data'>"
            "<img src='https://cdn.example/pic.png' alt='P&amp;Q'>"
            "<img src='/local.png' alt='local'>"
        )
        out = security.sanitize_article_html(raw)
        for forbidden in (
            "javascript:",
            "JaVaScRiPt:",
            "data:text/html",
            "data:image",
            "vbscript:",
            "file:///etc/passwd",
            "target=",
            "_blank",
        ):
            self.assertNotIn(forbidden, out)
        self.assertIn(
            '<a href="https://example.com/a?x=1&amp;y=2" '
            'rel="noopener noreferrer">good</a>',
            out,
        )
        self.assertIn('<a href="/relative/path#frag" rel="noopener noreferrer">', out)
        self.assertIn('src="https://cdn.example/pic.png"', out)
        self.assertIn('alt="P&amp;Q"', out)
        self.assertIn('src="/local.png"', out)
        # Unsafe images are dropped entirely rather than emitting a bare tag.
        self.assertEqual(out.count("<img "), 2)

    def test_keeps_semantic_tags_and_escapes_text(self):
        raw = (
            "<h1>Page title</h1>"
            "<h2>Heading</h2>"
            "<h3>Sub</h3>"
            "<ul><li>One</li><li>Two</li></ul>"
            "<ol><li>First</li></ol>"
            "<blockquote><p>Quote</p></blockquote>"
            "<pre><code>x &lt; y</code></pre>"
            "<div>plain <strong>bold</strong> &amp; <em>em</em></div>"
            "<p>Tom &amp; Jerry &lt; 3 &gt; 2</p>"
        )
        out = security.sanitize_article_html(raw)
        for tag in (
            "<h2>",
            "<h3>",
            "<ul>",
            "<li>",
            "<ol>",
            "<blockquote>",
            "<pre>",
            "<code>",
            "<strong>",
            "<em>",
            "<p>",
        ):
            self.assertIn(tag, out)
        self.assertIn("Page title", out)
        self.assertNotIn("<h1", out)
        self.assertNotIn("<div", out)
        self.assertIn("plain <strong>bold</strong> &amp; <em>em</em>", out)
        self.assertIn("Tom &amp; Jerry &lt; 3 &gt; 2", out)

    def test_strips_forms_and_closes_unclosed_tags(self):
        raw = (
            "<p><strong>bold"
            "<form action='/post'><input name='x'><select><option>One</option></select>"
            "<textarea>text</textarea><button>Go</button></form>"
        )
        out = security.sanitize_article_html(raw)
        for forbidden in (
            "<form",
            "<input",
            "<select",
            "<textarea",
            "<button",
            "action=",
            "Go",
        ):
            self.assertNotIn(forbidden, out)
        self.assertIn("<p><strong>bold", out)
        self.assertTrue(out.endswith("</strong></p>"), out)

    def test_content_after_form_with_void_input_is_preserved(self):
        raw = "<p>before</p><form><input name='x'></form><p>after</p>"
        out = security.sanitize_article_html(raw)
        self.assertIn("<p>before</p>", out)
        self.assertIn("<p>after</p>", out)

    def test_empty_input(self):
        self.assertEqual(security.sanitize_article_html(""), "")
        self.assertEqual(security.sanitize_article_html(None), "")  # type: ignore[arg-type]


class TokenBucketRateLimiterTest(unittest.TestCase):
    def test_limits_per_key_and_window(self):
        limiter = security.TokenBucketRateLimiter(limit=3, window=10.0)
        fake_time = mock.Mock()
        fake_time.time.side_effect = [1000.0, 1000.0, 1000.0, 1000.0, 1000.0]
        with mock.patch.object(security, "time", fake_time):
            self.assertTrue(limiter.allow("alice"))
            self.assertTrue(limiter.allow("alice"))
            self.assertTrue(limiter.allow("alice"))
            self.assertFalse(limiter.allow("alice"))
            self.assertTrue(limiter.allow("bob"))

        fake_time.time.side_effect = [1009.9, 1010.0, 1010.0, 1010.0, 1010.0]
        with mock.patch.object(security, "time", fake_time):
            self.assertFalse(limiter.allow("alice"))
            self.assertTrue(limiter.allow("alice"))
            self.assertTrue(limiter.allow("alice"))
            self.assertTrue(limiter.allow("alice"))
            self.assertFalse(limiter.allow("alice"))

    def test_sliding_window_and_reset(self):
        limiter = security.TokenBucketRateLimiter(limit=2, window=10.0)
        fake_time = mock.Mock()
        fake_time.time.side_effect = [0.0, 5.0, 10.0, 10.0]
        with mock.patch.object(security, "time", fake_time):
            self.assertTrue(limiter.allow("k"))
            self.assertTrue(limiter.allow("k"))
            # The hit at t=0 aged out, the hit at t=5 is still in window.
            self.assertTrue(limiter.allow("k"))
            self.assertFalse(limiter.allow("k"))
        limiter.reset()
        fake_time.time.side_effect = [10.0]
        with mock.patch.object(security, "time", fake_time):
            self.assertTrue(limiter.allow("k"))

        zero = security.TokenBucketRateLimiter(limit=0, window=10.0)
        self.assertFalse(zero.allow("k"))


class SafeJoinUnderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dailymarrow-path-test-")
        self.base = Path(self._tmp.name)
        self.root = self.base / "root"
        self.root.mkdir()
        (self.root / "sub").mkdir()
        self.inside = self.root / "sub" / "audio.mp3"
        self.inside.write_bytes(b"audio")
        self.outside = self.base / "outside"
        self.outside.mkdir()
        self.outside_file = self.outside / "secret.txt"
        self.outside_file.write_text("secret", encoding="utf-8")
        self.sibling = self.base / "root_sibling"
        self.sibling.mkdir()
        (self.sibling / "file.txt").write_text("sibling", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_accepts_inside_relative_and_absolute_paths(self):
        relative = security.safe_join_under(self.root, "sub/audio.mp3")
        self.assertEqual(relative, self.inside.resolve())
        absolute = security.safe_join_under(self.root, self.inside)
        self.assertEqual(absolute, self.inside.resolve())
        nested_new = security.safe_join_under(self.root, "new/dir/file.txt")
        self.assertEqual(nested_new, (self.root / "new" / "dir" / "file.txt").resolve())
        self.assertEqual(
            security.safe_join_under(self.root, self.root), self.root.resolve()
        )

    def test_rejects_traversal_outside_and_sibling_prefix(self):
        targets = [
            "../outside/secret.txt",
            "sub/../../outside/secret.txt",
            str(self.outside_file),
            str(self.sibling / "file.txt"),
            "sub/../../../root_sibling/file.txt",
        ]
        for target in targets:
            with self.subTest(target=target):
                self.assertIsNone(security.safe_join_under(self.root, target))

    def test_rejects_symlink_escape_and_accepts_inside_symlink(self):
        escape_file = self.root / "escape-file"
        escape_file.symlink_to(self.outside_file)
        escape_dir = self.root / "escape-dir"
        escape_dir.symlink_to(self.outside)
        inside_link = self.root / "inside-link"
        inside_link.symlink_to(self.inside)

        self.assertIsNone(security.safe_join_under(self.root, "escape-file"))
        self.assertIsNone(security.safe_join_under(self.root, "escape-dir/secret.txt"))
        self.assertIsNone(security.safe_join_under(self.root, escape_dir))
        self.assertEqual(
            security.safe_join_under(self.root, "inside-link"),
            self.inside.resolve(),
        )


class AbsSecurityTests(unittest.TestCase):
    def test_abs_client_blocks_metadata_link_local_and_bad_urls(self):
        for base in (
            "http://169.254.169.254",
            "http://[fe80::1]",
            "http://0.0.0.0",
            "http://224.0.0.1",
            "file:///etc/passwd",
            "http://user:pass@127.0.0.1:8080",
        ):
            with self.subTest(base=base), mock.patch.object(
                config, "ABS_ALLOW_PRIVATE_NETWORK", True
            ):
                client = podcast_ingest.AudiobookshelfClient(
                    base, "secret-token", timeout=1
                )
                with self.assertRaises(podcast_ingest.AudiobookshelfError):
                    client.list_podcast_libraries()

    def test_abs_private_network_flag_controls_lan_and_loopback(self):
        result = security.FetchResult(
            url="http://192.168.1.10:8080/api/libraries",
            status=200,
            body=b'{"libraries": []}',
        )
        with mock.patch.object(
            podcast_ingest.security, "safe_fetch_url", return_value=result
        ) as fetch:
            with mock.patch.object(config, "ABS_ALLOW_PRIVATE_NETWORK", True):
                client = podcast_ingest.AudiobookshelfClient(
                    "http://192.168.1.10:8080", "tok"
                )
                self.assertEqual(client.list_podcast_libraries(), [])
                self.assertTrue(fetch.call_args.kwargs["allow_private"])
            with mock.patch.object(config, "ABS_ALLOW_PRIVATE_NETWORK", False):
                client = podcast_ingest.AudiobookshelfClient(
                    "http://192.168.1.10:8080", "tok"
                )
                self.assertEqual(client.list_podcast_libraries(), [])
                self.assertFalse(fetch.call_args.kwargs["allow_private"])

        parts, ip = security.validate_public_url(
            "http://192.168.1.10/", allow_private=True
        )
        self.assertEqual(parts.hostname, "192.168.1.10")
        self.assertEqual(ip, "192.168.1.10")
        with self.assertRaises(security.UnsafeURLError):
            security.validate_public_url("http://192.168.1.10/", allow_private=False)
        with self.assertRaises(security.UnsafeURLError):
            security.validate_public_url(
                "http://127.0.0.1/", allow_private=False, resolve_dns=False
            )


class SanitizerRegressionTests(unittest.TestCase):
    def test_sanitizer_rejects_protocol_relative_urls(self):
        raw = (
            "<a href='//evil.example/x'>one</a>"
            "<a href='/\\evil.example/y'>two</a>"
            "<img src='//evil.example/pixel.png' alt='x'>"
            "<a href='https://good.example/z'>three</a>"
        )
        out = security.sanitize_article_html(raw)
        self.assertNotIn("//evil", out)
        self.assertNotIn('href="/\\', out)
        self.assertNotIn("<img", out)
        self.assertIn('href="https://good.example/z"', out)

    def test_paywall_marker_ignores_script_and_style_text(self):
        raw = (
            "<style>.subscribe-to-continue { color: red; }</style>"
            "<script>var msg = 'subscribe to continue';</script>"
            "<p>A normal article body.</p>"
        )
        self.assertFalse(extractor._has_paywall_marker(raw))
        self.assertTrue(
            extractor._has_paywall_marker(
                "<div class='paywall'>Subscribe to continue</div>"
            )
        )


if __name__ == "__main__":
    unittest.main()
