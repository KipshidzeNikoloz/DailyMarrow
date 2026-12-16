"""Offline integration tests for news_server.py.

Starts a real ThreadingServer on an ephemeral loopback port backed by a
temporary NEWS_DIR.  No outbound network calls are made.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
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

    def test_filter_settings_defaults_validation_and_roundtrip(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        r = self.request("GET", "/api/settings", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertIs(r.json["hide_unreadable_articles"], True)
        self.assertIs(r.json["require_full_text"], True)

        r = self.request(
            "POST",
            "/api/settings",
            {"hide_unreadable_articles": "false"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(r.status, 400)
        r = self.request(
            "POST",
            "/api/settings",
            {"require_full_text": "no"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(r.status, 400)

        r = self.request(
            "POST",
            "/api/settings",
            {"hide_unreadable_articles": False, "require_full_text": False},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(r.status, 200, r.body[:400])
        self.assertIs(r.json["hide_unreadable_articles"], False)
        self.assertIs(r.json["require_full_text"], False)
        saved = json.loads(
            storage.user_settings_path(ADMIN).read_text("utf-8")
        )
        self.assertIs(saved["hide_unreadable_articles"], False)
        self.assertIs(saved["require_full_text"], False)

        exported = self.request("GET", "/api/settings/export", cookie=cookie)
        self.assertEqual(exported.status, 200)
        self.assertIn(b'hideUnreadableArticles="false"', exported.body)
        self.assertIn(b'requireFullText="false"', exported.body)
        import xml.etree.ElementTree as ET

        root = ET.fromstring(exported.body)
        settings_el = root.find(
            ".//{urn:daily-marrow:settings:1}settings"
        )
        self.assertIsNotNone(settings_el)
        self.assertEqual(settings_el.get("hideUnreadableArticles"), "false")
        self.assertEqual(settings_el.get("requireFullText"), "false")

        imported_xml = exported.body.replace(
            b'hideUnreadableArticles="false"',
            b'hideUnreadableArticles="true"',
        )
        r = self.request(
            "POST",
            "/api/settings/import",
            imported_xml,
            cookie=cookie,
            csrf=csrf,
            headers={"Content-Type": "application/xml"},
        )
        self.assertEqual(r.status, 200, r.body[:400])
        self.assertIs(r.json["draft"]["hide_unreadable_articles"], True)
        self.assertIs(r.json["draft"]["require_full_text"], False)
        r = self.request("GET", "/api/settings", cookie=cookie)
        self.assertIs(r.json["hide_unreadable_articles"], True)
        self.assertIs(r.json["require_full_text"], False)

        bad_opml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<opml version="2.0" xmlns:dm="urn:daily-marrow:settings:1">'
            b'<head><dm:settings hideUnreadableArticles="maybe" requireFullText="true"/></head>'
            b'<body><outline text="Imported">'
            b'<outline type="rss" text="Imported Feed" '
            b'xmlUrl="https://import.example.org/feed.xml"/>'
            b'</outline></body></opml>'
        )
        r = self.request(
            "POST",
            "/api/settings/import",
            bad_opml,
            cookie=cookie,
            csrf=csrf,
            headers={"Content-Type": "application/xml"},
        )
        self.assertEqual(r.status, 400)
        self.assertIn("true or false", json.dumps(r.json))

    def test_non_admin_cannot_save_or_test_another_users_abs_token_env(self):
        user_cookie, user_csrf = self.login(USER, USER_PW)
        r = self.request(
            "POST", "/api/settings",
            {"abs_token_env": "ABS_TOKEN_ALICE"},
            cookie=user_cookie, csrf=user_csrf,
        )
        self.assertEqual(r.status, 400, r.body[:300])
        r = self.request(
            "POST", "/api/abs/test",
            {"abs_url": "http://abs.local:8080", "abs_token_env": "ABS_TOKEN_ALICE"},
            cookie=user_cookie, csrf=user_csrf,
        )
        self.assertEqual(r.status, 403, r.body[:300])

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
        new_csrf = r.json.get("csrf")
        self.assertTrue(new_csrf)
        self.assertNotEqual(new_csrf, csrf)
        set_cookie = r.header("Set-Cookie")
        self.assertIn("marrow_session=", set_cookie)
        self.assertNotIn("Max-Age=0", set_cookie)
        new_cookie = set_cookie.split(";", 1)[0]
        # The caller's old cookie was invalidated, but the fresh one works.
        old_me = self.request("GET", "/api/me", cookie=cookie)
        self.assertFalse(old_me.json["authenticated"])
        me = self.request("GET", "/api/me", cookie=new_cookie)
        self.assertTrue(me.json["authenticated"])
        self.assertEqual(me.json["csrf"], new_csrf)
        r = self.request(
            "POST",
            "/api/settings",
            {"abs_url": "https://abs.example.invalid"},
            cookie=new_cookie,
            csrf=new_csrf,
        )
        self.assertEqual(r.status, 200)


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


    def test_self_admin_password_and_role_changes_reissue_session(self):
        admin_cookie, admin_csrf = self.login(ADMIN, ADMIN_PW)
        r = self.request(
            "POST",
            f"/api/admin/users/{ADMIN}/password",
            {"password": "self-new-password-1"},
            cookie=admin_cookie,
            csrf=admin_csrf,
        )
        self.assertEqual(r.status, 200, r.body[:300])
        pw_csrf = r.json.get("csrf")
        self.assertTrue(pw_csrf)
        self.assertNotEqual(pw_csrf, admin_csrf)
        pw_cookie = r.header("Set-Cookie").split(";", 1)[0]
        old_me = self.request("GET", "/api/me", cookie=admin_cookie)
        self.assertFalse(old_me.json["authenticated"])
        me = self.request("GET", "/api/me", cookie=pw_cookie)
        self.assertTrue(me.json["authenticated"])
        self.assertEqual(me.json["csrf"], pw_csrf)

        # A second admin allows self-demotion; it also reissues the session.
        auth.create_user("second-admin", "second-admin-password", role="admin")
        r = self.request(
            "POST",
            f"/api/admin/users/{ADMIN}/role",
            {"role": "user"},
            cookie=pw_cookie,
            csrf=pw_csrf,
        )
        self.assertEqual(r.status, 200, r.body[:300])
        role_csrf = r.json.get("csrf")
        self.assertTrue(role_csrf)
        self.assertEqual(r.json["user"]["role"], "user")
        role_cookie = r.header("Set-Cookie").split(";", 1)[0]
        old_me = self.request("GET", "/api/me", cookie=pw_cookie)
        self.assertFalse(old_me.json["authenticated"])
        me = self.request("GET", "/api/me", cookie=role_cookie)
        self.assertTrue(me.json["authenticated"])
        self.assertEqual(me.json["user"]["role"], "user")
        self.assertEqual(me.json["csrf"], role_csrf)


class AdminAiConfigTests(ServerTestCase):
    AI_ATTRS = (
        "ASR_BASE_URL",
        "ASR_API_MODE",
        "ASR_MODEL",
        "ASR_API_KEY",
        "ASR_TIMEOUT_SECONDS",
        "ASR_MAX_FILE_MB",
        "ASR_CHUNK_SECONDS",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "LLM_API_KEY",
        "LLM_TIMEOUT_SECONDS",
        "LLM_MAX_INPUT_CHARS",
        "AI_ALLOW_PRIVATE_NETWORK",
        "ABS_AUDIO_HTTP_FALLBACK",
        "AI_CONFIG_ENV_LOCK",
    )

    def setUp(self):
        super().setUp()
        self._saved_ai = {name: getattr(config, name) for name in self.AI_ATTRS}

    def tearDown(self):
        for name, value in self._saved_ai.items():
            setattr(config, name, value)
        config._AI_SYNC_STATE = None
        super().tearDown()

    def test_admin_ai_get_save_validate_keys_clear_reset(self):
        admin_cookie, admin_csrf = self.login(ADMIN, ADMIN_PW)
        user_cookie, _user_csrf = self.login(USER, USER_PW)
        r = self.request("GET", "/api/admin/ai", cookie=user_cookie)
        self.assertEqual(r.status, 403)
        r = self.request("GET", "/api/admin/ai", cookie=admin_cookie)
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertIn("asr_base_url", r.json)
        self.assertIn("sources", r.json)
        self.assertIn("asr_api_key_configured", r.json)
        self.assertIn("llm_api_key_configured", r.json)
        self.assertIn("vault_enabled", r.json)
        self.assertIn("env_locked", r.json)
        self.assertNotIn("api_key", r.json)

        # Validation failures do not persist.
        r = self.request(
            "POST", "/api/admin/ai",
            {"asr_base_url": "ftp://bad.example"},
            cookie=admin_cookie, csrf=admin_csrf,
        )
        self.assertEqual(r.status, 400)
        r = self.request(
            "POST", "/api/admin/ai",
            {"asr_api_mode": "bogus"},
            cookie=admin_cookie, csrf=admin_csrf,
        )
        self.assertEqual(r.status, 400)
        r = self.request(
            "POST", "/api/admin/ai",
            {"asr_timeout_seconds": 0},
            cookie=admin_cookie, csrf=admin_csrf,
        )
        self.assertEqual(r.status, 400)

        # Saving an API key is rejected when the vault is disabled.
        with mock.patch.object(auth, "secrets_vault_enabled", return_value=False):
            r = self.request(
                "POST", "/api/admin/ai",
                {"asr_api_key": "secret-value"},
                cookie=admin_cookie, csrf=admin_csrf,
            )
            self.assertEqual(r.status, 400)

        r = self.request(
            "POST", "/api/admin/ai",
            {
                "asr_base_url": "http://127.0.0.1:8081/",
                "asr_api_mode": "whisper_cpp",
                "asr_model": "whisper-large",
                "asr_timeout_seconds": 45,
                "asr_max_file_mb": 250,
                "asr_chunk_seconds": 30,
                "llm_base_url": "http://127.0.0.1:8082",
                "llm_model": "qwen-test",
                "llm_timeout_seconds": 60,
                "llm_max_input_chars": 20000,
                "ai_allow_private_network": True,
                "abs_audio_http_fallback": True,
                "asr_api_key": "secret-asr-value",
                "llm_api_key": "secret-llm-value",
            },
            cookie=admin_cookie, csrf=admin_csrf,
        )
        self.assertEqual(r.status, 200, r.body[:400])
        self.assertTrue(r.json["ok"])
        self.assertEqual(r.json["asr_base_url"], "http://127.0.0.1:8081")
        self.assertEqual(r.json["asr_api_mode"], "whisper_cpp")
        self.assertTrue(r.json["asr_api_key_configured"])
        self.assertTrue(r.json["llm_api_key_configured"])
        self.assertEqual(r.json["sources"]["asr_base_url"], "webui")
        self.assertNotIn("secret-asr-value", r.body.decode("utf-8"))
        self.assertNotIn("secret-llm-value", r.body.decode("utf-8"))
        self.assertEqual(config.ASR_BASE_URL, "http://127.0.0.1:8081")
        self.assertEqual(config.ASR_API_KEY, "secret-asr-value")
        self.assertEqual(config.LLM_API_KEY, "secret-llm-value")
        self.assertTrue(config.ABS_AUDIO_HTTP_FALLBACK)
        self.assertEqual(auth.load_system_secrets().get("asr_api_key"), "secret-asr-value")
        secrets_mode = storage.system_secrets_path().stat().st_mode & 0o777
        self.assertEqual(secrets_mode, 0o600)

        r = self.request(
            "POST", "/api/admin/ai",
            {"clear_asr_api_key": True},
            cookie=admin_cookie, csrf=admin_csrf,
        )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertFalse(r.json["asr_api_key_configured"])
        self.assertNotIn("asr_api_key", auth.load_system_secrets())
        self.assertEqual(auth.load_system_secrets().get("llm_api_key"), "secret-llm-value")

        r = self.request(
            "POST", "/api/admin/ai",
            {"reset": True},
            cookie=admin_cookie, csrf=admin_csrf,
        )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertFalse(storage.ai_config_path().exists())
        self.assertFalse(storage.system_secrets_path().exists())
        self.assertEqual(r.json["asr_base_url"], self._saved_ai["ASR_BASE_URL"])

    def test_discover_models_and_probe_endpoints_require_admin_and_use_drafts(self):
        admin_cookie, admin_csrf = self.login(ADMIN, ADMIN_PW)
        user_cookie, user_csrf = self.login(USER, USER_PW)
        seen = []

        def fake_discover(base_url, api_key="", *, timeout=5.0, kind="llm"):
            seen.append((base_url, api_key, kind))
            return {
                "ok": bool(base_url),
                "reachable": bool(base_url),
                "status": 200 if base_url else None,
                "endpoint": (base_url.rstrip("/") + "/v1/models") if base_url else "",
                "models": ["m1"] if base_url else [],
                "served_model": "m1" if base_url else "",
                "error": None if base_url else "Base URL is not configured.",
            }

        with mock.patch.object(
            news_server.asr_client, "discover_models", side_effect=fake_discover
        ):
            r = self.request("GET", "/api/admin/ai/models", cookie=user_cookie)
            self.assertEqual(r.status, 403)
            r = self.request(
                "POST", "/api/admin/ai/discover",
                {"asr_base_url": "http://draft-asr:1", "asr_api_key": "draft-a",
                 "llm_base_url": "http://draft-llm:2", "llm_api_key": "draft-l"},
                cookie=admin_cookie, csrf=admin_csrf,
            )
            self.assertEqual(r.status, 200, r.body[:300])
            self.assertTrue(r.json["ok"])
            self.assertEqual(r.json["asr"]["models"], ["m1"])
            self.assertIn(("http://draft-asr:1", "draft-a", "asr"), seen)
            self.assertIn(("http://draft-llm:2", "draft-l", "llm"), seen)
            r = self.request(
                "GET",
                "/api/admin/ai/models?asr_base_url=http://query-asr:3&llm_base_url=http://query-llm:4",
                cookie=admin_cookie,
            )
            self.assertEqual(r.status, 200, r.body[:300])
            self.assertIn(("http://query-asr:3", "", "asr"), seen)
            self.assertIn(("http://query-llm:4", "", "llm"), seen)
            r = self.request(
                "GET",
                "/api/admin/ai/models?asr_base_url=http://query-asr:3&asr_api_key=query-secret-key",
                cookie=admin_cookie,
            )
            self.assertEqual(r.status, 400, r.body[:300])
            self.assertNotIn("query-secret-key", r.body.decode("utf-8"))

        stderr = io.StringIO()
        with mock.patch.object(news_server.sys, "stderr", stderr):
            self.request("GET", "/api/me?token=log-secret-value", cookie=admin_cookie)
        self.assertIn("?<redacted>", stderr.getvalue())
        self.assertNotIn("log-secret-value", stderr.getvalue())

        observed = {}

        def fake_probe_asr():
            observed["asr_url"] = config.ASR_BASE_URL
            observed["asr_key"] = config.ASR_API_KEY
            return {"ok": True, "configured": True}

        def fake_probe_llm():
            observed["llm_url"] = config.LLM_BASE_URL
            observed["llm_key"] = config.LLM_API_KEY
            return {"ok": True, "configured": True}

        with mock.patch.object(
            news_server.asr_client, "probe_asr", side_effect=fake_probe_asr
        ), mock.patch.object(
            news_server.asr_client, "probe_llm", side_effect=fake_probe_llm
        ):
            r = self.request(
                "POST", "/api/asr/test", {"asr_base_url": "http://x"},
                cookie=user_cookie, csrf=user_csrf,
            )
            self.assertEqual(r.status, 403)
            r = self.request(
                "POST", "/api/llm/test", {"llm_base_url": "http://y"},
                cookie=user_cookie, csrf=user_csrf,
            )
            self.assertEqual(r.status, 403)
            r = self.request(
                "POST", "/api/asr/test",
                {"asr_base_url": "http://draft-probe:1", "asr_api_key": "draft-key"},
                cookie=admin_cookie, csrf=admin_csrf,
            )
            self.assertEqual(r.status, 200, r.body[:300])
            self.assertEqual(observed["asr_url"], "http://draft-probe:1")
            self.assertEqual(observed["asr_key"], "draft-key")
            self.assertEqual(config.ASR_BASE_URL, self._saved_ai["ASR_BASE_URL"])
            r = self.request(
                "POST", "/api/llm/test", {"llm_base_url": "http://draft-llm-probe:2"},
                cookie=admin_cookie, csrf=admin_csrf,
            )
            self.assertEqual(r.status, 200, r.body[:300])
            self.assertEqual(observed["llm_url"], "http://draft-llm-probe:2")

    def test_diagnostics_mount_summary_and_admin_mapping(self):
        admin_cookie, _ = self.login(ADMIN, ADMIN_PW)
        user_cookie, _ = self.login(USER, USER_PW)
        media = NEWS_DIR / "media"
        (media / "Show").mkdir(parents=True, exist_ok=True)
        (media / "Show" / "ep.mp3").write_bytes(b"audio")
        (media / "extra.txt").write_text("x", encoding="utf-8")
        old_media = config.ABS_LOCAL_MEDIA_DIR
        old_prefix = config.ABS_REMOTE_MEDIA_PREFIX
        config.ABS_LOCAL_MEDIA_DIR = media
        config.ABS_REMOTE_MEDIA_PREFIX = "/podcasts"
        try:
            sid = hashlib.sha256(b"mapping-sidecar").hexdigest()
            storage.write_podcast_sidecar(sid, {
                "schema_version": 1,
                "id": sid,
                "abs": {
                    "library_id": "lib1",
                    "library_item_id": "li1",
                    "episode_id": "ep1",
                    "show_title": "Show",
                    "episode_title": "Episode",
                },
                "audio": {
                    "relative_path": "Show/ep.mp3",
                    "remote_path": "/podcasts/Show/ep.mp3",
                    "ino": "ino1",
                    "size_bytes": 5,
                    "sha256": hashlib.sha256(b"audio").hexdigest(),
                    "mtime": 1.0,
                },
                "transcription": {"status": "ok", "segments": []},
                "digest": {"status": "ok", "executive_summary": "Summary"},
            })
            self.write_edition(ADMIN, [{
                "id": "pod_" + sid[:12],
                "kind": "podcast",
                "title": "Episode",
                "source": "Show",
                "sidecar": {"type": "podcast", "id": sid, "status": "ok"},
            }])
            fake_asr = {"ok": True, "configured": True, "reachable": True, "models": []}
            with mock.patch.object(
                news_server.asr_client, "probe_asr", return_value=fake_asr
            ), mock.patch.object(
                news_server.asr_client, "probe_llm", return_value=fake_asr
            ):
                r = self.request("GET", "/api/diagnostics", cookie=admin_cookie)
            self.assertEqual(r.status, 200, r.body[:300])
            mount = r.json["audio_mount"]
            self.assertEqual(mount["remote_prefix"], "/podcasts")
            self.assertEqual(mount["entry_count"], 2)
            self.assertFalse(mount["is_empty"])
            self.assertEqual(mount["sample_entries"], ["Show", "extra.txt"])
            mapping = mount["podcast_mapping"]
            self.assertEqual(len(mapping), 1)
            trace = mapping[0]
            self.assertEqual(trace["title"], "Episode")
            self.assertEqual(trace["show_title"], "Show")
            self.assertEqual(trace["abs_remote_path"], "/podcasts/Show/ep.mp3")
            self.assertEqual(trace["remote_prefix"], "/podcasts")
            self.assertTrue(trace["prefix_matched"])
            self.assertTrue(trace["expected_local_path"].endswith("Show/ep.mp3"))
            self.assertTrue(trace["exists"])
            self.assertTrue(trace["readable"])
            self.assertEqual(trace["reason"], "ok")

            with mock.patch.object(
                news_server.asr_client, "probe_asr", return_value=fake_asr
            ), mock.patch.object(
                news_server.asr_client, "probe_llm", return_value=fake_asr
            ):
                r_user = self.request("GET", "/api/diagnostics", cookie=user_cookie)
            self.assertEqual(r_user.status, 403)
        finally:
            config.ABS_LOCAL_MEDIA_DIR = old_media
            config.ABS_REMOTE_MEDIA_PREFIX = old_prefix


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

    def test_refresh_cooldown_uses_per_user_setting(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        with news_server._refresh_lock:
            state = news_server._refresh_state_for(ADMIN)
            state.update(running=False, last_started=time.time() - 100)
        try:
            with mock.patch.object(
                news_server.storage,
                "load_user_settings",
                return_value={"refresh_cooldown_seconds": 3600},
            ):
                r = self.request("POST", "/api/refresh", {}, cookie=cookie, csrf=csrf)
                self.assertEqual(r.status, 200, r.body[:300])
                self.assertFalse(r.json["started"])
                self.assertTrue(r.json.get("cooldown"))
                self.assertGreater(r.json.get("retry_in", 0), 3000)
                tasks = self.request("GET", "/api/tasks", cookie=cookie)
                self.assertEqual(tasks.status, 200)
                self.assertEqual(tasks.json["refresh"]["cooldown_seconds"], 3600)
        finally:
            with news_server._refresh_lock:
                news_server._refresh_state_for(ADMIN).update(
                    running=False, last_started=0
                )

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
    def test_weather_endpoints_use_saved_location(self):
        news_server._weather_cache.clear()
        loc = {
            "name": "Testville, Testland",
            "latitude": 1.5,
            "longitude": 2.5,
            "unit": "celsius",
        }
        storage.save_user_settings(USER, {"weather": loc})
        cookie, _ = self.login(USER, USER_PW)
        fake = {"enabled": True, "place": "Testville", "days": []}
        try:
            with mock.patch.object(
                news_server, "_fetch_forecast", return_value=fake
            ) as fetch:
                r = self.request("GET", "/weather.json", cookie=cookie)
                self.assertEqual(r.status, 200, r.body[:300])
                self.assertEqual(r.json["place"], "Testville")
                r = self.request("GET", "/api/weather", cookie=cookie)
                self.assertEqual(r.status, 200, r.body[:300])
                self.assertEqual(r.json["place"], "Testville")
                self.assertEqual(fetch.call_count, 1)
        finally:
            news_server._weather_cache.clear()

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


class BatchOneServerTests(ServerTestCase):
    def test_read_caches_gated_and_degraded_and_patches_edition(self):
        url_pay = "https://news.example.com/b1-paywall"
        url_deg = "https://news.example.com/b1-degraded"
        url_block = "https://news.example.com/b1-blocked"
        self.write_edition(
            self.alice,
            [
                {"id": "p1", "kind": "article", "canonical_url": url_pay, "summary": "Pay summary"},
                {"id": "p2", "kind": "article", "canonical_url": url_deg, "summary": "Deg summary"},
                {"id": "p3", "kind": "article", "canonical_url": url_block, "summary": "Block summary"},
            ],
        )
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        calls = []

        class FakeExtractor:
            def extract_article(self, url, feed_summary=""):
                calls.append(url)
                status = {
                    url_pay: "paywalled",
                    url_deg: "degraded",
                    url_block: "blocked",
                }[url]
                return {
                    "schema_version": 1,
                    "canonical_url": url,
                    "title": "Title " + status,
                    "body_html": "" if status != "degraded" else "<p>Short</p>",
                    "body_text": "" if status != "degraded" else "Short text",
                    "feed_summary": feed_summary,
                    "provenance": {"status": status, "word_count": 2, "extractor": "fake"},
                }

        fake = FakeExtractor()
        with mock.patch.object(news_server, "extractor", fake), mock.patch.object(
            news_server.security, "validate_public_url", return_value=(None, "93.184.216.34")
        ):
            for url, expected in ((url_pay, "paywalled"), (url_deg, "degraded"), (url_block, "blocked")):
                r = self.request("GET", "/read?url=" + urllib_quote(url), cookie=cookie)
                self.assertEqual(r.status, 200, r.body[:300])
                self.assertFalse(r.json["ok"])
                self.assertEqual(r.json["reason"], expected)
                self.assertFalse(r.json["cached"])
                r2 = self.request("GET", "/read?url=" + urllib_quote(url), cookie=cookie)
                self.assertEqual(r2.status, 200)
                self.assertEqual(r2.json["reason"], expected)
                self.assertTrue(r2.json["cached"])
            self.assertEqual(len(calls), 3)
            # explicit refresh bypasses the cached gated sidecar
            r = self.request(
                "GET", "/read?url=" + urllib_quote(url_pay) + "&refresh=1", cookie=cookie
            )
            self.assertEqual(r.status, 200)
            self.assertFalse(r.json["cached"])
            self.assertEqual(calls.count(url_pay), 2)
        ed = storage.load_user_edition(ADMIN)
        items = {it["canonical_url"]: it for it in ed["sections"][0]["items"]}
        self.assertEqual(items[url_pay]["sidecar"]["status"], "paywalled")
        self.assertEqual(items[url_deg]["sidecar"]["status"], "degraded")
        self.assertEqual(items[url_block]["sidecar"]["status"], "blocked")
        self.assertTrue(items[url_deg]["excerpt"])
        self.assertGreaterEqual(items[url_pay]["read_time_minutes"], 1)
        self.assertEqual(ed["stats"]["articles_degraded"], 3)
        self.assertEqual(ed["stats"]["articles_pending"], 0)

    def test_empty_edition_curated_is_dict(self):
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        r = self.request("GET", "/api/edition", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json["curated"], {"title": "Watch & Listen", "items": []})

    def test_timezone_podcast_filters_and_podcasts_section_roundtrip(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        sections = [
            {"id": "world", "title": "World", "kind": "news", "cap": 5, "enabled": True,
             "feeds": [{"name": "Example", "url": "https://example.com/rss", "max_age_hours": 48}]},
            {"id": "podcasts", "title": "Podcasts", "kind": "podcast", "cap": 4, "enabled": True,
             "feeds": []},
        ]
        r = self.request(
            "POST", "/api/settings",
            {"sections": sections, "timezone": "Not/AZone"},
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(r.status, 400)
        r = self.request(
            "POST", "/api/settings",
            {"sections": sections, "timezone": "Australia/Brisbane",
             "podcast_filters": {"allow_shows": ["Show A"], "deny_shows": ["Show B"]}},
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(r.status, 200, r.body[:400])
        self.assertEqual(r.json["sections"][1]["kind"], "podcasts")
        self.assertEqual(r.json["timezone"], "Australia/Brisbane")
        self.assertEqual(r.json["podcast_filters"]["allow_shows"], ["Show A"])
        exported = self.request("GET", "/api/settings/export", cookie=cookie)
        self.assertEqual(exported.status, 200)
        self.assertIn(b"Australia/Brisbane", exported.body)
        self.assertIn(b"podcastFilters", exported.body)
        # import the exported file back
        r = self.request(
            "POST", "/api/settings/import", exported.body, cookie=cookie,
            csrf=csrf, headers={"Content-Type": "application/xml"},
        )
        self.assertEqual(r.status, 200, r.body[:400])
        self.assertEqual(r.json["draft"]["timezone"], "Australia/Brisbane")
        self.assertEqual(r.json["draft"]["podcast_filters"]["deny_shows"], ["Show B"])

    def test_abs_test_accepts_unsaved_form_overrides(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        seen = {}

        class FakeClient:
            def __init__(self, base_url, token, timeout=20, **kwargs):
                seen["base"] = base_url
                seen["token"] = token

            def list_podcast_libraries(self):
                return [{"id": "lib1", "name": "Podcasts"}]

        with mock.patch.object(news_server.podcast_ingest, "AudiobookshelfClient", FakeClient):
            r = self.request(
                "POST", "/api/abs/test",
                {"abs_url": "http://unsaved.local:8080",
                 "abs_public_url": "https://public.example",
                 "abs_token": "unsaved-token-123"},
                cookie=cookie, csrf=csrf,
            )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertTrue(r.json["ok"])
        self.assertEqual(seen["base"], "http://unsaved.local:8080")
        self.assertEqual(seen["token"], "unsaved-token-123")
        self.assertEqual(r.json["public_url"], "https://public.example")

    def test_non_admin_abs_private_target_requires_allowlist_and_errors_redacted(self):
        user_cookie, user_csrf = self.login(USER, USER_PW)
        admin_cookie, admin_csrf = self.login(ADMIN, ADMIN_PW)
        with mock.patch.object(news_server.podcast_ingest, "AudiobookshelfClient") as client_cls:
            client_cls.side_effect = AssertionError("client should not be constructed")
            r = self.request(
                "POST", "/api/abs/test",
                {"abs_url": "http://127.0.0.1:13378", "abs_token": "tok"},
                cookie=user_cookie, csrf=user_csrf,
            )
            self.assertEqual(r.status, 403, r.body[:300])
            r = self.request(
                "POST", "/api/settings",
                {"abs_url": "http://127.0.0.1:13378"},
                cookie=user_cookie, csrf=user_csrf,
            )
            self.assertEqual(r.status, 400, r.body[:300])
            self.assertIn("not allowed", r.body.decode("utf-8"))
            # Allowlisted private host is accepted for non-admin users.
            with mock.patch.object(config, "ABS_ALLOWED_HOSTS", ["127.0.0.1:13378"]):
                class FakeClient:
                    def __init__(self, base_url, token, timeout=20, **kwargs):
                        self.base_url = base_url
                        self.allow_private = kwargs.get("allow_private")
                    def list_podcast_libraries(self):
                        return []
                client_cls.side_effect = None
                client_cls.return_value = FakeClient(
                    "http://127.0.0.1:13378", "tok", allow_private=True
                )
                r = self.request(
                    "POST", "/api/abs/test",
                    {"abs_url": "http://127.0.0.1:13378", "abs_token": "tok"},
                    cookie=user_cookie, csrf=user_csrf,
                )
                self.assertEqual(r.status, 200, r.body[:300])
            # Global allowlist rejects hosts not on the list, even for admins.
            with mock.patch.object(config, "ABS_ALLOWED_HOSTS", ["allowed.example:8080"]):
                r = self.request(
                    "POST", "/api/abs/test",
                    {"abs_url": "http://other.example:8080", "abs_token": "tok"},
                    cookie=admin_cookie, csrf=admin_csrf,
                )
                self.assertEqual(r.status, 403, r.body[:300])
            # Fail closed when policy DNS validation errors.
            with mock.patch.object(
                news_server.podcast_ingest.security,
                "validate_public_url",
                side_effect=news_server.podcast_ingest.security.FetchError("dns down"),
            ):
                r = self.request(
                    "POST", "/api/abs/test",
                    {"abs_url": "https://public.example", "abs_token": "tok"},
                    cookie=user_cookie, csrf=user_csrf,
                )
                self.assertEqual(r.status, 403, r.body[:300])
                self.assertFalse(
                    news_server.podcast_ingest.abs_url_allowed_for_user(
                        USER, "https://public.example"
                    )
                )
            # ABS_ALLOW_PRIVATE_NETWORK=false rejects private URLs at save/test too.
            with mock.patch.object(config, "ABS_ALLOW_PRIVATE_NETWORK", False):
                r = self.request(
                    "POST", "/api/abs/test",
                    {"abs_url": "http://127.0.0.1:13378", "abs_token": "tok"},
                    cookie=admin_cookie, csrf=admin_csrf,
                )
                self.assertEqual(r.status, 403, r.body[:300])
                self.assertFalse(
                    news_server.podcast_ingest.abs_url_allowed_for_user(
                        ADMIN, "http://127.0.0.1:13378"
                    )
                )

    def test_diagnostics_and_probe_endpoints(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        user_cookie, _ = self.login(USER, USER_PW)
        storage.enqueue_task({"type": "article_extract", "payload": {"url": "https://example.com/a"}})
        fake_asr = {"ok": True, "configured": True, "reachable": True, "model": "whisper"}
        fake_llm = {"ok": False, "configured": True, "reachable": True, "error": "HTTP 500"}
        with mock.patch.object(news_server.asr_client, "probe_asr", return_value=fake_asr), \
                mock.patch.object(news_server.asr_client, "probe_llm", return_value=fake_llm):
            r = self.request("GET", "/api/diagnostics", cookie=cookie)
            self.assertEqual(r.status, 200, r.body[:300])
            self.assertEqual(r.json["asr"]["model"], "whisper")
            self.assertIn("audio_mount", r.json)
            self.assertIn("backlog", r.json)
            self.assertGreaterEqual(r.json["backlog"]["pending"], 1)
            self.assertIn("ffmpeg", r.json)
            self.assertIn("trafilatura", r.json)
            self.assertIn("abs", r.json)
            r = self.request("POST", "/api/asr/test", {}, cookie=cookie, csrf=csrf)
            self.assertEqual(r.status, 200)
            self.assertTrue(r.json["ok"])
            r = self.request("POST", "/api/llm/test", {}, cookie=cookie, csrf=csrf)
            self.assertEqual(r.status, 200)
            self.assertFalse(r.json["ok"])
            r = self.request("GET", "/api/asr/test", cookie=cookie)
            self.assertEqual(r.status, 200)
            r = self.request("GET", "/api/llm/test", cookie=cookie)
            self.assertEqual(r.status, 200)
            # Non-admins must not probe AI services or inspect server diagnostics.
            r = self.request("GET", "/api/diagnostics", cookie=user_cookie)
            self.assertEqual(r.status, 403)
            r = self.request("GET", "/api/asr/test", cookie=user_cookie)
            self.assertEqual(r.status, 403)
            r = self.request("GET", "/api/llm/test", cookie=user_cookie)
            self.assertEqual(r.status, 403)
        # unauthenticated diagnostics are rejected
        r = self.request("GET", "/api/diagnostics")
        self.assertEqual(r.status, 401)


    def test_secure_deployment_adds_hsts_and_secure_cookie(self):
        with mock.patch.object(config, "COOKIE_SECURE", True):
            r = self.request("GET", "/healthz")
            self.assertEqual(r.status, 200)
            self.assertIn("max-age=31536000", r.header("Strict-Transport-Security"))
            login = self.request(
                "POST", "/login", {"username": ADMIN, "password": ADMIN_PW}
            )
            self.assertEqual(login.status, 200)
            self.assertIn("; Secure", login.header("Set-Cookie"))


class ProxySecurityTests(ServerTestCase):
    def test_xff_non_ip_tokens_are_ignored(self):
        class Dummy:
            client_address = ("127.0.0.1", 12345)

            def __init__(self, xff):
                self.headers = {"X-Forwarded-For": xff}

        with mock.patch.dict(os.environ, {"NEWS_TRUSTED_PROXIES": "127.0.0.1,::1"}):
            handler = news_server.Handler
            self.assertEqual(
                handler._client_ip(Dummy("garbage, 203.0.113.9")), "203.0.113.9"
            )
            self.assertEqual(
                handler._client_ip(Dummy("not-an-ip, 127.0.0.1")), "127.0.0.1"
            )
            self.assertEqual(
                handler._client_ip(Dummy("spoofed-token, 1.2.3.999")), "127.0.0.1"
            )


class SettingsViewVaultTests(ServerTestCase):
    def test_settings_view_checks_vault_existence_without_decrypting(self):
        config.MARROW_SECRET_KEY = "settings-view-vault-key"
        auth.save_user_secret(ADMIN, "vault-token-value")
        with mock.patch.object(
            auth, "decrypt_vault", side_effect=AssertionError("must not decrypt")
        ):
            view = news_server._settings_view(ADMIN)
        self.assertTrue(view["abs_token_configured"])
        self.assertNotIn("vault-token-value", json.dumps(view))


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


    def test_podcast_mapping_traces_do_not_duplicate_stale_missing_sidecars(self):
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        old_sid = "aaaa0000111122223333444455556666"
        new_sid = "bbbb0000111122223333444455556666"
        abs_meta = {
            "library_item_id": "item-1",
            "episode_id": "ep-1",
            "show_title": "The Daily",
            "episode_title": "Same Episode",
        }
        storage.write_podcast_sidecar(
            old_sid,
            {
                "id": old_sid,
                "abs": abs_meta,
                "audio": {"relative_path": "The Daily/Same.mp3", "remote_path": ""},
                "transcription": {"status": "missing_audio"},
            },
        )
        storage.write_podcast_sidecar(
            new_sid,
            {
                "id": new_sid,
                "abs": abs_meta,
                "audio": {"relative_path": "The Daily/Same.mp3", "remote_path": "/podcasts/The Daily/Same.mp3"},
                "transcription": {"status": "pending"},
            },
        )
        storage.save_user_edition(
            ADMIN,
            {
                "schema": 2,
                "sections": [
                    {
                        "id": "podcasts",
                        "kind": "podcasts",
                        "title": "Podcasts",
                        "items": [
                            {
                                "kind": "podcast",
                                "title": "Same Episode",
                                "source": "The Daily",
                                "canonical_url": "https://abs.local/item/item-1?episode=ep-1",
                                "sidecar": {"type": "podcast", "id": new_sid, "status": "pending"},
                            }
                        ],
                    }
                ],
            },
        )
        r = self.request("GET", "/api/diagnostics", cookie=cookie)
        self.assertEqual(r.status, 200)
        traces = (r.json.get("audio_mount") or {}).get("podcast_mapping") or []
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["abs_remote_path"], "/podcasts/The Daily/Same.mp3")


def urllib_quote(value: str) -> str:
    import urllib.parse

    return urllib.parse.quote(value, safe="")


if __name__ == "__main__":
    unittest.main()

class SkippedTaskTests(ServerTestCase):
    def test_skipped_tasks_are_not_counted_as_attention(self):
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        tid = storage.enqueue_task({
            "type": "article_extract",
            "payload": {"url": "https://example.com/skip", "title": "Skip me"},
            "user_ids": [ADMIN],
        })
        storage.skip_task(tid, error="paywalled")
        r = self.request("GET", "/api/tasks", cookie=cookie)
        self.assertEqual(r.status, 200, r.body[:300])
        data = r.json
        self.assertEqual(data["summary"]["failed"], 0)
        self.assertEqual(data["summary"]["skipped"], 1)
        self.assertNotIn(tid, [t["id"] for t in data["tasks"]])




class AccountLoginThrottleTests(ServerTestCase):
    def test_failed_logins_lock_account_admin_list_and_reset(self):
        with mock.patch.object(config, "LOGIN_MAX_FAILURES", 3), \
                mock.patch.object(config, "LOGIN_LOCKOUT_SECONDS", 60), \
                mock.patch.object(config, "LOGIN_LOCKOUT_MAX_SECONDS", 300):
            for _ in range(3):
                r = self.request("POST", "/login", {"username": USER, "password": "wrong-password"})
                self.assertEqual(r.status, 401)
            r = self.request("POST", "/login", {"username": USER, "password": USER_PW})
            self.assertEqual(r.status, 429)
            self.assertGreater(r.json["retry_in"], 0)
            self.assertEqual(r.header("Retry-After"), str(r.json["retry_in"]))

            admin_cookie, admin_csrf = self.login(ADMIN, ADMIN_PW)
            r = self.request("GET", "/api/admin/login-attempts", cookie=admin_cookie)
            self.assertEqual(r.status, 200, r.body[:300])
            entries = r.json["attempts"]
            self.assertTrue(any(e.get("key") == USER and e.get("locked") for e in entries))
            r = self.request("GET", "/api/admin/login-attempts", cookie=admin_cookie)
            self.assertEqual(r.status, 200)
            r = self.request(
                "POST", "/api/admin/login-attempts/reset",
                {"username": USER}, cookie=admin_cookie, csrf=admin_csrf,
            )
            self.assertEqual(r.status, 200, r.body[:300])
            self.assertEqual(r.json["cleared"], 1)
            cookie, _ = self.login(USER, USER_PW)
            r = self.request("GET", "/api/edition", cookie=cookie)
            self.assertEqual(r.status, 200)
            # Non-admins cannot inspect or clear throttles.
            r = self.request("GET", "/api/admin/login-attempts", cookie=cookie)
            self.assertEqual(r.status, 403)

    def test_parallel_failed_logins_cannot_race_past_lockout(self):
        from concurrent.futures import ThreadPoolExecutor

        with mock.patch.object(config, "LOGIN_MAX_FAILURES", 1), \
                mock.patch.object(config, "LOGIN_LOCKOUT_SECONDS", 60), \
                mock.patch.object(config, "LOGIN_LOCKOUT_MAX_SECONDS", 300):
            def attempt(_):
                return self.request("POST", "/login", {"username": USER, "password": "wrong-password"})

            with ThreadPoolExecutor(max_workers=8) as pool:
                statuses = [r.status for r in pool.map(attempt, range(8))]
            self.assertEqual(statuses.count(401), 1, statuses)
            self.assertEqual(statuses.count(429), 7, statuses)
            r = self.request("POST", "/login", {"username": USER, "password": USER_PW})
            self.assertEqual(r.status, 429)


class SessionManagementApiTests(ServerTestCase):
    def test_session_list_revoke_and_persistence_after_logout(self):
        cookie1, csrf1 = self.login(ADMIN, ADMIN_PW)
        cookie2, csrf2 = self.login(ADMIN, ADMIN_PW)
        bob_cookie, _ = self.login(USER, USER_PW)
        r = self.request("GET", "/api/account/sessions")
        self.assertEqual(r.status, 401)
        r = self.request("GET", "/api/account/sessions", cookie=cookie1)
        self.assertEqual(r.status, 200, r.body[:300])
        sessions = r.json["sessions"]
        self.assertGreaterEqual(len(sessions), 2)
        self.assertEqual(sum(1 for item in sessions if item.get("current")), 1)
        self.assertNotIn("csrf", sessions[0])
        r = self.request("GET", "/api/account/sessions", cookie=bob_cookie)
        self.assertEqual(r.status, 200)
        self.assertTrue(all(item.get("user_agent") != "alice-session" for item in r.json["sessions"]))
        other = next(item["id"] for item in sessions if not item.get("current"))
        r = self.request("POST", "/api/account/sessions/revoke", {"session_id": other}, cookie=cookie1)
        self.assertEqual(r.status, 403)
        r = self.request("POST", "/api/account/sessions/revoke", {"session_id": other}, cookie=cookie1, csrf=csrf1)
        self.assertEqual(r.status, 200, r.body[:300])
        r = self.request("GET", "/api/edition", cookie=cookie2)
        self.assertEqual(r.status, 401)
        r = self.request("GET", "/api/edition", cookie=cookie1)
        self.assertEqual(r.status, 200)

        # Logout stays revoked even after runtime state is reset (fresh process check).
        r = self.request("POST", "/logout", {}, cookie=cookie1, csrf=csrf1)
        self.assertEqual(r.status, 200)
        news_server.reset_runtime_state()
        r = self.request("GET", "/api/edition", cookie=cookie1)
        self.assertEqual(r.status, 401)

    def test_revoke_all_sessions_clears_cookie(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        _other, _other_csrf = self.login(ADMIN, ADMIN_PW)
        r = self.request("POST", "/api/account/sessions/revoke-all", {}, cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertGreaterEqual(r.json["revoked"], 2)
        self.assertIn("Max-Age=0", r.header("Set-Cookie"))
        r = self.request("GET", "/api/edition", cookie=cookie)
        self.assertEqual(r.status, 401)


class ApiCompressionEtagTests(ServerTestCase):
    def test_json_gzip_compression_and_vary(self):
        import gzip

        cookie, _ = self.login(ADMIN, ADMIN_PW)
        self.write_edition(ADMIN, [{
            "kind": "article", "title": "Big story", "source": "Wire",
            "canonical_url": "https://news.example/big",
            "summary": "Compressible summary " * 100,
        }])
        r = self.request("GET", "/api/edition", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.header("Content-Encoding"), "")
        self.assertIn("Accept-Encoding", r.header("Vary"))
        self.assertIn("Cookie", r.header("Vary"))
        self.assertEqual(r.header("Cache-Control"), "private, no-cache")
        raw_json = json.loads(r.body.decode("utf-8"))
        r = self.request(
            "GET", "/api/edition", cookie=cookie,
            headers={"Accept-Encoding": "gzip, deflate"},
        )
        self.assertEqual(r.status, 200)
        self.assertEqual(r.header("Content-Encoding"), "gzip")
        self.assertIn("Accept-Encoding", r.header("Vary"))
        self.assertEqual(json.loads(gzip.decompress(r.body).decode("utf-8")), raw_json)

    def test_settings_is_private_no_store_uncached_and_not_compressed(self):
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        r = self.request(
            "GET", "/api/settings", cookie=cookie,
            headers={"Accept-Encoding": "gzip"},
        )
        self.assertEqual(r.status, 200)
        self.assertEqual(r.header("Content-Encoding"), "")
        self.assertEqual(r.header("Cache-Control"), "private, no-store")
        self.assertEqual(r.header("ETag"), "")
        self.assertIn("Cookie", r.header("Vary"))
        self.assertIn("csrf", json.loads(r.body.decode("utf-8")))

    def test_weak_etag_returns_304_until_payload_changes(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        r = self.request("POST", "/api/settings", {"timezone": "UTC"}, cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200, r.body[:300])
        # Use edition content for deterministic change detection.
        self.write_edition(ADMIN, [{
            "kind": "article", "title": "First story", "source": "Wire",
            "canonical_url": "https://news.example/first",
            "summary": "First summary " * 80,
        }])
        r = self.request("GET", "/api/edition", cookie=cookie)
        self.assertEqual(r.status, 200)
        etag = r.header("ETag")
        self.assertTrue(etag.startswith('W/"'))
        self.assertEqual(r.header("Cache-Control"), "private, no-cache")
        self.assertIn("Cookie", r.header("Vary"))
        r = self.request("GET", "/api/edition", cookie=cookie,
                         headers={"If-None-Match": etag})
        self.assertEqual(r.status, 304)
        self.assertEqual(r.body, b"")
        self.assertEqual(r.header("ETag"), etag)
        self.assertEqual(r.header("Content-Type"), "")
        self.assertEqual(r.header("Content-Length"), "")
        # Same body for two users must not share an ETag.
        user_cookie, _ = self.login(USER, USER_PW)
        ra = self.request("GET", "/api/saved", cookie=cookie)
        rb = self.request("GET", "/api/saved", cookie=user_cookie)
        self.assertEqual(ra.body, rb.body)
        self.assertTrue(ra.header("ETag"))
        self.assertTrue(rb.header("ETag"))
        self.assertNotEqual(ra.header("ETag"), rb.header("ETag"))
        r = self.request("GET", "/api/edition", cookie=cookie,
                         headers={"If-None-Match": 'W/"other", ' + etag})
        self.assertEqual(r.status, 304)
        self.write_edition(ADMIN, [{
            "kind": "article", "title": "Changed story", "source": "Wire",
            "canonical_url": "https://news.example/changed",
        }], edition_id="2026-12-15T06:00:00Z")
        r = self.request("GET", "/api/edition", cookie=cookie,
                         headers={"If-None-Match": etag})
        self.assertEqual(r.status, 200)
        self.assertNotEqual(r.header("ETag"), etag)
        self.assertEqual(json.loads(r.body.decode("utf-8"))["edition_id"],
                         "2026-12-15T06:00:00Z")


class TasksBulkActionTests(ServerTestCase):
    def test_bulk_retry_dismiss_permissions_and_results(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        user_cookie, user_csrf = self.login(USER, USER_PW)
        failed_a = storage.enqueue_task({
            "type": "article_extract",
            "payload": {"url": "https://example.com/a"},
            "user_ids": [ADMIN],
        })
        storage.fail_task(failed_a, permanent=True, error="boom")
        failed_b = storage.enqueue_task({
            "type": "podcast_transcribe",
            "payload": {"title": "Pod B"},
            "user_ids": [ADMIN],
        })
        storage.fail_task(failed_b, permanent=True, error="boom")
        pending = storage.enqueue_task({
            "type": "article_extract",
            "payload": {"url": "https://example.com/pending"},
            "user_ids": [ADMIN],
        })
        done = storage.enqueue_task({
            "type": "article_extract",
            "payload": {"url": "https://example.com/done"},
            "user_ids": [ADMIN],
        })
        storage.complete_task(done)

        r = self.request(
            "POST", "/api/tasks/bulk",
            {"action": "retry", "task_ids": [failed_a, pending, done, "missing"]},
            cookie=cookie,
        )
        self.assertEqual(r.status, 403)
        r = self.request(
            "POST", "/api/tasks/bulk",
            {"action": "retry", "task_ids": [failed_a]},
            cookie=user_cookie, csrf=user_csrf,
        )
        self.assertEqual(r.status, 403)
        r = self.request(
            "POST", "/api/tasks/bulk",
            {"action": "retry", "task_ids": [failed_a, pending, done, "missing"]},
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(r.status, 200, r.body[:300])
        data = r.json
        self.assertTrue(data["ok"])
        self.assertEqual(data["action"], "retry")
        self.assertEqual(data["changed"], 2)
        by_id = {item["task_id"]: item for item in data["results"]}
        self.assertTrue(by_id[failed_a]["ok"])
        self.assertTrue(by_id[pending]["ok"])
        self.assertFalse(by_id[done]["ok"])
        self.assertFalse(by_id["missing"]["ok"])
        self.assertEqual(storage.get_task(failed_a)["status"], "pending")
        self.assertEqual(storage.get_task(failed_b)["status"], "failed")

        r = self.request(
            "POST", "/api/tasks/bulk",
            {"action": "dismiss", "task_ids": [failed_a, failed_b, pending]},
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertEqual(r.json["changed"], 3)
        for tid in (failed_a, failed_b, pending):
            self.assertIsNone(storage.get_task(tid))
        for bad in (
            {"action": "delete", "task_ids": [failed_a]},
            {"action": "retry", "task_ids": []},
            {"action": "retry", "task_ids": "nope"},
        ):
            r = self.request("POST", "/api/tasks/bulk", bad, cookie=cookie, csrf=csrf)
            self.assertEqual(r.status, 400, bad)


class TasksSummaryTests(ServerTestCase):
    def test_summary_view_omits_private_details_but_keeps_queue_shape(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        failed_id = storage.enqueue_task({
            "type": "podcast_transcribe",
            "payload": {
                "title": "Daily Briefing",
                "endpoint": "http://private-model.local:8081",
                "model": "secret-model",
                "audio_path": "/home/private/episode.mp3",
                "user_ids": [ADMIN],
            },
            "user_ids": [ADMIN],
        })
        storage.fail_task(failed_id, permanent=True, error="secret error from private-model.local")
        skipped_id = storage.enqueue_task({
            "type": "article_extract",
            "payload": {"url": "https://example.com/skip", "title": "Skip me"},
            "user_ids": [ADMIN],
        })
        storage.skip_task(skipped_id, error="paywalled")
        for trial in range(3):
            storage.enqueue_task({
                "type": "article_extract",
                "payload": {"url": f"https://example.com/retry-{trial}", "title": f"Retry {trial}"},
                "user_ids": [ADMIN],
            })
        full = self.request("GET", "/api/tasks", cookie=cookie)
        self.assertEqual(full.status, 200, full.body[:300])
        self.assertFalse(full.json.get("compact"))
        full_failed = next(t for t in full.json["tasks"] if t["id"] == failed_id)
        self.assertIn("secret error", full_failed["last_error"])
        self.assertIn("payload", full_failed)

        r = self.request("GET", "/api/tasks?view=summary", cookie=cookie)
        self.assertEqual(r.status, 200, r.body[:300])
        data = r.json
        self.assertTrue(data["compact"])
        self.assertEqual(data["summary"]["skipped"], 1)
        self.assertEqual(data["summary"]["failed"], 1)
        self.assertGreaterEqual(data["summary"]["active"], 3)
        self.assertNotIn(skipped_id, [t["id"] for t in data["tasks"]])
        summary_failed = next(t for t in data["tasks"] if t["id"] == failed_id)
        self.assertEqual(summary_failed["title"], "Daily Briefing")
        for key in ("payload", "last_error", "endpoint", "model", "audio_path",
                    "user_ids", "claimed_at", "diagnostic", "timeout_hint"):
            self.assertNotIn(key, summary_failed, key)
        raw = json.dumps(data)
        for secret in ("private-model.local", "secret-model", "/home/private/episode.mp3",
                       "secret error"):
            self.assertNotIn(secret, raw, secret)
        self.assertIn("worker", data)
        self.assertIn("refresh", data)
        self.assertIn("schedules", data)
        r = self.request("GET", "/api/tasks?compact=1", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertTrue(r.json["compact"])

    def test_compact_elapsed_keeps_larger_claimed_elapsed(self):
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        tid = storage.enqueue_task({
            "type": "article_extract",
            "payload": {"url": "https://example.com/running", "title": "Running task"},
            "user_ids": [ADMIN],
        })
        claimed = storage.claim_due_tasks(limit=10)
        self.assertIn(tid, [t["id"] for t in claimed])
        old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 20))
        with storage.locked_json(storage.backlog_path(), {"schema_version": 1, "tasks": []}) as (data, save):
            for task in data.get("tasks") or []:
                if task.get("id") == tid:
                    task["claimed_at"] = old_iso
                    save()
        storage.update_live_stage(tid, stage="extracting", elapsed_seconds=1.0)
        r = self.request("GET", "/api/tasks?view=summary", cookie=cookie)
        self.assertEqual(r.status, 200, r.body[:300])
        item = next(t for t in r.json["tasks"] if t["id"] == tid)
        self.assertGreaterEqual(item["elapsed_seconds"], 15.0)
        self.assertGreater(item["elapsed_seconds"], 1.0)


class RemoteImageBlockingTests(ServerTestCase):
    def test_block_remote_images_setting_roundtrip_and_edition_flag(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        r = self.request("GET", "/api/edition", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertFalse(r.json["block_remote_images"])
        r = self.request("POST", "/api/settings", {"block_remote_images": True},
                         cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertTrue(r.json["block_remote_images"])
        r = self.request("GET", "/api/settings", cookie=cookie)
        self.assertTrue(r.json["block_remote_images"])
        r = self.request("GET", "/api/edition", cookie=cookie)
        self.assertTrue(r.json["block_remote_images"])
        r = self.request("POST", "/api/settings", {"block_remote_images": "yes"},
                         cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 400)
        self.assertIn("Block remote article images", r.body.decode("utf-8"))
        r = self.request("POST", "/api/settings", {"block_remote_images": False},
                         cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200)
        self.assertFalse(r.json["block_remote_images"])


class PwaStaticTests(ServerTestCase):
    def test_manifest_and_service_worker_are_public_static_files(self):
        import json

        r = self.request("GET", "/manifest.webmanifest")
        self.assertEqual(r.status, 200)
        self.assertIn("application/manifest+json", r.header("Content-Type"))
        data = json.loads(r.body.decode("utf-8"))
        self.assertEqual(data["name"], "Daily Marrow+")
        r = self.request("GET", "/sw.js")
        self.assertEqual(r.status, 200)
        self.assertIn("javascript", r.header("Content-Type").lower())
        self.assertIn("DATA_PATHS", r.body.decode("utf-8"))


class FeedDiscoverApiTests(ServerTestCase):
    def test_feed_discover_auth_csrf_errors_and_results(self):
        from unittest import mock

        import feed_discover
        import security

        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        r = self.request("POST", "/api/feeds/discover", {"url": "https://example.com/"})
        self.assertEqual(r.status, 401)
        r = self.request("POST", "/api/feeds/discover", {"url": "https://example.com/"}, cookie=cookie)
        self.assertEqual(r.status, 403)
        r = self.request("POST", "/api/feeds/discover", {"url": "ftp://example.com/"}, cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 400)
        page = security.FetchResult(
            url="https://example.com/page", status=200,
            content_type="text/html",
            body=b'<link rel="alternate" type="application/rss+xml" title="RSS" href="/rss.xml">',
        )
        with mock.patch.object(feed_discover.security, "safe_fetch_url", return_value=page):
            r = self.request("POST", "/api/feeds/discover", {"url": "https://example.com/page"},
                             cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertEqual(r.json["feeds"][0]["url"], "https://example.com/rss.xml")
        self.assertEqual(r.json["feeds"][0]["title"], "RSS")
        with mock.patch.object(feed_discover.security, "safe_fetch_url",
                               side_effect=security.UnsafeURLError("private")):
            r = self.request("POST", "/api/feeds/discover", {"url": "http://127.0.0.1/"},
                             cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 400)
        with mock.patch.object(feed_discover.security, "safe_fetch_url",
                               side_effect=security.FetchError("offline")):
            r = self.request("POST", "/api/feeds/discover", {"url": "https://example.com/"},
                             cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 502)


class FeedHealthSettingsTests(ServerTestCase):
    def test_settings_view_includes_per_feed_health(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        url = "https://health.example/rss"
        r = self.request("POST", "/api/settings", {
            "sections": [{
                "id": "world", "title": "World", "kind": "news", "cap": 10,
                "feeds": [{"name": "Health Wire", "url": url, "max_age_hours": 48}],
            }],
        }, cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200, r.body[:300])
        storage.save_user_state(ADMIN, {
            "feed_health": {
                url: {
                    "ok": True, "error": None,
                    "last_checked_at": "2026-12-16T00:00:00Z",
                    "last_success_at": "2026-12-16T00:00:00Z",
                },
                "https://unused.example/rss": {"ok": False, "error": "ignored"},
            },
        })
        r = self.request("GET", "/api/settings", cookie=cookie)
        self.assertEqual(r.status, 200)
        health = r.json["feed_health"]
        self.assertEqual(list(health), [url])
        self.assertTrue(health[url]["ok"])
        self.assertEqual(health[url]["last_checked_at"], "2026-12-16T00:00:00Z")
        self.assertNotIn("https://unused.example/rss", health)


class ReadingRulesSettingsTests(ServerTestCase):
    def test_settings_roundtrip_and_validation_for_reading_rules(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        r = self.request("POST", "/api/settings", {
            "reading_rules": {
                "include": ["Climate", " climate ", "AI"],
                "exclude": ["Sponsored"],
                "muted_feeds": ["https://feed.example/rss"],
            },
        }, cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertEqual(r.json["reading_rules"], {
            "include": ["climate", "ai"],
            "exclude": ["sponsored"],
            "muted_feeds": ["https://feed.example/rss"],
        })
        r = self.request("GET", "/api/settings", cookie=cookie)
        self.assertEqual(r.json["reading_rules"]["include"], ["climate", "ai"])
        r = self.request("POST", "/api/settings", {"reading_rules": {"include": [123]}},
                         cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 400)
        r = self.request("POST", "/api/settings", {"reading_rules": "bad"},
                         cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 400)


class PodcastAudioStreamTests(ServerTestCase):
    def test_audio_stream_auth_range_and_path_safety(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="dm-audio-test-") as tmp:
            root = Path(tmp)
            (root / "Show").mkdir()
            audio_file = root / "Show" / "ep.mp3"
            audio_file.write_bytes(b"0123456789")
            sid = "a" * 64
            storage.write_podcast_sidecar(sid, {
                "schema_version": 1,
                "id": sid,
                "audio": {"relative_path": "Show/ep.mp3"},
                "transcription": {"status": "ok", "segments": [{"start": 0, "text": "hi"}]},
            })
            escape = "b" * 64
            storage.write_podcast_sidecar(escape, {
                "schema_version": 1, "id": escape,
                "audio": {"relative_path": "../secret.mp3"},
                "transcription": {"status": "ok", "segments": []},
            })
            self.write_edition(ADMIN, [
                {"id": "pod1", "kind": "podcast", "title": "Ep", "source": "Show",
                 "sidecar": {"type": "podcast", "id": sid, "status": "ok"}},
                {"id": "pod2", "kind": "podcast", "title": "Escape", "source": "Show",
                 "sidecar": {"type": "podcast", "id": escape, "status": "ok"}},
            ])
            with mock.patch.object(config, "ABS_LOCAL_MEDIA_DIR", root):
                import mimetypes
                self.assertEqual(mimetypes.guess_type("ep.m4b")[0], "audio/mp4")
                self.assertEqual(mimetypes.guess_type("ep.oga")[0], "audio/ogg")
                r = self.request("GET", f"/api/podcast/{sid}/audio")
                self.assertEqual(r.status, 401)
                cookie, _ = self.login(ADMIN, ADMIN_PW)
                user_cookie, _ = self.login(USER, USER_PW)
                r = self.request("GET", f"/api/podcast/{sid}/audio", cookie=user_cookie)
                self.assertEqual(r.status, 403)
                r = self.request("GET", f"/api/podcast/{sid}", cookie=cookie)
                self.assertEqual(r.status, 200)
                self.assertTrue(r.json.get("audio_streamable"))
                self.assertEqual(r.json.get("audio_stream_url"), f"/api/podcast/{sid}/audio")
                r = self.request("GET", f"/api/podcast/{sid}/audio", cookie=cookie)
                self.assertEqual(r.status, 200)
                self.assertEqual(r.body, b"0123456789")
                self.assertEqual(r.header("Accept-Ranges"), "bytes")
                self.assertEqual(r.header("Content-Type"), "audio/mpeg")
                self.assertEqual(r.header("Content-Length"), "10")
                r = self.request("GET", f"/api/podcast/{sid}/audio", cookie=cookie,
                                 headers={"Range": "bytes=2-5"})
                self.assertEqual(r.status, 206)
                self.assertEqual(r.body, b"2345")
                self.assertEqual(r.header("Content-Range"), "bytes 2-5/10")
                self.assertEqual(r.header("Content-Length"), "4")
                r = self.request("GET", f"/api/podcast/{sid}/audio", cookie=cookie,
                                 headers={"Range": "bytes=6-"})
                self.assertEqual(r.status, 206)
                self.assertEqual(r.body, b"6789")
                self.assertEqual(r.header("Content-Range"), "bytes 6-9/10")
                r = self.request("GET", f"/api/podcast/{sid}/audio", cookie=cookie,
                                 headers={"Range": "bytes=-3"})
                self.assertEqual(r.status, 206)
                self.assertEqual(r.body, b"789")
                self.assertEqual(r.header("Content-Range"), "bytes 7-9/10")
                r = self.request("GET", f"/api/podcast/{sid}/audio", cookie=cookie,
                                 headers={"Range": "bytes=20-30"})
                self.assertEqual(r.status, 416)
                self.assertEqual(r.header("Content-Range"), "bytes */10")
                r = self.request("GET", f"/api/podcast/{escape}/audio", cookie=cookie)
                self.assertEqual(r.status, 404)
                r = self.request("GET", "/api/podcast/bad-id/audio", cookie=cookie)
                self.assertEqual(r.status, 404)


class ReaderNotesExportTests(ServerTestCase):
    def test_notes_api_bookmark_note_persistence_and_validation(self):
        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        url = "https://news.example/noted-story"
        r = self.request("GET", "/api/notes?url=" + url)
        self.assertEqual(r.status, 401)
        r = self.request("GET", "/api/notes?url=" + url, cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertIsNone(r.json["item"])
        r = self.request("POST", "/api/state/note",
                         {"url": url, "note": "My note", "bookmark": True}, cookie=cookie)
        self.assertEqual(r.status, 403)
        r = self.request("POST", "/api/state/note",
                         {"url": url, "note": "My note\nline two", "bookmark": True},
                         cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertEqual(r.json["item"]["note"], "My note\nline two")
        self.assertTrue(r.json["item"]["bookmark"])
        r = self.request("GET", "/api/notes?url=" + url, cookie=cookie)
        self.assertEqual(r.json["item"]["note"], "My note\nline two")
        r = self.request("GET", "/api/notes", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertEqual(len(r.json["items"]), 1)
        r = self.request("POST", "/api/state/note",
                         {"url": url, "bookmark": False}, cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200)
        self.assertFalse(r.json["item"]["bookmark"])
        self.assertEqual(r.json["item"]["note"], "My note\nline two")
        r = self.request("POST", "/api/state/note",
                         {"url": url, "note": "", "bookmark": False}, cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200)
        self.assertIsNone(r.json["item"])
        for bad in (
            {"url": "ftp://example.com/x", "note": "n"},
            {"url": url, "note": "x" * 4001},
            {"url": url, "bookmark": "yes"},
            {"url": url},
            {"url": url, "sidecar_id": "0" * 64, "note": "x"},
        ):
            r = self.request("POST", "/api/state/note", bad, cookie=cookie, csrf=csrf)
            self.assertEqual(r.status, 400, bad)
        r = self.request("GET", "/api/notes?limit=0", cookie=cookie)
        self.assertEqual(r.status, 400)

    def test_saved_export_json_and_markdown(self):
        import json

        cookie, csrf = self.login(ADMIN, ADMIN_PW)
        url = "https://news.example/export-story"
        sid = storage.article_sidecar_id(url)
        storage.write_article_sidecar(sid, {
            "schema_version": 1, "id": sid, "canonical_url": url,
            "title": "Export Story",
            "provenance": {"status": "ok", "extractor": "test", "word_count": 3},
            "body_text": "Export body text.",
            "body_html": "<p>Export body text.</p>",
        })
        storage.set_user_saved(ADMIN, sid, {
            "url": url, "title": "Export Story", "source": "Wire",
            "saved_at": "2026-12-16T00:00:00Z", "tags": ["work"],
        }, saved=True)
        r = self.request("POST", "/api/state/note",
                         {"url": url, "note": "Keep this note", "bookmark": True},
                         cookie=cookie, csrf=csrf)
        self.assertEqual(r.status, 200, r.body[:200])
        r = self.request("GET", "/api/saved/export?format=json")
        self.assertEqual(r.status, 401)
        r = self.request("GET", "/api/saved/export?format=json", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertIn("application/json", r.header("Content-Type"))
        self.assertIn("attachment;", r.header("Content-Disposition"))
        self.assertIn(".json", r.header("Content-Disposition"))
        payload = json.loads(r.body.decode("utf-8"))
        self.assertEqual(payload["count"], 1)
        item = payload["items"][0]
        self.assertEqual(item["title"], "Export Story")
        self.assertEqual(item["tags"], ["work"])
        self.assertEqual(item["note"], "Keep this note")
        self.assertTrue(item["bookmark"])
        self.assertEqual(item["body_text"], "Export body text.")
        r = self.request("GET", "/api/saved/export?format=markdown", cookie=cookie)
        self.assertEqual(r.status, 200)
        self.assertIn("text/markdown", r.header("Content-Type"))
        self.assertIn(".md", r.header("Content-Disposition"))
        text = r.body.decode("utf-8")
        for token in ("Export Story", url, "work", "Keep this note", "Export body text."):
            self.assertIn(token, text)
        r = self.request("GET", "/api/saved/export?format=opml", cookie=cookie)
        self.assertEqual(r.status, 400)


class BackupApiTests(ServerTestCase):
    def test_admin_backup_download_and_authorization(self):
        import io
        import tarfile

        user_cookie, _ = self.login(USER, USER_PW)
        r = self.request("GET", "/api/admin/backup", cookie=user_cookie)
        self.assertEqual(r.status, 403)
        r = self.request("GET", "/api/admin/backup")
        self.assertEqual(r.status, 401)
        cookie, _ = self.login(ADMIN, ADMIN_PW)
        r = self.request("GET", "/api/admin/backup", cookie=cookie)
        self.assertEqual(r.status, 200, r.body[:200])
        self.assertEqual(r.header("Content-Type"), "application/gzip")
        self.assertIn("daily-marrow-backup-", r.header("Content-Disposition"))
        with tarfile.open(fileobj=io.BytesIO(r.body), mode="r:gz") as tf:
            names = tf.getnames()
        self.assertIn("users.json", names)
        self.assertNotIn("search.db", names)


class ObservabilityServerTests(ServerTestCase):
    def test_readyz_request_id_and_admin_audit(self):
        r = self.request("GET", "/readyz")
        self.assertEqual(r.status, 503)
        self.assertIn("worker", r.json["checks"])
        self.assertTrue(r.header("X-Request-ID"))
        raw = r.body.decode("utf-8")
        for leaked in (str(NEWS_DIR), "free_mb", "stale_running", "age_seconds"):
            self.assertNotIn(leaked, raw)
        self.assertIsInstance(r.json["checks"]["worker"], bool)

        storage.write_worker_status({
            "last_heartbeat_at": storage.now_iso(), "pid": 1, "mode": "daemon"
        })
        r = self.request("GET", "/readyz")
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertTrue(r.json["ok"])

        r = self.request("POST", "/login", {"username": ADMIN, "password": "wrong-password"})
        self.assertEqual(r.status, 401)
        cookie, _csrf = self.login(ADMIN, ADMIN_PW)
        user_cookie, _ = self.login(USER, USER_PW)
        r = self.request("GET", "/api/admin/audit?limit=20", cookie=user_cookie)
        self.assertEqual(r.status, 403)
        r = self.request("GET", "/api/admin/audit?limit=20", cookie=cookie)
        self.assertEqual(r.status, 200, r.body[:300])
        events = [item.get("event") for item in r.json["items"]]
        self.assertIn("login", events)
        self.assertIn("login_failed", events)
        path = NEWS_DIR / "audit.log"
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        r = self.request("GET", "/api/admin/audit?limit=0", cookie=cookie)
        self.assertEqual(r.status, 400)
