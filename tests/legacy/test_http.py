# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportArgumentType=false, reportOptionalCall=false, reportAttributeAccessIssue=false
"""The HTTP server end to end: static files, headers, the reader endpoint,
refresh, admin sign-in and settings, and connection handling. Runs a real
server on a random local port; nothing leaves the machine."""

import http.client
import json
import mimetypes
import socket
import threading
import time
import unittest
import urllib.parse
from unittest import mock

import _support as T

s = T.server
H = {"X-Daily-Marrow": "1", "Content-Type": "application/json"}
REAL_LOG = s.Handler.log_message   # ServerTest silences it; AccessLog needs it
LINK = "https://news.example.com/story"
GOOD_READ = {"ok": True, "title": "T", "byline": "", "html": "<p>x</p>", "words": 600}


def setUpModule():
    global SERVER, PORT
    mimetypes.add_type("application/json", ".json")
    SERVER = s.ThreadingServer(("127.0.0.1", 0), s.Handler)
    PORT = SERVER.server_address[1]
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()


def tearDownModule():
    SERVER.shutdown()
    SERVER.server_close()


class ServerTest(unittest.TestCase):
    def setUp(self):
        T.clear_news_dir()
        T.reset_server_state()
        T.write_edition({"generated_human": "today", "sections": [
            {"id": "w", "title": "W", "kind": "news", "items": [{"title": "t", "link": LINK}]}]})
        self.cookie = ""
        # log lines would clutter the test output
        patcher = mock.patch.object(s.Handler, "log_message", lambda *a: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def request(self, path, method="GET", body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
        hdrs = dict(headers or {})
        if self.cookie:
            hdrs["Cookie"] = self.cookie
        if isinstance(body, dict):
            body = json.dumps(body)
        c.request(method, path, body=body, headers=hdrs)
        r = c.getresponse()
        data = r.read()
        c.close()
        cookie = r.headers.get("Set-Cookie")
        if cookie:
            self.cookie = cookie.split(";")[0]
        try:
            payload = json.loads(data)
        except ValueError:
            payload = None
        return r, data, payload

    def raw(self, payload, timeout=10):
        sk = socket.create_connection(("127.0.0.1", PORT), timeout=timeout)
        sk.sendall(payload)
        buf = b""
        while True:
            chunk = sk.recv(65536)
            if not chunk:
                break
            buf += chunk
        sk.close()
        return buf


class StaticFiles(ServerTest):
    def test_pages(self):
        r, data, _ = self.request("/")
        self.assertEqual(r.status, 200)
        self.assertIn(b"Daily Marrow", data)
        r, data, _ = self.request("/settings")
        self.assertEqual(r.status, 200)
        self.assertIn(b"How the edition is made", data)

    def test_security_headers(self):
        r, data, _ = self.request("/")
        csp = r.headers["Content-Security-Policy"]
        self.assertIn("default-src 'self'", csp)
        self.assertIn("'sha256-", csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertNotIn("script-src 'self' 'unsafe-inline'", csp)
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        self.assertEqual(r.headers["Referrer-Policy"], "no-referrer")

    def test_csp_hashes_every_inline_script(self):
        import base64
        import hashlib
        import re
        for path, name in (("/", "index.html"), ("/settings", "settings.html")):
            r, data, _ = self.request(path)
            csp = r.headers["Content-Security-Policy"]
            scripts = re.findall(rb"<script>(.*?)</script>", data, re.S)
            self.assertTrue(scripts, name)
            for body in scripts:
                # what a browser hashes: line endings turned into LF first
                body = body.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
                self.assertIn("'sha256-%s'" % digest, csp, name)

    def test_csp_hash_ignores_windows_line_endings(self):
        # Git for Windows checks files out with CRLF; browsers hash the LF form
        import tempfile
        from pathlib import Path
        script = b"\n  var a = 1;\n  var b = 2;\n"
        with tempfile.TemporaryDirectory() as tmp:
            lf, crlf = Path(tmp) / "lf.html", Path(tmp) / "crlf.html"
            lf.write_bytes(b"<script>" + script + b"</script>")
            crlf.write_bytes(b"<script>" + script.replace(b"\n", b"\r\n") + b"</script>")
            self.assertEqual(s._csp_for(lf, lf.read_bytes()), s._csp_for(crlf, crlf.read_bytes()))

    def test_assets(self):
        r, _, _ = self.request("/fonts/Fraunces.woff2")
        self.assertEqual(r.status, 200)
        self.assertIn("max-age", r.headers["Cache-Control"])
        r, _, _ = self.request("/favicon.svg")
        self.assertEqual(r.status, 200)

    def test_source_and_traversal_not_served(self):
        for path in ("/news_server.py", "/news_fetch.py", "/.git/config", "/Dockerfile",
                     "/fonts/../news_server.py", "/fonts/%2e%2e/news_server.py",
                     "/fonts/..%2fnews_server.py", "/settings.json"):
            r, _, _ = self.request(path)
            self.assertEqual(r.status, 404, path)

    def test_edition(self):
        r, _, payload = self.request("/edition.json")
        self.assertEqual(r.status, 200)
        self.assertEqual(payload["generated_human"], "today")


class Reader(ServerTest):
    def read(self, url=LINK):
        return self.request("/read?url=" + urllib.parse.quote(url, safe=""))

    def test_only_edition_links(self):
        with mock.patch.object(s, "_fetch_article") as fa:
            r, _, payload = self.read("https://elsewhere.example/x")
        self.assertEqual((r.status, payload["reason"]), (403, "not-in-edition"))
        fa.assert_not_called()

    def test_success_cached(self):
        with mock.patch.object(s, "_fetch_article", return_value=GOOD_READ) as fa:
            self.assertEqual(self.read()[0].status, 200)
            self.assertEqual(self.read()[0].status, 200)
        self.assertEqual(fa.call_count, 1)

    def test_failures_not_cached(self):
        answers = [{"ok": False, "reason": "busy"}, {"ok": False, "reason": "fetch-failed"}, GOOD_READ]
        with mock.patch.object(s, "_fetch_article", side_effect=answers) as fa:
            self.assertEqual(self.read()[0].status, 502)
            self.assertEqual(self.read()[0].status, 502)
            self.assertEqual(self.read()[0].status, 200)
        self.assertEqual(fa.call_count, 3)

    def test_gated_cached(self):
        with mock.patch.object(s, "_fetch_article",
                               return_value={"ok": False, "reason": "short-or-gated"}) as fa:
            self.assertEqual(self.read()[0].status, 200)
            self.read()
        self.assertEqual(fa.call_count, 1)

    def test_rate_limited(self):
        with mock.patch.object(s, "RATE_MAX", 2), \
                mock.patch.object(s, "_fetch_article", return_value=GOOD_READ):
            self.read()
            self.read()
            r, _, payload = self.read()
        self.assertEqual((r.status, payload["reason"]), (429, "rate-limited"))


class Refresh(ServerTest):
    def test_cooldown(self):
        script = T.NEWS_DIR / "fake_fetch.py"
        script.write_text("raise SystemExit(0)\n")
        with mock.patch.object(s, "FETCHER", script):
            r, _, first = self.request("/refresh", "POST")
            self.assertTrue(first["started"])
            r, _, second = self.request("/refresh", "POST")
            self.assertFalse(second["started"])
            deadline = time.time() + 15
            while s._refresh_state["running"] and time.time() < deadline:
                time.sleep(0.1)
        self.assertEqual(s._refresh_state["last_rc"], 0)
        r, _, third = self.request("/refresh", "POST")
        self.assertTrue(third["cooldown"])
        self.assertGreater(third["retry_in"], 0)
        _, _, status = self.request("/refresh-status")
        self.assertFalse(status["running"])

    def test_status_names_the_current_edition(self):
        # an open front page compares this with the edition it is showing
        T.write_edition({"generated": "2026-12-01T09:00:00+00:00", "sections": []})
        _, _, status = self.request("/refresh-status")
        self.assertEqual(status["edition"], "2026-12-01T09:00:00+00:00")
        time.sleep(0.05)   # a new mtime, as a fresh print would have
        T.write_edition({"generated": "2026-12-01T10:00:00+00:00", "sections": []})
        _, _, status = self.request("/refresh-status")
        self.assertEqual(status["edition"], "2026-12-01T10:00:00+00:00")


class Admin(ServerTest):
    def setup_password(self, password="correct horse"):
        with mock.patch("builtins.print"):
            s._ensure_setup_code()
        r, _, payload = self.request("/api/settings/login", "POST", {
            "setup_code": s._setup_code["code"], "new_password": password}, H)
        self.assertEqual(r.status, 200, payload)

    def test_locked_by_default(self):
        r, _, payload = self.request("/api/settings")
        self.assertEqual((r.status, payload), (401, {"auth": False, "setup": True}))

    def test_post_needs_custom_header(self):
        r, _, _ = self.request("/api/settings/login", "POST", {"password": "x"},
                               {"Content-Type": "application/json"})
        self.assertEqual(r.status, 403)

    def test_setup_code_required(self):
        with mock.patch("builtins.print"):
            s._ensure_setup_code()
        r, _, _ = self.request("/api/settings/login", "POST",
                               {"setup_code": "0000-0000-0000", "new_password": "long enough"}, H)
        self.assertEqual(r.status, 403)
        r, _, _ = self.request("/api/settings/login", "POST",
                               {"setup_code": s._setup_code["code"], "new_password": "short"}, H)
        self.assertEqual(r.status, 400)

    def test_setup_then_sign_in(self):
        self.setup_password()
        saved = json.loads((T.NEWS_DIR / "settings.json").read_text("utf-8"))
        self.assertNotIn("correct horse", json.dumps(saved))
        self.assertEqual(s._setup_code["code"], "")
        r, _, view = self.request("/api/settings")
        self.assertEqual(r.status, 200)
        self.assertTrue(view["auth"])
        self.assertNotIn("admin", view)

        self.cookie = ""
        r, _, _ = self.request("/api/settings/login", "POST", {"password": "wrong"}, H)
        self.assertEqual(r.status, 403)
        r, _, _ = self.request("/api/settings/login", "POST", {"password": "correct horse"}, H)
        self.assertEqual(r.status, 200)
        flags = r.headers["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, flags)

    def test_old_hash_upgraded_on_sign_in(self):
        old = s._hash_password("correct horse", iters=1000)
        (T.NEWS_DIR / "settings.json").write_text(json.dumps({"admin": old}), "utf-8")
        r, _, _ = self.request("/api/settings/login", "POST", {"password": "correct horse"}, H)
        self.assertEqual(r.status, 200)
        rec = json.loads((T.NEWS_DIR / "settings.json").read_text("utf-8"))["admin"]
        self.assertEqual(rec["iterations"], s.PBKDF2_ITERS)
        self.assertNotEqual(rec["hash"], old["hash"])
        # the upgraded hash still accepts the same password
        self.cookie = ""
        r, _, _ = self.request("/api/settings/login", "POST", {"password": "correct horse"}, H)
        self.assertEqual(r.status, 200)

    def test_wrong_password_does_not_upgrade(self):
        old = s._hash_password("correct horse", iters=1000)
        (T.NEWS_DIR / "settings.json").write_text(json.dumps({"admin": old}), "utf-8")
        self.request("/api/settings/login", "POST", {"password": "wrong"}, H)
        rec = json.loads((T.NEWS_DIR / "settings.json").read_text("utf-8"))["admin"]
        self.assertEqual(rec, old)

    def test_corrupt_settings_are_never_overwritten(self):
        self.setup_password()
        path = T.NEWS_DIR / "settings.json"
        broken = path.read_text("utf-8")[:-20]          # cut short, as a bad hand edit might
        path.write_text(broken, "utf-8")
        # still signed in from before: saving must not replace the file
        r, _, payload = self.request("/api/settings", "POST", {
            "fetch_ttl_seconds": 3600, "refresh_cooldown_seconds": 900, "sections": None}, H)
        self.assertEqual(r.status, 503)
        self.assertIn("cannot be read", payload["error"])
        self.assertEqual(path.read_text("utf-8"), broken)
        # nor does it fall back to first-run setup, or accept a sign-in
        self.assertTrue(s._password_set())
        self.cookie = ""
        r, _, payload = self.request("/api/settings/login", "POST", {"password": "correct horse"}, H)
        self.assertEqual(r.status, 503)
        r, _, _ = self.request("/api/settings/password", "POST",
                               {"current": "correct horse", "new": "another one"}, H)
        self.assertEqual(r.status, 503)
        self.assertEqual(path.read_text("utf-8"), broken)

    def test_view_carries_iso_print_time(self):
        self.setup_password()
        T.write_edition({"generated": "2026-12-01T09:00:00+00:00", "generated_human": "x"})
        _, _, view = self.request("/api/settings")
        self.assertEqual(view["edition_generated_iso"], "2026-12-01T09:00:00+00:00")

    def test_secure_cookie_only_over_https(self):
        self.setup_password()
        self.cookie = ""
        r, _, _ = self.request("/api/settings/login", "POST", {"password": "correct horse"}, H)
        self.assertNotIn("Secure", r.headers["Set-Cookie"])
        # the test client is on loopback, a trusted proxy
        r, _, _ = self.request("/api/settings/login", "POST", {"password": "correct horse"},
                               dict(H, **{"X-Forwarded-Proto": "https"}))
        self.assertIn("; Secure", r.headers["Set-Cookie"])

    def test_forwarded_proto_needs_trusted_proxy(self):
        h = mock.Mock(client_address=("198.51.100.7", 0), headers={"X-Forwarded-Proto": "https"})
        self.assertFalse(s.Handler._via_https(h))
        h.client_address = ("127.0.0.1", 0)
        self.assertTrue(s.Handler._via_https(h))
        h.headers = {"X-Forwarded-Proto": "http"}
        self.assertFalse(s.Handler._via_https(h))

    def test_login_rate_limit(self):
        self.setup_password()
        self.cookie = ""
        for _ in range(s.LOGIN_MAX - 1):  # the setup counted as one attempt
            self.request("/api/settings/login", "POST", {"password": "wrong"}, H)
        r, _, _ = self.request("/api/settings/login", "POST", {"password": "correct horse"}, H)
        self.assertEqual(r.status, 429)

    def test_save_settings(self):
        self.setup_password()
        sections = T.fetcher.sections_to_json(T.fetcher.DEFAULT_SECTIONS)[:2]
        body = {"fetch_ttl_seconds": 1800, "refresh_cooldown_seconds": 600, "sections": sections}
        r, _, view = self.request("/api/settings", "POST", body, H)
        self.assertEqual(r.status, 200, view)
        self.assertEqual(view["fetch_ttl_seconds"], 1800)
        self.assertTrue(view["custom_feeds"])
        self.assertEqual(len(view["sections"]), 2)

        body["sections"] = None  # back to the built-in list
        r, _, view = self.request("/api/settings", "POST", body, H)
        self.assertFalse(view["custom_feeds"])

        bad = dict(body, fetch_ttl_seconds=60, refresh_cooldown_seconds=5)
        r, _, payload = self.request("/api/settings", "POST", bad, H)
        self.assertEqual(r.status, 400)
        self.assertEqual(len(payload["errors"]), 2)

    def test_save_needs_session(self):
        r, _, _ = self.request("/api/settings", "POST", {"fetch_ttl_seconds": 0}, H)
        self.assertEqual(r.status, 401)

    def test_change_password_signs_out_others(self):
        self.setup_password()
        mine = self.cookie
        self.cookie = ""
        self.request("/api/settings/login", "POST", {"password": "correct horse"}, H)
        other = self.cookie
        self.cookie = mine
        r, _, _ = self.request("/api/settings/password", "POST", {"current": "nope", "new": "new password"}, H)
        self.assertEqual(r.status, 403)
        r, _, _ = self.request("/api/settings/password", "POST",
                               {"current": "correct horse", "new": "new password"}, H)
        self.assertEqual(r.status, 200)
        self.assertEqual(self.request("/api/settings")[0].status, 200)
        self.cookie = other
        self.assertEqual(self.request("/api/settings")[0].status, 401)

    def test_logout(self):
        self.setup_password()
        self.request("/api/settings/logout", "POST", {}, H)
        self.assertEqual(self.request("/api/settings")[0].status, 401)


class Connections(ServerTest):
    def test_unread_body_not_parsed_as_next_request(self):
        smuggled = b"GET /edition.json HTTP/1.1\r\nHost: x\r\n\r\n"
        buf = self.raw(b"POST /api/settings HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n"
                       % len(smuggled) + smuggled)
        self.assertEqual(buf.count(b"HTTP/1.1 "), 1)
        self.assertTrue(buf.startswith(b"HTTP/1.1 403"))
        self.assertIn(b"Connection: close", buf)

    def test_unread_body_on_refresh(self):
        smuggled = b"GET /edition.json HTTP/1.1\r\nHost: x\r\n\r\n"
        with mock.patch.object(s, "_start_refresh", return_value=(False, 5)):
            buf = self.raw(b"POST /refresh HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n"
                           % len(smuggled) + smuggled)
        self.assertEqual(buf.count(b"HTTP/1.1 "), 1)

    def test_oversized_body(self):
        r, _, _ = self.request("/api/settings/login", "POST", "x" * 600_000, H)
        self.assertEqual(r.status, 400)
        self.assertEqual(r.headers["Connection"], "close")

    def test_unread_body_reply_is_not_reset(self):
        # Closing with the upload still queued used to reset about 1 in 16 of
        # these, so the client saw "connection reset" instead of the reply.
        # 40 tries would almost surely have caught that.
        no_admin = {"Content-Type": "application/json"}
        for _ in range(20):
            self.assertEqual(self.request("/api/settings/login", "POST", "x" * 600_000, H)[0].status, 400)
            self.assertEqual(self.request("/api/settings/login", "POST", "x" * 400_000, no_admin)[0].status, 403)

    def test_stalled_upload_does_not_hold_the_thread(self):
        # The client announces a big body, sends a little and then stops: the
        # server replies, waits at most LINGER_SECONDS for the rest and closes.
        # keyed by client port: a handler left over from an earlier test can
        # also linger while this patch is in place
        drains, real_drain = {}, s.Handler._drain

        def timed_drain(handler):
            t = time.time()
            real_drain(handler)
            drains[handler.client_address[1]] = time.time() - t

        with mock.patch.object(s.Handler, "LINGER_SECONDS", 0.5), \
                mock.patch.object(s.Handler, "_drain", timed_drain):
            sk = socket.create_connection(("127.0.0.1", PORT), timeout=10)
            mine = sk.getsockname()[1]
            sk.sendall(b"POST /api/settings/login HTTP/1.1\r\nHost: x\r\nX-Daily-Marrow: 1\r\n"
                       b"Content-Length: 900000\r\n\r\n" + b"x" * 1000)
            buf = b""
            while True:
                chunk = sk.recv(65536)
                if not chunk:
                    break
                buf += chunk
            # the reply arrives at once; the server is still lingering
            self.assertTrue(buf.startswith(b"HTTP/1.1 400"), buf[:40])
            deadline = time.time() + 5
            while mine not in drains and time.time() < deadline:
                time.sleep(0.05)
            sk.close()
        self.assertIn(mine, drains)
        self.assertGreater(drains[mine], 0.3)   # it did wait for the rest
        self.assertLess(drains[mine], 1.5)      # but gave up on time

    def test_keep_alive_still_works(self):
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
        for _ in range(3):
            c.request("GET", "/refresh-status")
            r = c.getresponse()
            r.read()
            self.assertEqual(r.status, 200)
        c.close()

    def test_idle_connection_dropped(self):
        self.assertEqual(s.Handler.timeout, 30)
        with mock.patch.object(s.Handler, "timeout", 1):
            start = time.time()
            buf = self.raw(b"GET / HTTP/1.1\r\n", timeout=10)
        self.assertEqual(buf, b"")
        self.assertLess(time.time() - start, 5)


if __name__ == "__main__":
    unittest.main()


class AccessLog(ServerTest):
    def logged(self, headers=None, raw=None):
        import io
        with mock.patch.object(s.Handler, "log_message", REAL_LOG), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            if raw is None:
                self.request("/refresh-status", headers=headers)
            else:
                self.raw(raw)
            time.sleep(0.1)
        return err.getvalue()

    def test_visitor_ip_behind_trusted_proxy(self):
        # the test client is on loopback, a trusted proxy
        out = self.logged({"X-Forwarded-For": "203.0.113.9"})
        self.assertTrue(out.startswith("203.0.113.9 - "), out)

    def test_direct_client(self):
        self.assertTrue(self.logged().startswith("127.0.0.1 - "))

    def test_malformed_request_logs_the_peer(self):
        # a keep-alive connection: the bad request must not borrow the good
        # one's forwarded address
        out = self.logged(raw=b"GET /refresh-status HTTP/1.1\r\nHost: x\r\n"
                              b"X-Forwarded-For: 203.0.113.9\r\n\r\n"
                              b"NONSENSE\r\n\r\n")
        lines = out.strip().splitlines()
        self.assertTrue(lines[0].startswith("203.0.113.9 - "), out)
        self.assertTrue(any(l.startswith("127.0.0.1 - ") and "400" in l for l in lines[1:]), out)
