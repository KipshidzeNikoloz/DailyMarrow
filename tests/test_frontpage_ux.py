"""Static checks for the front-page UX, reader modal and podcast transcript UX.

The front end is one self-contained HTML file with an inline script, so these
tests assert the structural contracts that keep the layout, keyboard controls
and sidecar status handling from regressing.
"""

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INDEX = (REPO / "index.html").read_text(encoding="utf-8")


class FrontPageUxTests(unittest.TestCase):
    def test_edition_bar_replaces_raw_health_banner(self):
        self.assertNotIn("edHealth", INDEX)
        self.assertIn('<div class="ed-bar" id="edBar" hidden></div>', INDEX)
        dateline = INDEX.index('class="dateline"')
        ed_bar = INDEX.index('id="edBar"')
        weather = INDEX.index('<section class="wx" id="wx"')
        self.assertLess(dateline, ed_bar)
        self.assertLess(ed_bar, weather)
        self.assertIn("dm-hide-gated", INDEX)
        self.assertIn('id="hideGatedBtn"', INDEX)
        self.assertIn('aria-pressed', INDEX)
        self.assertIn("gatedCount > 0", INDEX)
        self.assertIn(" feed notes", INDEX)
        self.assertIn("Extracting ", INDEX)
        self.assertIn("Transcribing ", INDEX)

    def test_sticky_nav_has_front_rail_and_scroll_to(self):
        self.assertIn("id=\"lead-story\"", INDEX)
        self.assertIn('<a href="#lead-story">Front</a>', INDEX)
        self.assertIn("nav.scrollTo({ left:", INDEX)
        self.assertIn("behavior: 'smooth'", INDEX)
        self.assertIn("mask-image:linear-gradient", INDEX)
        self.assertIn("scroll-margin-top:4.25rem", INDEX)

    def test_lead_story_single_meta_and_safe_image(self):
        lead = INDEX[INDEX.index("function lead(") : INDEX.index("function cards(")]
        self.assertEqual(lead.count("meta(it)"), 1)
        self.assertNotIn("articleInfo(it)", lead)
        self.assertNotIn("Screened as a halftone", INDEX)
        self.assertIn("image_caption", lead)
        self.assertIn("Photo ", lead)
        self.assertIn("lead--noimg", lead)
        self.assertIn(".lead.lead--noimg{grid-template-columns:1fr;max-width:46rem}", INDEX)

    def test_collapsible_desks_and_newsprint_more(self):
        self.assertIn("dm-collapsed-secs", INDEX)
        self.assertIn("sec-toggle", INDEX)
        self.assertIn('class="np-more" hidden', INDEX)
        self.assertIn("np-more-btn", INDEX)
        self.assertIn("Show ' + rest.length + ' more in '", INDEX)
        self.assertIn("partitionArticles", INDEX)
        self.assertIn(".card{display:flex;flex-direction:column;height:100%}", INDEX)
        self.assertIn("margin-top:auto", INDEX)

    def test_curated_shelf_and_external_labels(self):
        self.assertIn("#watch-curated{background:var(--surface-sunken, var(--bg-2));", INDEX)
        self.assertIn("border-top:2px solid var(--ink)", INDEX)
        self.assertIn("reader === false", INDEX)
        self.assertIn("Watch \\u2197", INDEX)
        self.assertIn("External \\u2197", INDEX)

    def test_back_to_top_is_compact_and_clear_of_banner(self):
        self.assertIn("window.scrollY > 600", INDEX)
        self.assertIn("bannerUp", INDEX)
        self.assertIn("env(safe-area-inset-bottom)", INDEX)

    def test_reader_modal_bar_scroll_and_progress(self):
        self.assertNotIn("rd-head", INDEX)
        self.assertIn('class="rd-bar"', INDEX)
        element_ids = ("rdSrc", "rdOrigHead", "rdFont", "rdSmaller", "rdBigger", "rdPrev", "rdNext", "rdX", "rdProg")
        for element_id in element_ids:
            self.assertIn(f'id="{element_id}"', INDEX)
        self.assertIn("dm-rd-font", INDEX)
        self.assertIn("dm-rd-size", INDEX)
        self.assertIn(".rd-prog", INDEX)
        self.assertIn("height:2px", INDEX)
        self.assertIn('class="rd-scroll"', INDEX)
        self.assertIn("max-width:64ch", INDEX)
        scroll_block = INDEX[INDEX.index('class="rd-scroll"') : INDEX.index('<div id="rdContent">')]
        self.assertIn('id="rdTitle"', scroll_block)
        self.assertIn('id="rdBy"', scroll_block)

    def test_reader_notice_retry_nav_and_keyboard(self):
        self.assertIn("rd-notice", INDEX)
        self.assertIn("Retry extraction", INDEX)
        self.assertIn("data-rd-retry", INDEX)
        self.assertIn("noticeSt === 'degraded'", INDEX)
        self.assertIn("rdLoadRead(it, u, tok, true)", INDEX)
        self.assertIn('class="rd-nav"', INDEX)
        self.assertIn("ArrowLeft", INDEX)
        self.assertIn("ArrowRight", INDEX)
        self.assertIn("'k'", INDEX)
        self.assertIn("'j'", INDEX)
        self.assertIn("Escape", INDEX)

    def test_diversions_dark_mode_and_grid_polish(self):
        self.assertIn("sky-dial", INDEX)
        self.assertIn("background:#161518", INDEX)
        self.assertIn("moonSvg(m, !!s.south)", INDEX)
        self.assertIn("margin-inline:auto", INDEX)
        self.assertIn(".potd img{width:auto;max-width:100%;max-height:75vh;margin:0 auto", INDEX)
        for token in ("--sdk-near", "--sdk-same", "--sdk-sel", "--sdk-bad", "--sdk-box"):
            self.assertIn(token, INDEX)
        self.assertIn("dv-tail", INDEX)
        self.assertIn("grid-column:1 / -1", INDEX)

    def test_podcast_card_status_matrix_and_metadata(self):
        for text in (
            "Transcript ready",
            "Transcribing",
            "Show notes",
            "Audio unmapped",
            "Audio unavailable",
            "Over size limit",
            "Retrying",
            "Transcript unavailable",
            "Audio briefings & transcripts",
            "Read transcript",
            "Listen in Audiobookshelf \\u2197",
            "Show notes & details",
        ):
            self.assertIn(text, INDEX)
        for field in (
            "missing_reason",
            "status_detail",
            "asr_configured",
            "timestamps_estimated",
            "summary_source",
            "last_error",
            "prefix_mismatch",
            "mount_unavailable",
            "file_not_on_mount",
            "no_audio_path",
        ):
            self.assertIn(field, INDEX)
        self.assertNotIn("Transcript pending", INDEX)
        self.assertIn("-webkit-line-clamp:4", INDEX)
        self.assertIn("ME.user.role === 'admin'", INDEX)
        self.assertIn("/settings#system", INDEX)
        self.assertIn("/settings#podcasts", INDEX)

    def test_transcript_modal_tools_and_layout(self):
        for text in (
            "tr-briefing",
            "tr-transcript",
            "tr-tools",
            "trSearch",
            "trClear",
            "trPrev",
            "trNext",
            "Matches only",
            "tr-anchor",
            "tr-abs-jump",
            "tr-tick",
            "Back to top of transcript",
            "POD_UI_STATE",
            "top:0",
        ):
            self.assertIn(text, INDEX)
        self.assertIn("key moments", INDEX.lower())
        # Counter renders like "1 / N".
        self.assertRegex(INDEX, r"\(matchIdx \+ 1\) \+ ' / ' \+ marks\.length")

    def test_inline_script_blocks_are_present(self):
        scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>.*?</script>", INDEX, flags=re.S | re.I)
        self.assertGreaterEqual(len(scripts), 2)


if __name__ == "__main__":
    unittest.main()
