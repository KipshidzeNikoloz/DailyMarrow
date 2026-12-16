"""Static and syntax tests for the settings.html web UI.

These tests check the 6-tab information architecture, AI/System web UI,
Audiobookshelf 3-step connection check, editorial confirm dialog and CSP-safe
bare script blocks without requiring a browser or the new server endpoints.
"""

from __future__ import annotations

import collections
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SETTINGS = REPO / "settings.html"


class SettingsUIStructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = SETTINGS.read_text("utf-8")
        cls.ids = re.findall(r'\bid="([^"]+)"', cls.html)
        cls.js = "\n".join(
            re.findall(r"<script>(.*?)</script>", cls.html, re.DOTALL)
        )

    def test_six_tab_information_architecture_and_legacy_hashes(self):
        expected = [
            ("tabEdition", "panelEdition", "Front Page &amp; Feeds"),
            ("tabSources", "panelSources", "Sources &amp; Categories"),
            ("tabPodcasts", "panelPodcasts", "Podcasts &amp; ABS"),
            ("tabAccount", "panelAccount", "Account &amp; Security"),
            ("tabSystem", "panelSystem", "AI &amp; System"),
            ("tabAccounts", "panelAccounts", "Accounts"),
        ]
        for tab_id, panel_id, label in expected:
            self.assertIn(f'id="{tab_id}"', self.html)
            self.assertIn(f'id="{panel_id}"', self.html)
            self.assertIn(label, self.html)
        self.assertIn('role="tablist"', self.html)
        self.assertIn('id="tabAdminDivider"', self.html)
        self.assertIn('class="admin-badge">Admin</span>', self.html)
        # Legacy hashes map onto the new tab keys.
        for legacy in ("#edition", "#basic", "#sources", "#advanced",
                       "#podcasts", "#account", "#system", "#ai", "#accounts"):
            self.assertIn(f"'{legacy}'", self.js)
        # Admin-only tabs/panels start hidden and get gated in JS.
        self.assertIn('id="tabSystem" aria-controls="panelSystem"', self.html)
        self.assertIn('id="tabAccounts" aria-controls="panelAccounts"', self.html)
        self.assertRegex(self.html, r'id="tabSystem"[^>]*\bhidden\b')
        self.assertRegex(self.html, r'id="tabAccounts"[^>]*\bhidden\b')
        self.assertIn("function isVisibleTab(name)", self.js)

    def test_required_panels_and_new_controls_exist(self):
        required_ids = [
            "tabEdition", "tabSources", "tabPodcasts", "tabAccount",
            "tabSystem", "tabAccounts", "panelEdition", "panelSources",
            "panelPodcasts", "panelAccount", "panelSystem", "panelAccounts",
            "hideUnreadable", "requireFullText", "addForm", "addName",
            "feedSearch", "feedFilterAll", "feedFilterFailed",
            "feedFilterDisabled", "expandAllBtn", "collapseAllBtn", "desks",
            "absUrl", "absPublicUrl", "absLibIds", "absTokenEnv", "absToken",
            "absClearBtn", "absTestBtn", "absTestResult", "podAllow", "podDeny",
            "asrBaseUrl", "asrApiMode", "asrApiKey", "asrKeyReveal",
            "asrKeyClear", "asrModelSelect", "asrModelCustom", "asrDiscoverBtn",
            "testAsrBtn", "asrMsg", "llmBaseUrl", "llmApiKey", "llmKeyReveal",
            "llmKeyClear", "llmModelSelect", "llmModelCustom", "llmDiscoverBtn",
            "testLlmBtn", "llmMsg", "llmSameAsAsrBtn", "saveAiBtn", "aiMsg",
            "systemStatus", "refreshDiagBtn", "diagMsg",
            "adminCreateForm", "adminUsers", "changePwForm", "resetPwDialog",
            "savebar", "saveBtn", "saveRefreshBtn", "discardBtn",
            "confirmDialog", "confirmOk", "confirmCancel",
        ]
        missing = [i for i in required_ids if i not in self.ids]
        self.assertEqual(missing, [])
        duplicates = [
            k for k, v in collections.Counter(self.ids).items() if v > 1
        ]
        self.assertEqual(duplicates, [])

    def test_active_settings_tab_is_scrolled_into_view(self):
        self.assertIn("currentTab.parentNode.classList.contains('tabs')", self.js)
        self.assertIn("bar.scrollLeft +=", self.js)

    def test_content_filtering_toggles_and_labels(self):
        self.assertIn("Skip paywalled and blocked articles", self.html)
        self.assertIn("Require full text — hide RSS summary-only fallbacks", self.html)
        self.assertIn("hide_unreadable_articles", self.js)
        self.assertIn("require_full_text", self.js)
        self.assertIn("state.hideUnreadable", self.js)
        self.assertIn("state.requireFullText", self.js)
        self.assertIn("renderFilters()", self.js)
        self.assertIn('id="storageCounts"', self.html)
        self.assertIn("storage_counts", self.js)
        self.assertIn("Archived stories:", self.js)
        self.assertIn("feed_health", self.js)
        self.assertIn("feed-health", self.js)
        self.assertIn("feed-health", self.html)
        self.assertIn("Block remote article images", self.html)
        self.assertIn('id="blockRemoteImages"', self.html)
        self.assertIn("block_remote_images", self.js)
        self.assertIn("state.blockRemoteImages", self.js)
        self.assertIn("Keyword &amp; topic rules", self.html)
        for control in ('id="rulesInclude"', 'id="rulesExclude"', 'id="rulesMutedFeeds"'):
            self.assertIn(control, self.html, control)
        self.assertIn("reading_rules", self.js)
        self.assertIn("renderReadingRules", self.js)

    def test_feed_discovery_controls(self):
        for control in ('id="discoverFeedBtn"', 'id="discoverResults"', 'id="discoverMsg"',
                        "Find feeds on this page"):
            self.assertIn(control, self.html, control)
        for token in ("/api/feeds/discover", "discoverFeeds", "discoverFeedBtn"):
            self.assertIn(token, self.js, token)
        self.assertIn(".feed select{padding:.45rem .5rem;font-size:.88rem}\n.discover-row{", self.html)
        self.assertLess(
            self.html.index(".feed-discover-results{"),
            self.html.index("@media (max-width:760px){\n  .add-form{"),
        )

    def test_sources_search_filter_and_collapsible_desks(self):
        self.assertIn('placeholder="Source name (optional)"', self.html)
        self.assertIn("Failed last print", self.html)
        self.assertIn("Expand all", self.html)
        self.assertIn("Collapse all", self.html)
        self.assertIn("Search categories &amp; feeds", self.html)
        self.assertIn("feedVisibleInFilter", self.js)
        self.assertIn("deskVisibleInFilter", self.js)
        self.assertIn("openDesks = state.sections.length > 5", self.js)
        self.assertIn("sectionFailedCount", self.js)
        self.assertIn("desk-badge bad", self.js)
        self.assertIn("autoOpenMatchingDesks", self.js)

    def test_account_sessions_ui(self):
        for control in ('id="sessionList"', 'id="refreshSessionsBtn"', 'id="logoutAllBtn"',
                        'id="sessionMsg"', "Active sessions", "Log out all sessions"):
            self.assertIn(control, self.html, control)
        for token in ("/api/account/sessions", "/api/account/sessions/revoke",
                      "/api/account/sessions/revoke-all", "loadSessions", "renderSessions"):
            self.assertIn(token, self.js, token)

    def test_admin_login_throttle_ui(self):
        for control in ('id="loginAttemptsBox"', 'id="refreshThrottlesBtn"',
                        "Login throttles", "Login throttle reset"):
            self.assertIn(control, self.html + self.js, control)
        for token in ("/api/admin/login-attempts", "/api/admin/login-attempts/reset",
                      "loadLoginAttempts", "resetLoginThrottle"):
            self.assertIn(token, self.js, token)

    def test_abs_three_step_check_and_library_chips(self):
        self.assertIn("3 · Libraries & local audio", self.js)
        self.assertIn("absExplicitStep", self.js)
        self.assertIn("toggleAbsLibraryId", self.js)
        self.assertIn("data-lib-id", self.js)
        self.assertIn("ABS remote path:", self.js)
        self.assertIn("Expected container path:", self.js)
        self.assertIn("missing_audio", self.js)
        self.assertIn("abs_remote_path", self.js)
        self.assertIn("expected_local_path", self.js)
        self.assertIn("/api/abs/test", self.js)

    def test_ai_system_webui_and_endpoints(self):
        for endpoint in ("/api/admin/ai", "/api/admin/ai/discover",
                         "/api/asr/test", "/api/llm/test", "/api/diagnostics"):
            self.assertIn(endpoint, self.js)
        for mode in ('value="openai"', 'value="whisper_cpp"', 'value="llama_chat"'):
            self.assertIn(mode, self.html)
        self.assertIn("Same server as ASR", self.html)
        self.assertIn("Discover models", self.html)
        self.assertIn("asrModelCustom", self.html)
        self.assertIn("llmModelCustom", self.html)
        self.assertIn('id="asrTimeout"', self.html)
        self.assertIn('id="asrMaxMb"', self.html)
        self.assertIn('id="asrChunkSeconds"', self.html)
        self.assertIn('id="llmTimeout"', self.html)
        self.assertIn('id="llmMaxChars"', self.html)
        self.assertIn("clear_asr_api_key", self.js)
        self.assertIn("clear_llm_api_key", self.js)
        self.assertIn('id="asrKeyNote"', self.html)
        self.assertIn('id="llmKeyNote"', self.html)
        self.assertIn("aiKeyNote", self.js)
        self.assertIn("Save AI settings", self.html)
        self.assertIn("saveAiSettings", self.js)

    def test_four_step_diagnostics_panel(self):
        self.assertIn("1 · Mount path exists", self.js)
        self.assertIn("2 · UID 10001 read & traverse", self.js)
        self.assertIn("3 · Entry count & non-empty", self.js)
        self.assertIn("4 · Prefix translation", self.js)
        for field in ("entry_count", "is_empty", "sample_entries",
                      "podcast_mapping", "remote_prefix", "EXTRACTOR_CHAIN",
                      "ffmpeg", "trafilatura"):
            self.assertIn(field, self.js)
        self.assertIn("Warning: the mount is empty (0 entries)", self.js)
        self.assertIn("ABS remote path:", self.js)
        self.assertIn("Expected container path:", self.js)
        self.assertIn("bqState = 'bad'", self.js)
        self.assertIn("bqState = 'warn'", self.js)
        self.assertIn("bqState = 'ok'", self.js)
        self.assertIn("diag-badge", self.js)

    def test_savebar_personal_only_dirty_dots_and_discard(self):
        self.assertIn("PERSONAL_TABS", self.js)
        self.assertIn("savebar.hidden = PERSONAL_TABS.indexOf(name) < 0", self.js)
        self.assertIn('id="discardBtn"', self.html)
        self.assertIn("Discard changes", self.html)
        self.assertIn("dirty-dot", self.html)
        self.assertIn("background:var(--accent", self.html)
        self.assertIn("updateDirtyDots", self.js)
        self.assertIn("tabHasDirty", self.js)
        self.assertIn("Discard all unsaved changes?", self.js)

    def test_editorial_dialog_replaces_all_window_confirm_calls(self):
        self.assertIsNone(re.search(r"window\.confirm\s*\(", self.html))
        self.assertIn('class="pw-dialog" id="confirmDialog"', self.html)
        self.assertIn("return new Promise(function(resolve)", self.js)
        self.assertIn("function askConfirm(", self.js)
        self.assertIn("confirmRemove", self.js)
        self.assertGreaterEqual(self.js.count("askConfirm("), 5)
        self.assertIn("Delete account", self.js)
        self.assertIn("Clear stored token", self.js)
        self.assertIn("Restore built-in feeds", self.js)

    def test_admin_sole_admin_role_toggle_protection(self):
        self.assertIn("adminCount <= 1", self.js)
        self.assertIn(
            "You are the only administrator. Promote another account before changing your role.",
            self.js,
        )
        self.assertIn("Make admin", self.js)
        self.assertIn("Make user", self.js)

    def test_scripts_are_bare_tags_for_csp_sha256(self):
        blocks = re.findall(r"<script>(.*?)</script>", self.html, re.DOTALL)
        self.assertGreaterEqual(len(blocks), 2)
        self.assertEqual(len(re.findall(r"<script\b", self.html)), len(blocks))
        self.assertNotIn("<script type=", self.html)

    def test_round3_tokens_compact_tabs_and_sticky_savebar(self):
        for token in (
            "--bg:#F5F1EA", "--surface:#FFFDF9", "--sunken:#ECE6DB",
            "--ink:#171514", "--accent:#B9402C",
            "--bg:#1E1D1B", "--surface:#272522", "--sunken:#312E2A",
            "--ink:#F4F1EA", "--accent:#F3785E", "--border:#7E786E",
            "--bg-2:", "--surface-sunken:", "--button:", "--button-ink:",
            "--shadow:", "--dv-paper:", "--dv-dark:",
        ):
            self.assertIn(token, self.html, f"settings.html missing {token}")
        self.assertNotIn("#000000", self.html)
        self.assertNotRegex(self.html, r"#000(?![0-9A-Fa-f])")
        self.assertIn("@media (prefers-color-scheme:dark)", self.html)
        self.assertIn(':root[data-theme="dark"]', self.html)
        self.assertIn(':root[data-theme="light"]', self.html)
        tab_rule = re.search(r"\.tab\s*\{([^}]*)\}", self.html)
        self.assertIsNotNone(tab_rule)
        rule = re.sub(r"\s+", "", tab_rule.group(1))
        self.assertIn("padding:.45rem.72rem", rule)
        self.assertIn("letter-spacing:.06em", rule)
        self.assertIn("font-size:.74rem", rule)
        self.assertIn("white-space:nowrap", rule)
        self.assertRegex(self.html, r"\.tabs\s*\{[^}]*overflow-x:auto")
        self.assertRegex(self.html, r"\.savebar\s*\{[^}]*position:sticky")
        self.assertRegex(
            self.html,
            r"#savebar\s*\{[^}]*position:sticky;bottom:0;z-index:20",
        )
        self.assertRegex(self.html, r"\.tab\s*\{[^}]*min-height:36px")
        self.assertIn("@media (max-width:640px){.tabs{gap:4px;overflow-x:auto;flex-wrap:nowrap}", self.html)
        self.assertIn("min-height:40px", self.html)

    def test_rounded_masthead_account_menu_and_no_outline_suppression(self):
        self.assertIn('<div class="mast-top">', self.html)
        self.assertIn('<span class="plus">+</span>', self.html)
        self.assertIn('id="acctMenu"', self.html)
        self.assertIn('id="acctWho"', self.html)
        self.assertIn('id="acctRole"', self.html)
        self.assertIn('id="acctBtnName"', self.html)
        self.assertIn('id="logoutBtn"', self.html)
        self.assertIn('<a class="acct-menu-link" href="/settings">Settings</a>', self.html)
        plus_rule = re.search(r"\.plus\s*\{([^}]*)\}", self.html)
        self.assertIsNotNone(plus_rule)
        compact_plus = re.sub(r"\s+", "", plus_rule.group(1))
        self.assertIn("font-style:normal", compact_plus)
        self.assertIn("color:var(--accent)", compact_plus)
        compact = re.sub(r"\s+", "", self.html)
        self.assertNotIn("outline:none", compact)
        self.assertIn("outline:2pxsolidvar(--accent)", compact)
        self.assertNotIn(".theme-toggle{display:none}", compact)
        self.assertNotIn(".acct-menu{display:none}", compact)

    def test_round3_account_menu_wiring_and_theme_init(self):
        self.assertIn("acctBtnName", self.js)
        self.assertIn("acctMenu", self.js)
        self.assertIn("aria-expanded", self.js)
        self.assertIn("at-theme", self.html)
        self.assertIn("prefers-color-scheme: dark", self.html)


    def test_feed_archive_toggle_control(self):
        self.assertIn("Archive articles from this feed", self.html)
        self.assertIn("feed-archive-label", self.html)
        self.assertIn("Archive", self.html)
        self.assertIn("min-height:38px", self.html)
        self.assertIn("f.archive !== false", self.js)
        self.assertIn("f.archive = archive.checked", self.js)

@unittest.skipUnless(shutil.which("node"), "node is required to syntax-check scripts")
class SettingsScriptSyntaxTests(unittest.TestCase):
    def test_inline_script_blocks_pass_node_check(self):
        html = SETTINGS.read_text("utf-8")
        blocks = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
        self.assertGreaterEqual(len(blocks), 2)
        for index, block in enumerate(blocks):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / f"settings-script-{index}.js"
                path.write_text(block, "utf-8")
                proc = subprocess.run(
                    ["node", "--check", str(path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"script block {index} failed node --check:\n{proc.stderr}",
                )


if __name__ == "__main__":
    unittest.main()
