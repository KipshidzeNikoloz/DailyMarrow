"""Offline API tests for saved articles, archive browsing, and library reader access."""

from __future__ import annotations

import http.client
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import _support as T  # noqa: E402

import auth  # noqa: E402
import config  # noqa: E402
import storage  # noqa: E402

SERVER = None
PORT = 0
NEWS_DIR = Path(tempfile.gettempdir())
ADMIN = "alice"
ADMIN_PW = "test-admin-password-1"
USER = "bob"
USER_PW = "test-user-password-2"


def setUpModule():
    global SERVER, PORT, NEWS_DIR
    auth.PBKDF2_ITERATIONS = 10_000
    auth._VAULT_ITERATIONS = 10_000
    NEWS_DIR = Path(tempfile.mkdtemp(prefix="dm-library-test-"))
    config.NEWS_DIR = NEWS_DIR
    config.STATIC_DIR = ROOT
    config.MARROW_SECRET_KEY = "library-test-secret-key-0123456789abcdef"
    config.COOKIE_SECURE = False
    config.LOGIN_RATE_PER_MINUTE = 1000
    if hasattr(T.server, "reset_runtime_state"):
        T.server.reset_runtime_state()
    auth.create_user(ADMIN, ADMIN_PW, role="admin")
    auth.create_user(USER, USER_PW, role="user")
    SERVER = T.server.ThreadingServer(("127.0.0.1", 0), T.server.Handler)
    PORT = SERVER.server_address[1]
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()


def tearDownModule():
    global SERVER
    if SERVER is not None:
        SERVER.shutdown()
        SERVER.server_close()
        SERVER = None
    if NEWS_DIR.exists():
        shutil.rmtree(NEWS_DIR, ignore_errors=True)


def request(method, path, body=None, headers=None, cookie=""):
    hdrs = dict(headers or {})
    if cookie:
        hdrs["Cookie"] = cookie
    payload = None
    if isinstance(body, (dict, list)):
        payload = json.dumps(body)
        hdrs.setdefault("Content-Type", "application/json")
    elif isinstance(body, str):
        payload = body
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
    try:
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        data = json.loads(raw.decode("utf-8")) if raw else None
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


def login(username, password):
    status, headers, data = request("POST", "/login", {"username": username, "password": password})
    assert status == 200 and data and data.get("ok"), (status, data)
    return headers.get("Set-Cookie", "").split(";", 1)[0], data["csrf"]


def article_sidecar(url, *, title="Story title", body="Full story text " * 20):
    sid = storage.article_sidecar_id(url)
    storage.write_article_sidecar(sid, {
        "schema_version": 1,
        "id": sid,
        "canonical_url": storage.canonicalize_url(url),
        "final_url": url,
        "title": title,
        "body_text": body,
        "body_html": "<p>" + body + "</p>",
        "provenance": {"status": "ok", "extractor": "test", "word_count": len(body.split())},
    })
    return sid


def seed_edition(uid, url, sid, title="Story title"):
    storage.save_user_edition(uid, {
        "schema_version": 2,
        "edition_id": "2026-12-15T00:00:00Z",
        "sections": [{
            "id": "world", "title": "World", "kind": "news",
            "items": [{
                "id": "art_" + sid[:12], "kind": "article", "title": title,
                "source": "Wire", "source_feed_url": "https://feed.example/rss",
                "canonical_url": storage.canonicalize_url(url),
                "published_at": "2026-12-15T00:00:00Z",
                "reader": True,
                "sidecar": {"type": "article", "id": sid, "status": "ok"},
            }],
        }],
        "feed_errors": [],
        "curated": {"title": "Watch & Listen", "items": []},
    })


class LibraryApiTests(unittest.TestCase):
    def setUp(self):
        # Each test gets its own clean news directory contents under the server's NEWS_DIR.
        for child in NEWS_DIR.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
        auth.create_user(ADMIN, ADMIN_PW, role="admin")
        auth.create_user(USER, USER_PW, role="user")

    def test_save_unsave_and_list_saved_article(self):
        cookie, csrf = login(ADMIN, ADMIN_PW)
        url = "https://news.example/save-me"
        sid = article_sidecar(url)
        seed_edition(ADMIN, url, sid)
        status, _h, data = request("POST", "/api/state/saved", {"url": url, "saved": True}, cookie=cookie)
        self.assertEqual(status, 403)  # CSRF required
        status, _h, data = request("POST", "/api/state/saved", {"url": url, "saved": True},
                                   headers={"X-CSRF-Token": csrf}, cookie=cookie)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertTrue(data["saved"])
        self.assertEqual(data["item"]["sidecar_id"], sid)
        self.assertEqual(data["item"]["status"], "ok")
        self.assertEqual(data["item"]["source"], "Wire")

        status, _h, saved = request("GET", "/api/saved", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual([it["sidecar_id"] for it in saved["items"]], [sid])

        status, _h, data = request("POST", "/api/state/saved", {"sidecar_id": sid, "saved": False},
                                   headers={"X-CSRF-Token": csrf}, cookie=cookie)
        self.assertEqual(status, 200, data)
        self.assertFalse(data["saved"])
        self.assertEqual(data["total"], 0)
        self.assertNotIn("items", data)

    def test_save_rejects_other_users_article_and_bad_input(self):
        cookie, csrf = login(ADMIN, ADMIN_PW)
        other_url = "https://news.example/other"
        other_sid = article_sidecar(other_url)
        self.assertTrue(storage.article_sidecar_path(other_sid).is_file())
        status, _h, data = request("POST", "/api/state/saved", {"url": other_url, "saved": True},
                                   headers={"X-CSRF-Token": csrf}, cookie=cookie)
        self.assertEqual(status, 404)
        status, _h, data = request("POST", "/api/state/saved", {"url": other_url, "saved": "yes"},
                                   headers={"X-CSRF-Token": csrf}, cookie=cookie)
        self.assertEqual(status, 400)

    def test_archive_list_filter_pagination_and_clear(self):
        cookie, csrf = login(ADMIN, ADMIN_PW)
        entries = {}
        for idx in range(3):
            url = f"https://news.example/archive-{idx}"
            sid = article_sidecar(url, title=f"Archived story {idx}")
            entries[sid] = {
                "url": url, "title": f"Archived story {idx}", "source": f"Source {idx}",
                "published_at": f"2026-12-1{idx}T00:00:00Z",
            }
        storage.merge_user_archive(ADMIN, entries)
        status, _h, data = request("GET", "/api/archive?limit=2&offset=0", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 3)
        self.assertEqual(len(data["items"]), 2)
        status, _h, filtered = request("GET", "/api/archive?q=source+2", cookie=cookie)
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(filtered["items"][0]["source"], "Source 2")
        status, _h, data = request("GET", "/api/archive?limit=500", cookie=cookie)
        self.assertEqual(status, 400)
        status, _h, data = request("POST", "/api/archive/clear", {},
                                   headers={"X-CSRF-Token": csrf}, cookie=cookie)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["removed"], 3)
        self.assertEqual(storage.load_user_archive(ADMIN), {})

    def test_saved_rejects_mismatched_sidecar_id_and_url_idor(self):
        admin_cookie, admin_csrf = login(ADMIN, ADMIN_PW)
        bob_cookie, bob_csrf = login(USER, USER_PW)
        victim_url = "https://news.example/victim-story"
        own_url = "https://news.example/own-story"
        victim_sid = article_sidecar(victim_url)
        own_sid = article_sidecar(own_url)
        seed_edition(USER, victim_url, victim_sid)
        seed_edition(ADMIN, own_url, own_sid)
        status, _h, data = request(
            "POST", "/api/state/saved",
            {"sidecar_id": victim_sid, "url": own_url, "saved": True},
            headers={"X-CSRF-Token": admin_csrf}, cookie=admin_cookie,
        )
        self.assertEqual(status, 400, data)
        status, _h, data = request("GET", "/api/saved", cookie=admin_cookie)
        self.assertEqual(data["items"], [])
        status, _h, _data = request("GET", f"/api/article/{victim_sid}", cookie=admin_cookie)
        self.assertEqual(status, 403)
        # Also cannot target another user's sidecar by id alone.
        status, _h, data = request(
            "POST", "/api/state/saved",
            {"sidecar_id": victim_sid, "saved": True},
            headers={"X-CSRF-Token": admin_csrf}, cookie=admin_cookie,
        )
        self.assertEqual(status, 404, data)
        # Victim can still save their own story normally.
        status, _h, data = request(
            "POST", "/api/state/saved",
            {"url": victim_url, "saved": True},
            headers={"X-CSRF-Token": bob_csrf}, cookie=bob_cookie,
        )
        self.assertEqual(status, 200, data)

    def test_read_extracts_archived_article_missing_sidecar(self):
        cookie, _csrf = login(ADMIN, ADMIN_PW)
        url = "https://news.example/archive-no-sidecar"
        sid = storage.article_sidecar_id(url)
        storage.merge_user_archive(ADMIN, {sid: {"url": url, "title": "Archived only"}})
        fake_sidecar = {
            "schema_version": 1,
            "id": sid,
            "canonical_url": storage.canonicalize_url(url),
            "final_url": url,
            "title": "Archived only",
            "body_text": "Archived full text from extraction.",
            "body_html": "<p>Archived full text from extraction.</p>",
            "provenance": {"status": "ok", "extractor": "test", "word_count": 5},
        }
        with mock.patch.object(T.server.extractor, "extract_article", return_value=fake_sidecar):
            status, _h, data = request("GET", "/read?url=" + quote(url, safe=""), cookie=cookie)
        self.assertEqual(status, 200, data)
        self.assertTrue(data.get("ok"))
        self.assertTrue(storage.article_sidecar_path(sid).is_file())
        status, _h, sidecar = request("GET", f"/api/article/{sid}", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(sidecar["id"], sid)
        status, _h, listed = request("GET", "/api/archive", cookie=cookie)
        self.assertEqual(listed["items"][0]["status"], "ok")

    def test_saved_endpoint_paginates_metadata_before_reading_sidecars(self):
        cookie, _csrf = login(ADMIN, ADMIN_PW)
        entries = {}
        for idx in range(3):
            url = f"https://news.example/saved-{idx}"
            sid = article_sidecar(url, title=f"Saved {idx}")
            entries[sid] = {
                "url": url, "title": f"Saved {idx}",
                "saved_at": f"2026-12-1{idx}T00:00:00Z",
            }
        storage.save_user_saved(ADMIN, entries)
        status, _h, data = request("GET", "/api/saved?limit=1&offset=1", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 3)
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["title"], "Saved 1")

    def test_library_sort_tag_filter_tag_updates_clear_and_counts(self):
        cookie, csrf = login(ADMIN, ADMIN_PW)
        urls = {
            "alpha": "https://news.example/alpha",
            "beta": "https://news.example/beta",
            "gamma": "https://news.example/gamma",
        }
        sids = {k: storage.article_sidecar_id(u) for k, u in urls.items()}
        storage.save_user_saved(ADMIN, {
            sids["alpha"]: {"url": urls["alpha"], "title": "Alpha", "saved_at": "2026-12-10T00:00:00Z"},
            sids["beta"]: {"url": urls["beta"], "title": "Beta", "saved_at": "2026-12-12T00:00:00Z"},
            sids["gamma"]: {"url": urls["gamma"], "title": "Gamma", "saved_at": "2026-12-11T00:00:00Z"},
        })
        status, _h, data = request("GET", "/api/saved?sort=title", cookie=cookie)
        self.assertEqual(status, 200, data)
        self.assertEqual([i["title"] for i in data["items"]], ["Alpha", "Beta", "Gamma"])
        status, _h, data = request("GET", "/api/saved?sort=oldest", cookie=cookie)
        self.assertEqual([i["title"] for i in data["items"]], ["Alpha", "Gamma", "Beta"])
        status, _h, data = request("GET", "/api/saved?sort=recent", cookie=cookie)
        self.assertEqual([i["title"] for i in data["items"]], ["Beta", "Gamma", "Alpha"])
        status, _h, data = request("GET", "/api/saved?sort=bad", cookie=cookie)
        self.assertEqual(status, 400)

        status, _h, _data = request(
            "POST", "/api/state/tags",
            {"library": "saved", "sidecar_id": sids["alpha"], "tags": ["work"]},
            cookie=cookie,
        )
        self.assertEqual(status, 403)
        status, _h, data = request(
            "POST", "/api/state/tags",
            {"library": "saved", "sidecar_id": sids["alpha"], "tags": ["Work", " work ", "long read"]},
            headers={"X-CSRF-Token": csrf}, cookie=cookie,
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(data["tags"], ["work", "long read"])
        self.assertEqual(data["item"]["tags"], ["work", "long read"])
        status, _h, data = request("GET", "/api/saved?tag=work", cookie=cookie)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["items"][0]["title"], "Alpha")
        self.assertEqual(data["items"][0]["tags"], ["work", "long read"])
        status, _h, data = request("GET", "/api/saved?q=long+read", cookie=cookie)
        self.assertEqual(data["total"], 1)
        status, _h, _data = request(
            "POST", "/api/state/tags",
            {"sidecar_id": sids["alpha"], "tags": ["bad/char"]},
            headers={"X-CSRF-Token": csrf}, cookie=cookie,
        )
        self.assertEqual(status, 400)
        status, _h, _data = request(
            "POST", "/api/state/tags",
            {"sidecar_id": "0" * 64, "tags": ["work"]},
            headers={"X-CSRF-Token": csrf}, cookie=cookie,
        )
        self.assertEqual(status, 404)

        archive_sid = storage.article_sidecar_id("https://news.example/archive-tagged")
        storage.merge_user_archive(ADMIN, {
            archive_sid: {"url": "https://news.example/archive-tagged",
                          "title": "Archive Tagged", "tags": ["work"],
                          "archived_at": "2026-12-09T00:00:00Z"},
            storage.article_sidecar_id("https://news.example/archive-plain"): {
                "url": "https://news.example/archive-plain", "title": "Archive Plain",
                "archived_at": "2026-12-08T00:00:00Z",
            },
        })
        status, _h, data = request("GET", "/api/archive?tag=work&sort=title", cookie=cookie)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["all_total"], 2)
        self.assertEqual(data["items"][0]["title"], "Archive Tagged")
        status, _h, settings = request("GET", "/api/settings", cookie=cookie)
        self.assertEqual(settings["storage_counts"], {"saved": 3, "archive": 2})
        status, _h, cleared = request(
            "POST", "/api/archive/clear", {}, headers={"X-CSRF-Token": csrf}, cookie=cookie,
        )
        self.assertEqual(status, 200, cleared)
        self.assertEqual(cleared["removed"], 2)
        status, _h, settings = request("GET", "/api/settings", cookie=cookie)
        self.assertEqual(settings["storage_counts"]["archive"], 0)

    def test_saved_endpoint_defaults_to_bounded_pages_and_caps_limit(self):
        cookie, _csrf = login(ADMIN, ADMIN_PW)
        entries = {}
        for idx in range(55):
            url = f"https://news.example/many-{idx}"
            sid = storage.article_sidecar_id(url)
            entries[sid] = {"url": url, "title": f"Saved {idx}",
                            "saved_at": f"2026-12-{(idx % 28) + 1:02d}T00:00:00Z"}
        storage.save_user_saved(ADMIN, entries)
        status, _h, first = request("GET", "/api/saved", cookie=cookie)
        self.assertEqual(status, 200, first)
        self.assertEqual(first["limit"], 50)
        self.assertEqual(first["offset"], 0)
        self.assertEqual(first["total"], 55)
        self.assertEqual(len(first["items"]), 50)
        self.assertTrue(first["has_more"])
        status, _h, second = request("GET", "/api/saved?offset=50", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(len(second["items"]), 5)
        self.assertFalse(second["has_more"])
        status, _h, data = request("GET", "/api/saved?limit=500", cookie=cookie)
        self.assertEqual(status, 400)
        status, _h, data = request("GET", "/api/archive?limit=500", cookie=cookie)
        self.assertEqual(status, 400)

    def test_reader_sidecar_access_includes_archive_and_saved_only_for_owner(self):
        cookie, csrf = login(ADMIN, ADMIN_PW)
        bob_cookie, _bob_csrf = login(USER, USER_PW)
        url = "https://news.example/archived-read"
        sid = article_sidecar(url)
        storage.merge_user_archive(ADMIN, {sid: {"url": url, "title": "Archived read"}})
        status, _h, sidecar = request("GET", f"/api/article/{sid}", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(sidecar["id"], sid)
        status, _h, _data = request("GET", f"/api/article/{sid}", cookie=bob_cookie)
        self.assertEqual(status, 403)
        # Bob can save it only if it is in his own edition/archive; seed his edition.
        seed_edition(USER, url, sid)
        status, _h, data = request("POST", "/api/state/saved", {"url": url, "saved": True},
                                   headers={"X-CSRF-Token": _bob_csrf}, cookie=bob_cookie)
        self.assertEqual(status, 200, data)
        status, _h, _sidecar = request("GET", f"/api/article/{sid}", cookie=bob_cookie)
        self.assertEqual(status, 200)


class SearchApiTests(unittest.TestCase):
    def setUp(self):
        for child in NEWS_DIR.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
        auth.create_user(ADMIN, ADMIN_PW, role="admin")
        auth.create_user(USER, USER_PW, role="user")

    def test_search_scopes_ranking_snippets_and_rebuild_privacy(self):
        cookie, csrf = login(ADMIN, ADMIN_PW)
        bob_cookie, bob_csrf = login(USER, USER_PW)
        urls = {
            "edition": "https://news.example/climate-edition",
            "archive": "https://news.example/climate-archive",
            "saved": "https://news.example/climate-saved",
            "bob": "https://news.example/climate-bob",
        }
        sids = {}
        for label, url in urls.items():
            title = "Climate headline" if label == "edition" else f"Story {label}"
            sids[label] = article_sidecar(url, title=title, body=f"Unique body about climate and oceans for {label}.")
        seed_edition(ADMIN, urls["edition"], sids["edition"], title="Climate headline")
        storage.merge_user_archive(ADMIN, {
            sids["archive"]: {"url": urls["archive"], "title": "Archive climate", "source": "Wire"},
        })
        storage.set_user_saved(ADMIN, sids["saved"], {
            "url": urls["saved"], "title": "Saved climate", "source": "Wire",
        }, saved=True)
        seed_edition(USER, urls["bob"], sids["bob"], title="Bob climate")

        status, headers, data = request("GET", "/api/search?q=climate", cookie=cookie)
        self.assertEqual(status, 200, data)
        ids = [it["sidecar_id"] for it in data["items"]]
        self.assertEqual(data["total"], 3)
        self.assertEqual(set(ids), {sids["edition"], sids["archive"], sids["saved"]})
        self.assertEqual(ids[0], sids["edition"])  # title weight ranks first
        first = data["items"][0]
        self.assertIn("climate", first["snippet"].lower())
        self.assertTrue(first["in_edition"])
        self.assertNotIn(sids["bob"], ids)

        for scope, expected in (
            ("edition", {sids["edition"]}),
            ("archive", {sids["archive"]}),
            ("saved", {sids["saved"]}),
        ):
            status, _, scoped = request("GET", f"/api/search?q=climate&scope={scope}", cookie=cookie)
            self.assertEqual(status, 200)
            self.assertEqual({it["sidecar_id"] for it in scoped["items"]}, expected)

        status, _, bob_data = request("GET", "/api/search?q=climate", cookie=bob_cookie)
        self.assertEqual(status, 200)
        self.assertEqual([it["sidecar_id"] for it in bob_data["items"]], [sids["bob"]])

        # Removing the index DB rebuilds cleanly on the next search.
        from pathlib import Path as _Path
        db = _Path(NEWS_DIR) / "search.db"
        for suffix in ("", "-wal", "-shm"):
            p = _Path(str(db) + suffix)
            if p.exists():
                p.unlink()
        status, _, rebuilt = request("GET", "/api/search?q=oceans", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(rebuilt["total"], 3)

        status, _, bad = request("GET", "/api/search?q=climate&scope=nope", cookie=cookie)
        self.assertEqual(status, 400)
        status, _, empty = request("GET", "/api/search?q=", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(empty["items"], [])


    def test_search_indexes_podcast_title_digest_and_transcript(self):
        cookie, _csrf = login(ADMIN, ADMIN_PW)
        bob_cookie, _ = login(USER, USER_PW)
        sid = "e" * 64
        storage.write_podcast_sidecar(sid, {
            "schema_version": 1, "id": sid,
            "canonical_url": "https://abs.example/item/li/ep1",
            "title": "Grid episode", "source": "Show One",
            "abs": {"episode_title": "Grid episode", "show_title": "Show One",
                    "description": "Show notes about electricity markets."},
            "audio": {"relative_path": "Show/ep.mp3", "sha256": "abc123"},
            "transcription": {
                "status": "ok", "model": "m",
                "segments": [{"start": 1, "end": 4, "text": "Battery storage breakthrough in Europe."}],
                "full_text": "Battery storage breakthrough in Europe.",
            },
            "digest": {
                "status": "ok",
                "executive_summary": "Grid batteries expand quickly.",
                "takeaways": ["Storage growth accelerates"],
                "highlights": [{"start_sec": 1, "end_sec": 4, "title": "Battery",
                                "summary": "Breakthrough", "quote": "Battery storage breakthrough"}],
            },
        })
        storage.save_user_edition(ADMIN, {
            "schema_version": 2,
            "sections": [{
                "id": "podcasts", "kind": "podcasts", "title": "Podcasts",
                "items": [{
                    "id": "ep1", "kind": "podcast", "title": "Grid episode", "source": "Show One",
                    "canonical_url": "https://abs.example/item/li/ep1",
                    "sidecar": {"type": "podcast", "id": sid, "status": "ok"},
                }],
            }],
        })
        for query in ("battery", "Storage growth", "Grid episode", "electricity markets"):
            status, _h, data = request("GET", "/api/search?q=" + query.replace(" ", "+"), cookie=cookie)
            self.assertEqual(status, 200, data)
            self.assertEqual(data["total"], 1, query)
            item = data["items"][0]
            self.assertEqual(item["sidecar_id"], sid)
            self.assertEqual(item["kind"], "podcast")
            self.assertEqual(item["title"], "Grid episode")
            self.assertEqual(item["source"], "Show One")
            self.assertTrue(item["in_edition"])
            self.assertFalse(item["in_archive"])
            self.assertFalse(item["in_saved"])
            self.assertTrue(item["snippet"])
        status, _h, data = request("GET", "/api/search?q=battery&scope=archive", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 0)
        status, _h, data = request("GET", "/api/search?q=battery", cookie=bob_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 0)

    def test_search_migrates_old_articles_schema_to_kind_column(self):
        cookie, _csrf = login(ADMIN, ADMIN_PW)
        url = "https://news.example/legacy-index"
        sid = article_sidecar(url, title="Legacy schema story", body="Volcano eruption body text.")
        seed_edition(ADMIN, url, sid, title="Legacy schema story")
        db = Path(NEWS_DIR) / "search.db"
        conn = sqlite3.connect(str(db))
        conn.executescript(
            "CREATE TABLE articles (sid TEXT PRIMARY KEY, url TEXT NOT NULL DEFAULT '', "
            "title TEXT NOT NULL DEFAULT '', body_text TEXT NOT NULL DEFAULT '', "
            "summary TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '', "
            "mtime_ns INTEGER NOT NULL DEFAULT 0);"
            "CREATE VIRTUAL TABLE articles_fts USING fts5("
            "sid UNINDEXED, title, body_text, summary, tokenize='unicode61');"
            "CREATE TABLE user_articles (uid TEXT NOT NULL, sid TEXT NOT NULL, origin TEXT NOT NULL, "
            "PRIMARY KEY (uid, sid, origin));"
        )
        conn.commit()
        conn.close()
        status, _h, data = request("GET", "/api/search?q=volcano", cookie=cookie)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["items"][0]["kind"], "article")
        conn = sqlite3.connect(str(db))
        cols = [row[1] for row in conn.execute("PRAGMA table_info(articles)").fetchall()]
        conn.close()
        self.assertIn("kind", cols)

    def test_search_indexes_missing_sidecar_metadata_and_secures_db_files(self):
        cookie, _csrf = login(ADMIN, ADMIN_PW)
        url = "https://news.example/archived-metadata-only"
        sid = storage.article_sidecar_id(url)
        storage.merge_user_archive(ADMIN, {
            sid: {"url": url, "title": "Unique archived metadata title", "source": "Archived Wire"},
        })
        status, _h, data = request(
            "GET", "/api/search?q=archived+metadata&scope=archive", cookie=cookie
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["items"][0]["sidecar_id"], sid)
        self.assertEqual(data["items"][0]["status"], "missing")
        db = Path(NEWS_DIR) / "search.db"
        self.assertTrue(db.is_file())
        self.assertEqual(db.stat().st_mode & 0o777, 0o600)
        for suffix in ("-wal", "-shm"):
            extra = Path(str(db) + suffix)
            if extra.exists():
                self.assertEqual(extra.stat().st_mode & 0o777, 0o600, extra.name)

        # Once extraction writes the sidecar, search upgrades from metadata to full text.
        article_sidecar(url, title="Extracted archived title", body="Fresh body about volcanoes.")
        status, _h, data = request("GET", "/api/search?q=volcanoes", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(data["items"][0]["sidecar_id"], sid)
        self.assertEqual(data["items"][0]["status"], "ok")

if __name__ == "__main__":
    unittest.main()

