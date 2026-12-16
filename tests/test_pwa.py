"""Static checks for the PWA manifest, service worker, and registrations."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = (ROOT / "index.html").read_text(encoding="utf-8")
SW = (ROOT / "sw.js").read_text(encoding="utf-8")
MANIFEST = json.loads((ROOT / "manifest.webmanifest").read_text(encoding="utf-8"))


class PwaTests(unittest.TestCase):
    def test_manifest_and_icons(self):
        self.assertEqual(MANIFEST["name"], "Daily Marrow+")
        self.assertEqual(MANIFEST["start_url"], "/")
        self.assertEqual(MANIFEST["display"], "standalone")
        self.assertEqual(MANIFEST["theme_color"], "#B9402C")
        sources = {icon["src"] for icon in MANIFEST["icons"]}
        self.assertIn("/apple-touch-icon.png", sources)
        self.assertIn("/favicon.svg", sources)
        self.assertTrue((ROOT / "apple-touch-icon.png").is_file())

    def test_all_pages_link_manifest_and_register_worker(self):
        for name in ("index.html", "settings.html", "login.html"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn('rel="manifest" href="/manifest.webmanifest"', text, name)
            self.assertIn('name="theme-color"', text, name)
            self.assertIn("navigator.serviceWorker.register('/sw.js')", text, name)
            blocks = re.findall(r"<script>(.*?)</script>", text, re.DOTALL)
            self.assertEqual(len(re.findall(r"<script\b", text)), len(blocks), name)

    def test_service_worker_offline_and_privacy_rules(self):
        for token in (
            "SHELL_CACHE",
            "DATA_CACHE",
            "STATIC_CACHE",
            r"/api\/edition",
            r"/api\/article\/",
            r"/api\/podcast\/",
            r"/api\/tasks",
            r"/api\/admin\/",
            "clearDataCaches",
            "request.headers.has('range')",
            "networkFirst",
            "cacheFirst",
            "request.mode === 'navigate'",
            "Offline — cached data is not available.",
            "MAX_DATA_ENTRIES",
            "pruneDataCache",
            "response.redirected",
            "AUTH_TRANSITIONS",
            "ignoreSearch: true",
            "response.status === 401",
            "await clearDataCaches()",
            "finally",
            "manifest.webmanifest",
            "status: 504",
        ):
            self.assertIn(token, SW, token)
        self.assertNotIn(r"/api\/settings", SW)
        self.assertNotIn("SHELL_CACHE = 'dm-shell-v1'", SW)

    def test_offline_auth_fallback_and_cache_clear_messages(self):
        self.assertIn("var offlineUser = {user_id: 'offline'", INDEX)
        self.assertIn("Offline — settings cannot be loaded or changed", (ROOT / "settings.html").read_text("utf-8"))
        for name in ("index.html", "settings.html", "login.html"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("function clearOfflineCache()", text, name)
            self.assertIn("postMessage({type: 'clear-cache'})", text, name)
        login = (ROOT / "login.html").read_text(encoding="utf-8")
        self.assertIn("clearOfflineCache();", login.split("if (res.ok && d.ok !== false)", 1)[1])

    @unittest.skipUnless(shutil.which("node"), "node is required to syntax-check scripts")
    def test_service_worker_syntax(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sw.js"
            path.write_text(SW, "utf-8")
            proc = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
