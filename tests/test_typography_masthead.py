"""Tests for the editorial typography, semantic tokens, masthead and login polish."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import _support as T  # noqa: E402

import auth  # noqa: E402
import config  # noqa: E402

INLINE_SCRIPT_RE = re.compile(rb"<script>(.*?)</script>", re.DOTALL)
SERVER = None
PORT = 0
NEWS_DIR: Path = Path(tempfile.gettempdir())
_ORIG: dict[str, Any] = {}
ADMIN = "typography-admin"
ADMIN_PW = "test-admin-password-1"


class Resp:
    def __init__(self, status: int, headers: list[tuple[str, str]], body: bytes):
        self.status = status
        self.headers = headers
        self.body = body
        try:
            self.json: Any = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.json = None

    def header(self, name: str, default: str = "") -> str:
        for key, value in self.headers:
            if key.lower() == name.lower():
                return value
        return default


def request(
    method: str,
    path: str,
    body: Any = None,
    *,
    headers: dict[str, str] | None = None,
    cookie: str = "",
) -> Resp:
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
        return Resp(resp.status, list(resp.getheaders()), resp.read())
    finally:
        conn.close()


def expected_script_hashes(data: bytes) -> list[str]:
    return [
        base64.b64encode(
            hashlib.sha256(
                match.group(1).replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            ).digest()
        ).decode()
        for match in INLINE_SCRIPT_RE.finditer(data)
    ]


def setUpModule() -> None:
    global SERVER, PORT, NEWS_DIR
    _ORIG.update(
        PBKDF2_ITERATIONS=auth.PBKDF2_ITERATIONS,
        VAULT_ITERATIONS=auth._VAULT_ITERATIONS,
        NEWS_DIR=config.NEWS_DIR,
        STATIC_DIR=config.STATIC_DIR,
        MARROW_SECRET_KEY=config.MARROW_SECRET_KEY,
        COOKIE_SECURE=config.COOKIE_SECURE,
        LOGIN_RATE_PER_MINUTE=config.LOGIN_RATE_PER_MINUTE,
    )
    auth.PBKDF2_ITERATIONS = 10_000
    auth._VAULT_ITERATIONS = 10_000
    NEWS_DIR = Path(tempfile.mkdtemp(prefix="dm-typography-test-"))
    config.NEWS_DIR = NEWS_DIR
    config.STATIC_DIR = ROOT
    config.MARROW_SECRET_KEY = "typography-test-secret-key-0123456789abcdef"
    config.COOKIE_SECURE = False
    config.LOGIN_RATE_PER_MINUTE = 1000
    if hasattr(T.server, "reset_runtime_state"):
        T.server.reset_runtime_state()
    auth.create_user(ADMIN, ADMIN_PW, role="admin")
    SERVER = T.server.ThreadingServer(("127.0.0.1", 0), T.server.Handler)
    PORT = SERVER.server_address[1]
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()


def tearDownModule() -> None:
    global SERVER
    if SERVER is not None:
        SERVER.shutdown()
        SERVER.server_close()
        SERVER = None
    if NEWS_DIR.exists():
        shutil.rmtree(NEWS_DIR, ignore_errors=True)
    auth.PBKDF2_ITERATIONS = _ORIG["PBKDF2_ITERATIONS"]
    auth._VAULT_ITERATIONS = _ORIG["VAULT_ITERATIONS"]
    config.NEWS_DIR = _ORIG["NEWS_DIR"]
    config.STATIC_DIR = _ORIG["STATIC_DIR"]
    config.MARROW_SECRET_KEY = _ORIG["MARROW_SECRET_KEY"]
    config.COOKIE_SECURE = _ORIG["COOKIE_SECURE"]
    config.LOGIN_RATE_PER_MINUTE = _ORIG["LOGIN_RATE_PER_MINUTE"]


class TypographyMastheadTests(unittest.TestCase):
    def login_cookie(self) -> str:
        r = request(
            "POST",
            "/login",
            {"username": ADMIN, "password": ADMIN_PW},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status, 200, r.body[:300])
        self.assertTrue(r.json and r.json.get("ok"))
        set_cookie = r.header("Set-Cookie")
        self.assertIn("marrow_session=", set_cookie)
        return set_cookie.split(";", 1)[0]

    def test_newsreader_fonts_are_served(self) -> None:
        for path in (
            "/fonts/Newsreader.woff2",
            "/fonts/Newsreader-Italic.woff2",
        ):
            r = request("GET", path)
            self.assertEqual(r.status, 200, path)
            self.assertIn("max-age", r.header("Cache-Control"))
            self.assertGreater(len(r.body), 0, path)

    def test_all_pages_load_newsreader_and_define_semantic_tokens(self) -> None:
        for name in ("index.html", "settings.html", "login.html"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("/fonts/Newsreader.woff2", text, name)
            self.assertIn("/fonts/Newsreader-Italic.woff2", text, name)
            self.assertIn("font-family:'Newsreader'", text, name)
            for token in ("--bad:", "--ok:", "--warn:", "--display:", "--serif:"):
                self.assertIn(token, text, f"{name} missing {token}")

    def test_round3_palette_aliases_and_lifted_pewter_dark(self) -> None:
        light = (
            "--bg:#F5F1EA",
            "--surface:#FFFDF9",
            "--sunken:#ECE6DB",
            "--ink:#171514",
            "--ink-2:#4B4742",
            "--ink-3:#655F58",
            "--accent:#B9402C",
        )
        dark = (
            "--bg:#1E1D1B",
            "--surface:#272522",
            "--sunken:#312E2A",
            "--ink:#F4F1EA",
            "--ink-2:#C0BBB0",
            "--ink-3:#A09A8E",
            "--accent:#F3785E",
            "--border:#7E786E",
        )
        aliases = (
            "--bg-2:",
            "--surface-sunken:",
            "--button:",
            "--button-ink:",
            "--shadow:",
            "--dv-paper:",
            "--dv-hit:",
            "--dv-near:",
            "--dv-miss:",
            "--dv-tile-ink:",
            "--dv-lit:",
            "--dv-dark:",
        )
        for name in ("index.html", "settings.html", "login.html"):
            text = (ROOT / name).read_text(encoding="utf-8")
            for token in light + dark + aliases:
                self.assertIn(token, text, f"{name} missing {token}")
            self.assertIn("@media (prefers-color-scheme:dark)", text, name)
            self.assertIn(':root[data-theme="dark"]', text, name)
            self.assertIn(':root[data-theme="light"]', text, name)
            self.assertIn("<script>", text, name)
            # No pure black anywhere in the palette or shadows.
            self.assertNotIn("#000000", text, name)
            self.assertNotRegex(text, r"#000(?![0-9A-Fa-f])", name)
            self.assertNotIn("rgba(0, 0, 0", text, name)
            self.assertNotIn("rgba(0,0,0", text, name)

    def test_wordmark_plus_upright_and_focus_outlines_preserved(self) -> None:
        for name in ("index.html", "settings.html", "login.html"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn('<span class="plus">+</span>', text, name)
            match = re.search(r"\.plus\s*\{([^}]*)\}", text)
            self.assertIsNotNone(match, f"{name} missing .plus rule")
            rule = re.sub(r"\s+", "", match.group(1))
            self.assertIn("font-style:normal", rule, name)
            self.assertIn("color:var(--accent)", rule, name)
            self.assertNotIn("outline:none", re.sub(r"\s+", "", text), name)
            self.assertIn("outline:2pxsolidvar(--accent)", re.sub(r"\s+", "", text), name)
            self.assertIn(":focus-visible", text, name)

    def test_compact_masthead_account_menu_and_mobile_controls(self) -> None:
        for name in ("index.html", "settings.html"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn('<div class="mast-top">', text, name)
            self.assertIn('id="themeBtn"', text, name)
            self.assertIn('class="acct-wrap"', text, name)
            self.assertIn('id="acctMenu"', text, name)
            self.assertIn('id="acctWho"', text, name)
            self.assertIn('id="acctRole"', text, name)
            self.assertIn('id="logoutBtn"', text, name)
            self.assertIn('id="acctBtnName"', text, name)
            self.assertIn('<a class="acct-menu-link" href="/settings">Settings</a>', text, name)
            self.assertIn('aria-haspopup="true"', text, name)
        index = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('class="pill" id="statusPill"', index)
        self.assertIn('id="pillText"', index)
        self.assertIn('class="cat-nav desk-rail" id="chips"', index)
        self.assertLess(index.index('class="dateline"'), index.index("desk-rail"))
        login = (ROOT / "login.html").read_text(encoding="utf-8")
        self.assertIn('<div class="mast-top">', login)
        self.assertIn('id="themeBtn"', login)
        self.assertNotIn("desk-rail", login)
        # Mobile: two-row masthead that never hides Settings, theme toggle or pill.
        for name in ("index.html", "settings.html", "login.html"):
            text = (ROOT / name).read_text(encoding="utf-8")
            compact = re.sub(r"\s+", "", text)
            self.assertIn('@media(max-width:640px){', compact, name)
            self.assertIn('grid-template-areas:"right""brand"', compact, name)
            self.assertIn("flex-wrap:nowrap", compact, name)
            for forbidden in (
                ".btn.ghost{display:none}",
                ".theme-toggle{display:none}",
                ".pill{display:none}",
                ".acct-menu{display:none}",
                "#themeBtn{display:none}",
            ):
                self.assertNotIn(forbidden, compact, f"{name} hides a mobile control: {forbidden}")
            self.assertIn("overflow-x:clip", compact, name)

    def test_all_pages_have_valid_csp_script_hashes(self) -> None:
        cookie = self.login_cookie()
        cases = (
            ("login.html", "/login", ""),
            ("index.html", "/", cookie),
            ("settings.html", "/settings", cookie),
        )
        for name, path, cookie in cases:
            data = (ROOT / name).read_bytes()
            r = request("GET", path, cookie=cookie)
            self.assertEqual(r.status, 200, f"{name} ({path})")
            csp = r.header("Content-Security-Policy")
            self.assertIn("default-src 'self'", csp, name)
            self.assertIn("style-src 'self' 'unsafe-inline'", csp, name)
            hashes = expected_script_hashes(data)
            self.assertTrue(hashes, f"{name} should have inline scripts")
            for digest in hashes:
                self.assertIn(f"'sha256-{digest}'", csp, f"{name} CSP missing hash")
            self.assertEqual(csp.count("'sha256-"), len(hashes), name)

    def test_login_page_has_safe_next_redirect_and_polish(self) -> None:
        text = (ROOT / "login.html").read_text(encoding="utf-8")
        self.assertIn("q.get('next')", text)
        self.assertIn("safeNext", text)
        self.assertIn("raw.charAt(0) !== '/' || raw.charAt(1) === '/'", text)
        self.assertIn("raw.indexOf('\\\\') >= 0", text)
        self.assertIn("u.origin !== window.location.origin", text)
        self.assertIn("u.pathname === '/login'", text)
        self.assertIn("toLocaleDateString", text)
        self.assertIn('id="todayDate">Daily Edition</span>', text)
        self.assertIn('id="pwToggle"', text)
        self.assertIn('type="button"', text)
        self.assertIn('aria-pressed="false"', text)
        self.assertIn("aria-busy", text)
        self.assertIn("aria-invalid", text)
        self.assertIn("border-left:3px solid var(--bad)", text)


if __name__ == "__main__":
    unittest.main()
