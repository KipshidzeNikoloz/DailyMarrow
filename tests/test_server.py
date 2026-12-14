"""Offline integration tests for news_server.py.

Starts a real ThreadingServer on an ephemeral loopback port backed by a
temporary NEWS_DIR.  No outbound network calls are made.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import auth
import config
import news_server
import storage

ADMIN = "alice"
USER = "bob"
ADMIN_PW = "test-admin-password-1"
USER_PW = "test-user-password-2"

SERVER = None
PORT = 0
NEWS_DIR: Path = Path(tempfile.gettempdir())
_ORIG: dict[str, Any] = {}


def setUpModule():
    global SERVER, PORT, NEWS_DIR
    _ORIG.update(
        PBKDF2_ITERATIONS=auth.PBKDF2_ITERATIONS,
        VAULT_ITERATIONS=auth._VAULT_ITERATIONS,
        NEWS_DIR=config.NEWS_DIR,
        STATIC_DIR=config.STATIC_DIR,
        MARROW_SECRET_KEY=config.MARROW_SECRET_KEY,
        COOKIE_SECURE=config.COOKIE_SECURE,
        REFRESH_COOLDOWN_SECONDS=config.REFRESH_COOLDOWN_SECONDS,
        READ_RATE_PER_MINUTE=config.READ_RATE_PER_MINUTE,
        LOGIN_RATE_PER_MINUTE=config.LOGIN_RATE_PER_MINUTE,
        ABS_ALLOW_SHARED_DEFAULT_TOKEN=config.ABS_ALLOW_SHARED_DEFAULT_TOKEN,
        TRUSTED=os.environ.get("NEWS_TRUSTED_PROXIES"),
    )
    auth.PBKDF2_ITERATIONS = 10_000
    auth._VAULT_ITERATIONS = 10_000
    NEWS_DIR = Path(tempfile.mkdtemp(prefix="dm-server-test-"))
    config.NEWS_DIR = NEWS_DIR
    config.STATIC_DIR = REPO
    config.MARROW_SECRET_KEY = "unit-test-secret-key-0123456789abcdef"
    config.COOKIE_SECURE = False
    config.REFRESH_COOLDOWN_SECONDS = 900
    config.READ_RATE_PER_MINUTE = 20
    config.LOGIN_RATE_PER_MINUTE = 1000
    config.ABS_ALLOW_SHARED_DEFAULT_TOKEN = False
    os.environ["NEWS_TRUSTED_PROXIES"] = "127.0.0.1,::1"
    SERVER = news_server.ThreadingServer(("127.0.0.1", 0), news_server.Handler)
    PORT = SERVER.server_address[1]
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()


def tearDownModule():
    if SERVER is not None:
        SERVER.shutdown()
        SERVER.server_close()
    if NEWS_DIR is not None:
        shutil.rmtree(NEWS_DIR, ignore_errors=True)
    auth.PBKDF2_ITERATIONS = _ORIG["PBKDF2_ITERATIONS"]
    auth._VAULT_ITERATIONS = _ORIG["VAULT_ITERATIONS"]
    config.NEWS_DIR = _ORIG["NEWS_DIR"]
    config.STATIC_DIR = _ORIG["STATIC_DIR"]
    config.MARROW_SECRET_KEY = _ORIG["MARROW_SECRET_KEY"]
    config.COOKIE_SECURE = _ORIG["COOKIE_SECURE"]
    config.REFRESH_COOLDOWN_SECONDS = _ORIG["REFRESH_COOLDOWN_SECONDS"]
    config.READ_RATE_PER_MINUTE = _ORIG["READ_RATE_PER_MINUTE"]
    config.LOGIN_RATE_PER_MINUTE = _ORIG["LOGIN_RATE_PER_MINUTE"]
    config.ABS_ALLOW_SHARED_DEFAULT_TOKEN = _ORIG[
        "ABS_ALLOW_SHARED_DEFAULT_TOKEN"
    ]
    if _ORIG.get("TRUSTED") is None:
        os.environ.pop("NEWS_TRUSTED_PROXIES", None)
    else:
        os.environ["NEWS_TRUSTED_PROXIES"] = _ORIG["TRUSTED"]


def _clear_dir(root: Path) -> None:
    for child in root.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            try:
                child.unlink()
            except OSError:
                pass


class Resp:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body
        self.json: Any = None
        try:
            self.json = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.json = None

    def header(self, name, default=""):
        for k, v in self.headers:
            if k.lower() == name.lower():
                return v
        return default


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        _clear_dir(NEWS_DIR)
        news_server.reset_runtime_state()
        config.NEWS_DIR = NEWS_DIR
        config.STATIC_DIR = REPO
        config.MARROW_SECRET_KEY = "unit-test-secret-key-0123456789abcdef"
        config.COOKIE_SECURE = False
        config.REFRESH_COOLDOWN_SECONDS = 900
        config.READ_RATE_PER_MINUTE = 20
        config.LOGIN_RATE_PER_MINUTE = 1000
        config.ABS_ALLOW_SHARED_DEFAULT_TOKEN = False
        for key in ("ABS_TOKEN_ALICE", "ABS_TOKEN_BOB", "ABS_TOKEN"):
            os.environ.pop(key, None)
        os.environ["NEWS_TRUSTED_PROXIES"] = "127.0.0.1,::1"
        self.admin_cookie = ""
        self.user_cookie = ""
        auth.create_user(ADMIN, ADMIN_PW, role="admin")
        auth.create_user(USER, USER_PW, role="user")
        self.alice = ADMIN
        self.bob = USER

    def request(
        self,
        method,
        path,
        body=None,
        *,
        headers=None,
        cookie="",
        csrf="",
    ):
        hdrs = dict(headers or {})
        if cookie:
            hdrs["Cookie"] = cookie
        if csrf:
            hdrs["X-CSRF-Token"] = csrf
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
            hdrs.setdefault("Content-Type", "application/json")
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return Resp(resp.status, list(resp.getheaders()), raw)
        finally:
            conn.close()

    def login(self, username, password, *, headers=None):
        r = self.request(
            "POST",
            "/login",
            {"username": username, "password": password},
            headers=headers,
        )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertTrue(r.json and r.json.get("ok"))
        set_cookie = r.header("Set-Cookie")
        self.assertIn("marrow_session=", set_cookie)
        cookie = set_cookie.split(";", 1)[0]
        return cookie, r.json["csrf"]

    def write_edition(self, uid, items, *, edition_id="2026-12-14T06:00:00Z"):
        storage.save_user_edition(
            uid,
            {
                "schema_version": 2,
                "edition_id": edition_id,
                "generated_at": edition_id,
                "user_id": uid,
                "stats": {},
                "lead_story": None,
                "sections": [
                    {"id": "world", "title": "World", "kind": "news", "items": items}
                ],
                "feed_errors": [],
                "generated": edition_id,
            },
        )


class AuthTests(ServerTestCase):
    def test_login_me_session_cookie_and_logout(self):
        r = self.request("GET", "/")
        self.assertIn(r.status, (301, 302, 303))
        self.assertEqual(r.header("Location"), "/login")
        r = self.request("GET", "/api/me")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json, {"authenticated": False})
        r = self.request("GET", "/api/edition")
        self.assertEqual(r.status, 401)
        r = self.request(
            "POST", "/login", {"username": ADMIN, "password": "wrong-password"}
        )
        self.assertEqual(r.status, 401)
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        self.assertTrue(csrf)
        set_cookie = None
        r = self.request(
            "POST",
            "/login",
            {"username": ADMIN, "password": ADMIN_PW},
        )
        set_cookie = r.header("Set-Cookie")
        for part in ("HttpOnly", "SameSite=Lax", "Path=/"):
            self.assertIn(part, set_cookie)
        r = self.request("GET", "/api/me", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertTrue(r.json["authenticated"])
        self.assertEqual(r.json["user"]["user_id"], ADMIN)
        self.assertEqual(r.json["user"]["role"], "admin")
        self.assertEqual(r.json["csrf"], csrf)
        r = self.request("GET", "/", cookie=cookie)
        self.assertEqual(r.status, 200)
        # tampered cookie is rejected
        bad = cookie[:-3] + "abc"
        r = self.request("GET", "/api/me", cookie=bad)
        self.assertFalse(r.json["authenticated"])
        # logout requires CSRF and clears the cookie
        r = self.request("POST", "/logout", {}, cookie=cookie)
        self.assertEqual(r.status, 403)
        r = self.request("POST", "/logout", {}, cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200)
        self.assertIn("Max-Age=0", r.header("Set-Cookie"))
        r = self.request("GET", "/api/edition", cookie=cookie)
        self.assertEqual(r.status, 401)

    def test_login_alias_form_and_secure_cookie(self):
        r = self.request(
            "POST", "/api/login", {"username": USER, "password": USER_PW}
        )
        self.assertEqual(r.status, 200)
        self.assertNotIn("Secure", r.header("Set-Cookie"))
        r = self.request(
            "POST",
            "/login",
            {"username": USER, "password": USER_PW},
            headers={"X-Forwarded-Proto": "https"},
        )
        self.assertEqual(r.status, 200)
        self.assertIn("Secure", r.header("Set-Cookie"))
        # HTML form style redirect
        r = self.request(
            "POST",
            "/login",
            "username=bob&password=" + USER_PW,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(r.status, 303)
        self.assertEqual(r.header("Location"), "/")
        self.assertIn("marrow_session=", r.header("Set-Cookie"))

class EditionAndSidecarTests(ServerTestCase):
    def test_edition_article_podcast_and_isolation(self):
        art_id = hashlib.sha256(b"alice-article").hexdigest()
        pod_id = hashlib.sha256(b"alice-podcast").hexdigest()
        other_id = hashlib.sha256(b"bob-article").hexdigest()
        self.write_edition(
            self.alice,
            [
                {
                    "id": "art_1",
                    "kind": "article",
                    "title": "Story",
                    "canonical_url": "https://news.example.com/story",
                    "sidecar": {"type": "article", "id": art_id, "status": "ok"},
                },
                {
                    "id": "pod_1",
                    "kind": "podcast",
                    "title": "Episode",
                    "canonical_url": "https://abs.example.com/item/li/ep",
                    "sidecar": {"type": "podcast", "id": pod_id, "status": "ok"},
                },
            ],
        )
        self.write_edition(
            self.bob,
            [
                {
                    "id": "art_2",
                    "kind": "article",
                    "title": "Bob story",
                    "canonical_url": "https://news.example.com/bob",
                    "sidecar": {"type": "article", "id": other_id, "status": "ok"},
                }
            ],
        )
        article = {
            "schema_version": 1,
            "id": art_id,
            "title": "Story",
            "body_html": "<p>Hello</p>",
            "body_text": "Hello",
            "provenance": {"status": "ok", "word_count": 1},
        }
        podcast = {
            "schema_version": 1,
            "id": pod_id,
            "id_": "x",
            "digest": {"executive_summary": "Summary"},
            "transcription": {"status": "ok", "segments": []},
        }
        storage.write_article_sidecar(art_id, article)
        storage.write_podcast_sidecar(pod_id, podcast)

        unauthenticated = self.request("GET", f"/api/article/{art_id}")
        self.assertEqual(unauthenticated.status, 401)
        alice_cookie, _ = self.login(ADMIN, ADMIN_PW)
        bob_cookie, _ = self.login(USER, USER_PW)

        r = self.request("GET", "/api/edition", cookie=alice_cookie)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json["user_id"], ADMIN)
        self.assertEqual(len(r.json["sections"]), 1)

        r = self.request("GET", f"/api/article/{art_id}", cookie=alice_cookie)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json["id"], art_id)
        r = self.request("GET", f"/api/podcast/{pod_id}", cookie=alice_cookie)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json["digest"]["executive_summary"], "Summary")

        # Bob cannot read Alice's sidecar.
        r = self.request("GET", f"/api/article/{art_id}", cookie=bob_cookie)
        self.assertIn(r.status, (403, 404))
        r = self.request("GET", f"/api/podcast/{pod_id}", cookie=bob_cookie)
        self.assertIn(r.status, (403, 404))
        # invalid id and missing referenced sidecar
        r = self.request("GET", "/api/article/not-hex", cookie=alice_cookie)
        self.assertEqual(r.status, 404)
        missing_id = hashlib.sha256(b"missing").hexdigest()
        self.write_edition(
            self.alice,
            [
                {
                    "id": "art_missing",
                    "kind": "article",
                    "canonical_url": "https://news.example.com/missing",
                    "sidecar": {
                        "type": "article",
                        "id": missing_id,
                        "status": "pending",
                    },
                }
            ],
        )
        r = self.request("GET", f"/api/article/{missing_id}", cookie=alice_cookie)
        self.assertEqual(r.status, 404)

    def test_empty_edition_schema(self):
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        r = self.request("GET", "/api/edition", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json["schema_version"], 2)
        self.assertEqual(r.json["user_id"], ADMIN)
        self.assertEqual(r.json["sections"], [])


class ReadTests(ServerTestCase):
    def test_read_allowlist_cache_and_cross_user(self):
        url = "https://news.example.com/story"
        sid = storage.article_sidecar_id(url)
        self.write_edition(
            self.alice,
            [
                {
                    "id": "art_1",
                    "kind": "article",
                    "title": "Story",
                    "canonical_url": url,
                    "summary": "Feed lede",
                    "sidecar": {"type": "article", "id": sid, "status": "ok"},
                }
            ],
        )
        storage.write_article_sidecar(
            sid,
            {
                "schema_version": 1,
                "id": sid,
                "canonical_url": url,
                "title": "Story",
                "byline": "Jane",
                "body_html": "<p>Body</p>",
                "body_text": "Body text here",
                "feed_summary": "Feed lede",
                "provenance": {"status": "ok", "word_count": 3},
            },
        )
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        bob_cookie, _ = self.login(USER, USER_PW)
        with mock.patch.object(news_server, "extractor", object()) as _:
            r = self.request(
                "GET",
                "/read?url="
                + urllib_quote(url + "#section")
                ,
                cookie=cookie,
            )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertTrue(r.json["ok"])
        self.assertEqual(r.json["html"], "<p>Body</p>")
        self.assertEqual(r.json["text"], "Body text here")
        self.assertEqual(r.json["title"], "Story")
        self.assertEqual(r.json["byline"], "Jane")
        self.assertEqual(r.json["words"], 3)
        self.assertEqual(r.json["provenance"]["status"], "ok")
        self.assertTrue(r.json["cached"])
        # not in edition
        r = self.request(
            "GET",
            "/read?url=" + urllib_quote("https://elsewhere.example/x"),
            cookie=cookie,
        )
        self.assertEqual(r.status, 403)
        self.assertEqual(r.json["reason"], "not-in-edition")
        # cross-user isolation
        r = self.request(
            "GET", "/read?url=" + urllib_quote(url), cookie=bob_cookie
        )
        self.assertEqual(r.status, 403)
        self.assertEqual(r.json["reason"], "not-in-edition")
        # unauthenticated
        r = self.request("GET", "/read?url=" + urllib_quote(url))
        self.assertEqual(r.status, 401)

    def test_read_live_extraction_and_degraded(self):
        url_ok = "https://news.example.com/live"
        url_pay = "https://news.example.com/paywall"
        self.write_edition(
            self.alice,
            [
                {
                    "id": "a1",
                    "kind": "article",
                    "canonical_url": url_ok,
                    "summary": "Summary one",
                },
                {
                    "id": "a2",
                    "kind": "article",
                    "canonical_url": url_pay,
                    "summary": "Summary two",
                },
            ],
        )
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        seen = []

        class FakeExtractor:
            def extract_article(self, url, feed_summary=""):
                seen.append((url, feed_summary))
                if url == url_ok:
                    return {
                        "schema_version": 1,
                        "canonical_url": url,
                        "title": "Live title",
                        "byline": "Bob Writer",
                        "body_html": "<p>Live body</p>",
                        "body_text": "Live body words",
                        "feed_summary": feed_summary,
                        "provenance": {
                            "status": "ok",
                            "word_count": 3,
                            "extractor": "readability_stdlib",
                        },
                    }
                return {
                    "schema_version": 1,
                    "canonical_url": url,
                    "title": "Paywalled",
                    "body_html": "",
                    "body_text": "",
                    "feed_summary": feed_summary,
                    "provenance": {
                        "status": "paywalled",
                        "word_count": 0,
                        "paywall_detected": True,
                    },
                }

        fake = FakeExtractor()
        with mock.patch.object(news_server, "extractor", fake), mock.patch.object(
            news_server.security,
            "validate_public_url",
            return_value=(None, "93.184.216.34"),
        ):
            r = self.request(
                "GET", "/read?url=" + urllib_quote(url_ok), cookie=cookie
            )
            self.assertEqual(r.status, 200, r.body[:300])
            self.assertTrue(r.json["ok"])
            self.assertEqual(r.json["title"], "Live title")
            self.assertEqual(r.json["html"], "<p>Live body</p>")
            self.assertEqual(r.json["words"], 3)
            self.assertEqual(seen[-1], (url_ok, "Summary one"))
            # sidecar was written
            sid = storage.article_sidecar_id(url_ok)
            self.assertIsNotNone(storage.read_article_sidecar(sid))
            # second call uses the cached sidecar; extractor not called again
            count = len(seen)
            r2 = self.request(
                "GET", "/read?url=" + urllib_quote(url_ok), cookie=cookie
            )
            self.assertEqual(r2.status, 200)
            self.assertEqual(len(seen), count)
            self.assertTrue(r2.json["cached"])

            r = self.request(
                "GET", "/read?url=" + urllib_quote(url_pay), cookie=cookie
            )
            self.assertEqual(r.status, 200, r.body[:300])
            self.assertFalse(r.json["ok"])
            self.assertEqual(r.json["reason"], "paywalled")
            self.assertEqual(r.json["summary"], "Summary two")

        # SSRF / internal URLs are rejected before extraction.
        url_internal = "https://127.0.0.1/secret"
        self.write_edition(
            self.alice,
            [
                {
                    "id": "a3",
                    "kind": "article",
                    "canonical_url": url_internal,
                }
            ],
        )
        with mock.patch.object(news_server, "extractor", fake):
            r = self.request(
                "GET",
                "/read?url=" + urllib_quote(url_internal),
                cookie=cookie,
            )
        self.assertEqual(r.status, 403)
        self.assertFalse(r.json["ok"])

    def test_read_rate_limit(self):
        url = "https://news.example.com/limited"
        sid = storage.article_sidecar_id(url)
        self.write_edition(
            self.alice,
            [
                {
                    "id": "a1",
                    "kind": "article",
                    "canonical_url": url,
                    "sidecar": {"type": "article", "id": sid, "status": "ok"},
                }
            ],
        )
        storage.write_article_sidecar(
            sid,
            {
                "id": sid,
                "title": "T",
                "body_html": "<p>x</p>",
                "body_text": "x",
                "provenance": {"status": "ok", "word_count": 1},
            },
        )
        config.READ_RATE_PER_MINUTE = 2
        news_server.reset_runtime_state()
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        path = "/read?url=" + urllib_quote(url)
        self.assertEqual(self.request("GET", path, cookie=cookie).status, 200)
        self.assertEqual(self.request("GET", path, cookie=cookie).status, 200)
        r = self.request("GET", path, cookie=cookie)
        self.assertEqual(r.status, 429)
        self.assertEqual(r.json["reason"], "rate-limited")


class SettingsTests(ServerTestCase):
    def test_get_settings_never_leaks_token_and_vault_save(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        r = self.request("GET", "/api/settings", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertNotIn("abs_token", r.json)
        self.assertIn("sections", r.json)
        self.assertFalse(r.json["abs_token_configured"])
        self.assertTrue(r.json["auth"])

        secret = "abs-secret-token-value-123456"
        body = {
            "abs_url": "http://abs.local:8080",
            "abs_public_url": "https://abs.example.com",
            "abs_library_ids": ["lib_pod01", "lib_pod02"],
            "abs_token_env": "ABS_TOKEN_ALICE",
            "abs_token": secret,
        }
        # missing CSRF
        r = self.request(
            "POST", "/api/settings", body, cookie=cookie, headers={}
        )
        self.assertEqual(r.status, 403)
        r = self.request(
            "POST", "/api/settings", body, cookie=cookie, csrf=csrf
        )
        self.assertEqual(r.status, 200, r.body[:400])
        self.assertTrue(r.json["ok"])
        self.assertTrue(r.json["abs_token_configured"])
        self.assertEqual(r.json["abs_library_ids"], ["lib_pod01", "lib_pod02"])
        self.assertEqual(auth.load_user_secret(ADMIN), secret)
        raw_settings = storage.user_settings_path(ADMIN).read_text("utf-8")
        self.assertNotIn(secret, raw_settings)
        saved = json.loads(raw_settings)
        self.assertNotIn("abs_token", saved)
        self.assertEqual(saved["abs_token_env"], "ABS_TOKEN_ALICE")

        r = self.request("GET", "/api/settings", cookie=cookie)
        self.assertNotIn(secret, r.body.decode("utf-8"))
        self.assertNotIn("abs_token", r.json)
        self.assertTrue(r.json["abs_token_configured"])

        # invalid env var name
        r = self.request(
            "POST",
            "/api/settings",
            {"abs_token_env": "NOT_VALID_NAME"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(r.status, 400)
        # clear token explicitly
        r = self.request(
            "POST",
            "/api/settings",
            {"clear_abs_token": True},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(r.status, 200)
        self.assertFalse(r.json["abs_token_configured"])
        self.assertIsNone(auth.load_user_secret(ADMIN))

        # vault disabled => cannot save raw token
        with mock.patch.object(auth, "secrets_vault_enabled", return_value=False):
            r = self.request(
                "POST",
                "/api/settings",
                {"abs_token": secret},
                cookie=cookie,
                csrf=csrf,
            )
        self.assertEqual(r.status, 400)
        joined = json.dumps(r.json)
        self.assertIn("MARROW_SECRET_KEY", joined)

    def test_save_sections_and_export_import_opml(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        sections = [
            {
                "id": "world",
                "title": "World",
                "kind": "news",
                "cap": 5,
                "enabled": True,
                "feeds": [
                    {
                        "name": "Example",
                        "url": "https://example.com/rss",
                        "max_age_hours": 48,
                        "enabled": True,
                    }
                ],
            }
        ]
        r = self.request(
            "POST",
            "/api/settings",
            {"sections": sections},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(r.status, 200, r.body[:400])
        self.assertEqual(r.json["sections"][0]["feeds"][0]["url"], "https://example.com/rss")
        saved = json.loads(
            storage.user_settings_path(ADMIN).read_text("utf-8")
        )
        self.assertEqual(saved["sections"][0]["id"], "world")

        r = self.request("GET", "/api/settings/export", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertIn("xml", r.header("Content-Type"))
        self.assertIn(b"https://example.com/rss", r.body)
        import xml.etree.ElementTree as ET

        root = ET.fromstring(r.body)
        self.assertEqual(root.tag, "opml")

        opml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<opml version="2.0"><body>'
            b'<outline text="Imported">'
            b'<outline type="rss" text="Imported Feed" '
            b'xmlUrl="https://import.example.org/feed.xml"/>'
            b"</outline></body></opml>"
        )
        # missing CSRF
        r = self.request(
            "POST",
            "/api/settings/import",
            opml,
            cookie=cookie,
            headers={"Content-Type": "application/xml"},
        )
        self.assertEqual(r.status, 403)
        r = self.request(
            "POST",
            "/api/settings/import",
            opml,
            cookie=cookie,
            csrf=csrf,
            headers={"Content-Type": "application/xml"},
        )
        self.assertEqual(r.status, 200, r.body[:400])
        self.assertTrue(r.json["ok"])
        self.assertEqual(r.json["summary"]["feeds"], 1)
        self.assertTrue(r.json["saved"])
        r = self.request("GET", "/api/settings", cookie=cookie)
        urls = [f["url"] for f in r.json["feeds"]]
        self.assertIn("https://import.example.org/feed.xml", urls)

        # simple feeds input is accepted too
        r = self.request(
            "POST",
            "/api/settings",
            {"feeds": [{"name": "Simple", "url": "https://simple.example/rss"}]},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(r.status, 200, r.body[:400])
        self.assertIn(
            "https://simple.example/rss",
            [f["url"] for f in r.json["feeds"]],
        )

    def test_change_password(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        r = self.request(
            "POST",
            "/api/settings/password",
            {"current": "wrong", "new": "new-password-123"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(r.status, 403)
        r = self.request(
            "POST",
            "/api/settings/password",
            {"current": ADMIN_PW, "new": "new-password-123"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(r.status, 200)
        self.assertIsNotNone(auth.verify_user(ADMIN, "new-password-123"))
        self.assertIsNone(auth.verify_user(ADMIN, ADMIN_PW))


class AdminTests(ServerTestCase):
    def test_admin_user_crud_and_permissions(self):
        admin_cookie, admin_csrf = self.login(ADMIN, ADMIN_PW)
        bob_cookie, bob_csrf = self.login(USER, USER_PW)

        r = self.request("GET", "/api/admin/users", cookie=bob_cookie)
        self.assertEqual(r.status, 403)
        r = self.request(
            "POST",
            "/api/admin/users",
            {"username": "eve", "password": "eve-password-123", "role": "user"},
            cookie=bob_cookie,
            csrf=bob_csrf,
        )
        self.assertEqual(r.status, 403)

        r = self.request("GET", "/api/admin/users", cookie=admin_cookie)
        self.assertEqual(r.status, 200)
        names = {u["username"] for u in r.json["users"]}
        self.assertTrue({ADMIN, USER} <= names)
        self.assertNotIn("password_hash", json.dumps(r.json))

        # CSRF required on create
        r = self.request(
            "POST",
            "/api/admin/users",
            {"username": "charlie", "password": "charlie-password-1", "role": "user"},
            cookie=admin_cookie,
        )
        self.assertEqual(r.status, 403)
        r = self.request(
            "POST",
            "/api/admin/users",
            {"username": "charlie", "password": "charlie-password-1", "role": "user"},
            cookie=admin_cookie,
            csrf=admin_csrf,
        )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertTrue(r.json["ok"])
        self.assertIsNotNone(auth.verify_user("charlie", "charlie-password-1"))

        # reset password
        r = self.request(
            "POST",
            "/api/admin/users/charlie/password",
            {"password": "charlie-new-password"},
            cookie=admin_cookie,
            csrf=admin_csrf,
        )
        self.assertEqual(r.status, 200)
        self.assertIsNotNone(auth.verify_user("charlie", "charlie-new-password"))
        self.assertIsNone(auth.verify_user("charlie", "charlie-password-1"))

        # delete user (CSRF via header)
        r = self.request(
            "DELETE",
            "/api/admin/users/charlie",
            cookie=admin_cookie,
            csrf=admin_csrf,
        )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertIsNone(auth.get_user("charlie"))

        # deleting the last admin is refused
        r = self.request(
            "DELETE",
            f"/api/admin/users/{ADMIN}",
            cookie=admin_cookie,
            csrf=admin_csrf,
        )
        self.assertEqual(r.status, 400)
        self.assertIsNotNone(auth.get_user(ADMIN))


class RefreshTests(ServerTestCase):
    def test_refresh_csrf_cooldown_and_status(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        # unauth / missing csrf
        r = self.request("POST", "/api/refresh", {})
        self.assertEqual(r.status, 401)
        r = self.request("POST", "/api/refresh", {}, cookie=cookie)
        self.assertEqual(r.status, 403)

        called = []
        done = threading.Event()

        def fake_refresh_user(uid):
            called.append(uid)
            done.set()
            return {"ok": True}

        fake_mod = types.SimpleNamespace(refresh_user=fake_refresh_user)
        with mock.patch.object(news_server, "news_fetch", fake_mod):
            r = self.request(
                "POST", "/api/refresh", {}, cookie=cookie, csrf=csrf
            )
            self.assertEqual(r.status, 200, r.body[:300])
            self.assertTrue(r.json["ok"])
            self.assertTrue(r.json["started"])
            self.assertTrue(done.wait(5))
            deadline = 0
            import time as _time

            while news_server._refresh_snapshot(ADMIN)["running"] and deadline < 50:
                _time.sleep(0.05)
                deadline += 1
            r2 = self.request(
                "POST", "/api/refresh", {}, cookie=cookie, csrf=csrf
            )
            self.assertEqual(r2.status, 200)
            self.assertFalse(r2.json["started"])
            self.assertTrue(r2.json.get("cooldown"))
            self.assertGreater(r2.json.get("retry_in", 0), 0)
            r3 = self.request(
                "GET", "/api/refresh-status", cookie=cookie
            )
            self.assertEqual(r3.status, 200)
            self.assertFalse(r3.json["running"])
            self.assertEqual(r3.json["last_rc"], 0)
        self.assertEqual(called, [ADMIN])

    def test_healthz_and_per_user_refresh_status(self):
        r = self.request("GET", "/healthz")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json, {"ok": True})
        r = self.request("GET", "/refresh-status")
        self.assertEqual(r.status, 401)

        cookie_a, _ = self.login(ADMIN, ADMIN_PW)
        cookie_b, _ = self.login(USER, USER_PW)
        with news_server._refresh_lock:
            state = news_server._refresh_state_for(ADMIN)
            state["running"] = True
            state["last_error"] = "boom"

        r = self.request("GET", "/refresh-status", cookie=cookie_b)
        self.assertEqual(r.status, 200)
        self.assertFalse(r.json["running"])
        self.assertIsNone(r.json["last_error"])
        self.assertNotIn("user_id", r.json)

        r = self.request("GET", "/api/refresh-status", cookie=cookie_a)
        self.assertEqual(r.status, 200)
        self.assertTrue(r.json["running"])
        self.assertEqual(r.json["last_error"], "boom")


class WeatherCacheTests(ServerTestCase):
    def test_weather_cache_is_keyed_by_location(self):
        calls = []

        def fake_forecast(loc):
            calls.append((loc["latitude"], loc["longitude"]))
            return {"enabled": True, "place": loc["name"]}

        a = {"weather": {"name": "A", "latitude": 1.0, "longitude": 2.0, "unit": "celsius"}}
        b = {"weather": {"name": "B", "latitude": 3.0, "longitude": 4.0, "unit": "celsius"}}
        with mock.patch.object(news_server, "_fetch_forecast", side_effect=fake_forecast):
            self.assertEqual(news_server._weather(a)["place"], "A")
            self.assertEqual(news_server._weather(b)["place"], "B")
            self.assertEqual(news_server._weather(a)["place"], "A")
            self.assertEqual(news_server._weather(b)["place"], "B")
        self.assertEqual(calls, [(1.0, 2.0), (3.0, 4.0)])


class StaticAndHeadersTests(ServerTestCase):
    def test_static_assets_headers_and_traversal(self):
        r = self.request("GET", "/login")
        self.assertEqual(r.status, 200)
        r = self.request("GET", "/fonts/Fraunces.woff2")
        self.assertEqual(r.status, 200)
        self.assertIn("max-age", r.header("Cache-Control"))
        r = self.request("GET", "/favicon.svg")
        self.assertEqual(r.status, 200)
        for path in (
            "/news_server.py",
            "/news_fetch.py",
            "/.git/config",
            "/Dockerfile",
            "/fonts/../news_server.py",
            "/fonts/%2e%2e/news_server.py",
            "/settings.json",
        ):
            r = self.request("GET", path)
            self.assertEqual(r.status, 404, path)
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        r = self.request("GET", "/", cookie=cookie)
        self.assertEqual(r.status, 200)
        csp = r.header("Content-Security-Policy")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("style-src 'self' 'unsafe-inline'", csp)
        self.assertTrue("'sha256-" in csp or "'unsafe-inline'" in csp)
        self.assertEqual(r.header("X-Content-Type-Options"), "nosniff")
        self.assertEqual(r.header("X-Frame-Options"), "DENY")
        self.assertEqual(r.header("Referrer-Policy"), "no-referrer")
        r = self.request("GET", "/settings", cookie=cookie)
        self.assertEqual(r.status, 200)


def urllib_quote(value: str) -> str:
    import urllib.parse

    return urllib.parse.quote(value, safe="")


if __name__ == "__main__":
    unittest.main()
