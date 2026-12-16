"""Static and syntax checks for saved, archive and search views in index.html."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

INDEX = (ROOT / "index.html").read_text(encoding="utf-8")


class LibraryUiTests(unittest.TestCase):
    def test_nav_routes_parse_and_views_exist(self):
        for token in (
            'href="#saved" data-route="saved"',
            'href="#archive" data-route="archive"',
            'href="#search" data-route="search"',
            "function renderSavedView(",
            "function renderArchiveView(",
            "function renderSearchView(",
            "function navigateSearch(",
            "function loadSavedState(",
            "function toggleSaved(",
            "window.addEventListener('popstate'",
        ):
            self.assertIn(token, INDEX, token)
        route = INDEX[INDEX.index("function parseRoute("):INDEX.index("function updateDeskRailActive(")]
        for token in ("'saved'", "'archive'", "'search'", "search?", "params.q", "params.scope"):
            self.assertIn(token, route, token)

    def test_library_endpoints_and_controls(self):
        for token in (
            "/api/saved",
            "/api/state/saved",
            "/api/archive",
            "/api/search",
            'id="rdSave"',
            "data-save-id",
            "data-save-url",
            "data-search-scope",
            "data-archive-more",
            'id="searchForm"',
            'id="searchField"',
            'id="searchResults"',
            "Save for later",
            "Load more",
            "data-saved-more",
            "loadMoreSaved",
            "/api/saved?limit=200&offset=",
            "/api/saved?limit=50&offset=0",
            "SAVED_HAS_MORE",
            "SAVED_LOCAL_MUTATIONS",
            "appendUniqueSaved",
            "paintSavedItems",
            "d.has_more",
            "mergeLoadedSavedItems",
            "fetchPage().catch(",
            "libraryToolbar",
            "data-lib-filter",
            "data-lib-sort",
            "data-tag-form",
            "data-tag-remove",
            "/api/state/tags",
            "data-archive-clear",
            'id="archiveClearDialog"',
            "Clear archive?",
            "updateLibraryTags",
            "all_total",
            "ARCHIVE_ALL_TOTAL",
            "paintArchiveItems",
            "LIBRARY_NOTICE",
            "repaintLibraryView",
            "Could not update tags.",
            "searchPodcastRowHtml",
            "SEARCH_PODCASTS",
            "data-search-podcast",
            "item.kind === 'podcast'",
            "openPodcast(spIt",
            '/api/saved/export?format=json',
            '/api/saved/export?format=markdown',
            "Export JSON",
            "Export Markdown",
        ):
            self.assertIn(token, INDEX, token)

    def test_library_ui_review_fixes(self):
        self.assertNotIn('class="button ghost small"', INDEX)
        self.assertIn('class="btn ghost" data-archive-more', INDEX)
        self.assertIn("if (url && !LINKS[url]) LINKS[url] = it;", INDEX)
        self.assertIn("function isLibraryViewRoute(", INDEX)
        self.assertIn("if (!libraryView) applyRoute({scroll: false});", INDEX)

    def test_index_keeps_bare_csp_safe_scripts(self):
        blocks = re.findall(r"<script>(.*?)</script>", INDEX, re.DOTALL)
        self.assertGreaterEqual(len(blocks), 1)
        self.assertEqual(len(re.findall(r"<script\b", INDEX)), len(blocks))

    @unittest.skipUnless(shutil.which("node"), "node is required to syntax-check scripts")
    def test_inline_script_passes_node_check(self):
        blocks = re.findall(r"<script>(.*?)</script>", INDEX, re.DOTALL)
        for i, block in enumerate(blocks):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / f"index-script-{i}.js"
                path.write_text(block, "utf-8")
                proc = subprocess.run(
                    ["node", "--check", str(path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
