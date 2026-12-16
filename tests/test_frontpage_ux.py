"""Static checks for the Round 3 front page, routing, reader and read sync.

The front end is one self-contained HTML file with bare inline scripts, so
these tests assert the structural and behavioural contracts that keep the
three-column broadsheet, hash router, overlay stack, focused views,
deterministic thumbnails, accessible reader and read-state sync intact.
"""

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INDEX = (REPO / "index.html").read_text(encoding="utf-8")


def block(start: str, end: str) -> str:
    """Return the slice of INDEX between two unique markers."""
    i = INDEX.index(start)
    j = INDEX.index(end, i)
    return INDEX[i:j]


class FrontPageUxTests(unittest.TestCase):
    def test_round3_three_column_broadsheet_and_dateline(self):
        self.assertNotIn("edHealth", INDEX)
        self.assertIn('<div class="ed-bar" id="edBar" hidden></div>', INDEX)
        for marker in (
            'class="rail-l"',
            'class="rail-r"',
            'class="desks"',
            'class="lead',
            'class="secondaries"',
            "class=\"rail-h\"",
        ):
            self.assertIn(marker, INDEX, marker)
        self.assertIn("Front Index", INDEX)
        self.assertIn('class="page"', INDEX)
        self.assertLess(INDEX.index('class="dateline"'), INDEX.index('id="edBar"'))
        self.assertLess(INDEX.index('id="edBar"'), INDEX.index('<section class="wx" id="wx"'))

    def test_block_remote_images_preference_guards_rendering(self):
        self.assertIn("var BLOCK_REMOTE_IMAGES = false;", INDEX)
        self.assertIn("BLOCK_REMOTE_IMAGES = !!ed.block_remote_images;", INDEX)
        pic_fn = block("function pic(", "function lead(")
        self.assertIn("!BLOCK_REMOTE_IMAGES", pic_fn)
        thumb_fn = block("function thumbHtml(", "function wireThumbFallbacks(")
        self.assertIn("BLOCK_REMOTE_IMAGES ? '' : safeHttp", thumb_fn)
        san_fn = block("function sanitizeArticleHtml(", "function textToParagraphs(")
        self.assertIn("BLOCK_REMOTE_IMAGES", san_fn)
        self.assertIn("ch.parentNode.removeChild(ch)", san_fn)
        for fn_name in ("function lead(", "function leadHtml("):
            fn = block(fn_name, "\n  function ")
            self.assertIn("var noImg = !it.image || BLOCK_REMOTE_IMAGES;", fn)
            self.assertIn("var cap = noImg ? ''", fn)

    def test_dateline_unread_print_refresh_and_hide_gated(self):
        self.assertIn('id="unreadCount"', INDEX)
        self.assertIn('data-unread-count>0</strong> unread', INDEX)
        self.assertIn('id="printBtn"', INDEX)
        self.assertIn('id="refreshBtn"', INDEX)
        self.assertIn("dm-hide-gated", INDEX)
        self.assertIn('id="hideGatedBtn"', INDEX)
        self.assertIn("aria-pressed", INDEX)
        self.assertIn("gatedCount > 0", INDEX)
        self.assertIn("Hide paywalled / snippet-only", INDEX)
        self.assertIn("localStorage.getItem('dm-hide-gated')", INDEX)
        self.assertIn("localStorage.setItem('dm-hide-gated'", INDEX)
        for text in (" feed notes", "Extracting ", "Transcribing "):
            self.assertIn(text, INDEX)

    def test_front_index_ten_balanced_items_with_accessibility(self):
        fn = block("function buildFrontIndex(", "function leadHtml(")
        self.assertIn("out.length < 10", fn)
        self.assertIn("it !== leadIt", fn)
        self.assertIn("isPodcastSection(sec)", fn)
        self.assertIn("s.kind === 'podcasts'", INDEX)
        self.assertIn("s.id === 'podcasts'", INDEX)
        # A real <a href="/read?url=..."> headline, plus a dedicated dot button.
        self.assertIn("class=\"ix-link\"", INDEX)
        self.assertIn("'/read?url=' + encodeURIComponent(u)", INDEX)
        self.assertIn("data-url=", INDEX)
        self.assertIn("class=\"unread-btn\"", INDEX)
        self.assertIn("aria-pressed=", INDEX)
        self.assertIn("Mark read: ", INDEX)
        self.assertIn("Mark unread: ", INDEX)
        self.assertIn("if (e.key !== 'm' && e.key !== 'M') return;", INDEX)
        self.assertIn("toggleReadUrl(u)", INDEX)
        # Read rows are regular weight + --ink-2, never opacity:.5.
        self.assertIn(".ix li.read .ix-link", INDEX)
        self.assertIn("color:var(--ink-2);font-weight:400", INDEX)
        self.assertNotIn("opacity:.5", INDEX)
        self.assertNotIn("opacity: .5", INDEX)

    def test_lead_secondaries_noimg_and_gated_fallback(self):
        self.assertIn("function resolveLeadRef(ed)", INDEX)
        self.assertIn("function resolveSecondaries(", INDEX)
        lead_fn = block("function leadHtml(", "function secondaryHtml(")
        self.assertIn("lead--noimg", lead_fn)
        self.assertIn("image_caption", lead_fn)
        self.assertIn("Photo ", lead_fn)
        self.assertIn("lead-media", lead_fn)
        # Hidden paywalled lead falls back instead of rendering a blank slot.
        pick = block("function pickLead(", "function resolveSecondaries(")
        self.assertIn("isHiddenByGated", pick)
        # Secondaries resolve ed.front_layout.secondaries with distinct-desk fallback.
        sec = block("function resolveSecondaries(", "function buildFrontIndex(")
        self.assertIn("ed.front_layout", sec)
        self.assertIn("secondaries", sec)
        self.assertIn("usedDesks", sec)
        self.assertIn("partitionArticles(cands)[0]", sec)
        self.assertIn("class=\"secondaries\"", INDEX)
        self.assertIn("class=\"sec\"", INDEX)

    def test_deterministic_thumb_and_lazy_desks_previews(self):
        self.assertIn("function thumbHue(", INDEX)
        hue = block("function thumbHue(", "function thumbLabel(")
        self.assertIn("Math.imul", hue)
        self.assertIn("String(source || '') + '|' + String(title || '')", hue)
        self.assertIn("background:hsl(var(--h) 32% 24%)", INDEX)
        self.assertIn("#F4F1EA", INDEX)
        thumb = block("function thumbHtml(", "function wireThumbFallbacks(")
        self.assertIn('<img loading="lazy"', thumb)
        self.assertIn('width="\' + width + \'" height="\' + height + \'"', thumb)
        self.assertIn("function wireThumbFallbacks(", INDEX)
        self.assertIn(".thumb.thumb-104{width:104px;height:72px", INDEX)
        # Desk previews have a 104x72 top thumb, ledger rows, read dots and View all.
        desks = block("function renderDesksHtml(", "function storyRowHtml(")
        self.assertIn("thumbHtml(top, 'thumb-104', 104, 72)", desks)
        self.assertIn("class=\"top\"", desks)
        self.assertIn("class=\"row\"", desks)
        self.assertIn("unreadBtnHtml", desks)
        self.assertIn("itemMetaBits", desks)
        self.assertIn("View all in ", desks)
        self.assertIn("→", desks)
        self.assertIn("data-route=\"desk\"", desks)
        self.assertIn('href="#desk/', desks)
        # Desks omit leadIt + secondaries unless that would leave the desk empty.
        self.assertIn("it !== leadIt && secItems.indexOf(it) < 0", desks)
        self.assertIn("if (!remaining.length && visible.length) remaining = visible.slice();", desks)

    def test_on_the_air_health_and_sky_diversions_rail(self):
        health = block("function podcastHealth(", "function podcastNeedsAttention(")
        self.assertIn("transcript_status", health)
        self.assertIn("'ready'", health)
        self.assertIn("healthy: true", health)
        self.assertIn("missing_audio", health)
        self.assertIn("function podcastNeedsAttention(", INDEX)
        rail = block("function renderFront(", "function renderDesksHtml(")
        self.assertIn("healthyPods", rail)
        self.assertIn("Press Queue · Needs attention", rail)
        self.assertIn('href="#drawer" data-overlay="drawer"', rail)
        self.assertIn("quiet-note", rail)
        self.assertIn("weatherSummaryHtml", rail)
        self.assertIn("data-wx-toggle", rail)
        self.assertIn("railDv", rail)
        self.assertIn("railDiversionsHtml", rail)
        # 5-day forecast with Open-Meteo attribution.
        wx = block("function renderWeather(", "function loadWeather(")
        self.assertIn("w.days.forEach", wx)
        self.assertIn('<section class="wx" id="wx"', INDEX)
        self.assertIn("https://open-meteo.com/", wx)
        self.assertIn("Weather: Open-Meteo", wx)
        self.assertIn("data-dv-target", INDEX)
        self.assertIn("data-route=\"diversions\"", INDEX)

    def test_hash_router_and_desk_rail_active_state(self):
        self.assertIn("function parseRoute(", INDEX)
        route = block("function parseRoute(", "function updateDeskRailActive(")
        for token in ("'front'", "'desk/'", "'podcasts'", "'diversions'", "'watch'"):
            self.assertIn(token, route)
        self.assertIn("function navigateRoute(", INDEX)
        self.assertIn("history.pushState", INDEX)
        self.assertIn("location.hash", INDEX)
        # Desk-rail and View-all links prevent default scroll jumps.
        self.assertIn("t.closest('a[data-route]')", INDEX)
        self.assertIn("e.preventDefault();", INDEX)
        active = block("function updateDeskRailActive(", "function navigateRoute(")
        self.assertIn("aria-current", active)
        self.assertIn("'page'", active)
        self.assertIn("classList.toggle('active', active)", active)
        self.assertIn("nav.scrollTo({ left:", active)
        self.assertIn("behavior: 'smooth'", active)
        self.assertIn("mask-image:linear-gradient", INDEX)

    def test_overlay_stack_coordinator_reader_and_drawer(self):
        self.assertIn("OVERLAY_STACK", INDEX)
        self.assertIn("OVERLAY_DEFS", INDEX)
        self.assertIn("function openOverlay(", INDEX)
        self.assertIn("function closeTopOverlay(", INDEX)
        self.assertIn("function syncOverlayState(", INDEX)
        sync = block("function syncOverlayState(", "function openOverlay(")
        self.assertIn("wrap.inert = active", sync)
        self.assertIn("el.inert", sync)
        self.assertIn("overflow = active ? 'hidden' : ''", sync)
        self.assertIn("overlay-on", sync)
        self.assertIn("history.pushState({overlay: id", INDEX)
        self.assertIn("opener.focus()", INDEX)
        self.assertIn("e.key !== 'Escape'", INDEX)
        self.assertIn("closeTopOverlay();", INDEX)
        self.assertIn('class="drawer-bg" id="drawer"', INDEX)
        self.assertIn('id="openDrawerBtn"', INDEX)
        self.assertIn('id="closeDrawerBtn"', INDEX)
        self.assertIn('role="dialog"', INDEX)

    def test_focused_desk_podcasts_diversions_and_watch_views(self):
        desk = block("function renderDesk(", "function renderPodcastsView(")
        self.assertIn("data-mark-desk", desk)
        self.assertIn("Mark all read", desk)
        self.assertIn("data-reset-gated", desk)
        self.assertIn("Show all stories", desk)
        self.assertIn("No stories in this desk yet", desk)
        self.assertIn("data-desk-id", desk)
        self.assertIn("storyRowHtml(it, sec.id)", desk)
        self.assertIn("class=\"story-row\"", INDEX)

        pods = block("function renderPodcastsView(", "function renderWatch(")
        self.assertIn("podcastGrid(pods)", pods)
        self.assertIn("Audio briefings & transcripts", pods)
        for text in (
            "Transcript ready",
            "Transcribing",
            "Show notes",
            "Audio unmapped",
            "Audio unavailable",
            "Over size limit",
            "Retrying",
            "Transcript unavailable",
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
        self.assertIn("tr-anchor", INDEX)
        self.assertIn("tr-abs-jump", INDEX)
        self.assertIn("tr-tick", INDEX)

        dv = block("function renderDiversions(", "function addDvChip(")
        for text in (
            "Daily Diversions",
            "Chess puzzle",
            "Wordplay / Crossword clues",
            "Trivia / On This Day",
            "Quote",
            'id="dv-chess"',
            'id="dv-quote"',
        ):
            self.assertIn(text, INDEX)
        self.assertIn("dv-grid", dv)
        self.assertIn("dvSudoku", dv)
        self.assertIn("dvWords", dv)
        self.assertIn("dvDay", dv)
        self.assertIn("sky-dial", INDEX)
        self.assertIn("moonSvg(m, !!s.south)", INDEX)
        self.assertIn("potd img{width:auto;max-width:100%;max-height:75vh;margin:0 auto", INDEX)
        for token in ("--sdk-near", "--sdk-same", "--sdk-sel", "--sdk-bad", "--sdk-box"):
            self.assertIn(token, INDEX)
        self.assertIn("dv-tail", INDEX)
        self.assertIn("grid-column:1 / -1", INDEX)

        watch = block("function renderWatch(", "function renderChips(")
        self.assertIn("it.reader === false", watch)
        self.assertIn("data-external-read", watch)
        self.assertIn('target="_blank" rel="noopener"', watch)
        self.assertIn("Watch \\u2197", watch)
        self.assertIn("External \\u2197", watch)
        # External clicks mark read through /api/state/read, not /read.
        self.assertNotIn("'/read?", watch)

    def test_reader_accessibility_counter_step_read_and_keyboard(self):
        self.assertNotIn("rd-head", INDEX)
        self.assertIn('class="rd-bar"', INDEX)
        element_ids = (
            "rdSrc",
            "rdOrigHead",
            "rdCount",
            "rdFont",
            "rdSmaller",
            "rdBigger",
            "rdPrev",
            "rdNext",
            "rdX",
            "rdProg",
        )
        for element_id in element_ids:
            self.assertIn(f'id="{element_id}"', INDEX)
        self.assertIn("dm-rd-font", INDEX)
        self.assertIn("dm-rd-size", INDEX)
        self.assertIn(".rd-ctl{min-width:38px;height:38px;min-height:38px", INDEX)
        self.assertIn(".rd-prog", INDEX)
        self.assertIn("height:2px", INDEX)
        self.assertIn('class="rd-scroll"', INDEX)
        self.assertIn("max-width:64ch", INDEX)
        scroll_block = block('class="rd-scroll"', '<div id="rdContent">')
        self.assertIn('id="rdTitle"', scroll_block)
        self.assertIn('id="rdBy"', scroll_block)
        self.assertIn("(n.index + ' / ' + n.total)", INDEX)
        self.assertIn("rdPrevBtn.disabled = !(n && n.prev)", INDEX)
        self.assertIn("rdNextBtn.disabled = !(n && n.next)", INDEX)
        go = block("function rdGo(", "if (rdPrevBtn)")
        self.assertIn("rdOpenArticle(u, rdLast, {fromStep: true})", go)
        self.assertIn("markReadUrls([u], true)", block("function rdOpenArticle(", "function pendingReason("))
        self.assertIn("rdShow({focus: !fromStep})", INDEX)
        # Stepping must not pull focus back to the close button.
        self.assertNotIn("rdX.focus()", go)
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
        self.assertIn("POD_UI_STATE", INDEX)
        self.assertIn("trSearch", INDEX)
        self.assertIn("Matches only", INDEX)
        self.assertRegex(INDEX, r"\(matchIdx \+ 1\) \+ ' / ' \+ marks\.length")

    def test_read_state_sync_hydration_migration_and_csrf_posts(self):
        self.assertIn("ed.read_urls", INDEX)
        self.assertIn("var READ_URLS = new Set()", INDEX)
        self.assertIn("function canonicalUrl(", INDEX)
        self.assertIn("function hydrateReadUrls(", INDEX)
        self.assertIn("dm_read_", INDEX)
        self.assertIn("dm_read_migrated", INDEX)
        self.assertIn("localStorage.getItem('dm_read_urls')", INDEX)
        self.assertIn("function migrateLegacyReadState(", INDEX)
        # Single and batch payloads both use the CSRF-protected helper.
        queue = block("function queueReadSync(", "function markReadUrls(")
        self.assertIn("'X-CSRF-Token': CSRF", INDEX)
        self.assertIn("apiPost('/api/state/read'", queue)
        self.assertIn("chunk.length === 1", queue)
        self.assertIn("{url: chunk[0], read: !!read}", queue)
        self.assertIn("{urls: chunk, read: !!read}", queue)
        self.assertIn("res.data.read_urls", queue)
        self.assertIn("READ_OPS", queue)
        # Optimistic UI update, then authoritative reconciliation + counter refresh.
        mark = block("function markReadUrls(", "function toggleReadUrl(")
        self.assertIn("addReadUrl", mark)
        self.assertIn("removeReadUrl", mark)
        self.assertIn("refreshReadUI()", mark)
        self.assertIn("queueReadSync(list, next)", mark)
        self.assertIn("function computeUnreadCount(", INDEX)
        self.assertIn("function refreshReadUI(", INDEX)
        self.assertIn("unreadCount", INDEX)
        self.assertIn("data-read-row", INDEX)

    def test_press_queue_pill_wired_to_drawer_and_polls_tasks(self):
        self.assertIn(
            'class="pill" id="statusPill" type="button" aria-controls="drawer" aria-expanded="false"',
            INDEX,
        )
        self.assertIn("t.closest('#openDrawerBtn,#statusPill,[data-overlay=\"drawer\"]')", INDEX)
        self.assertIn("if (typeof onDrawerShown === 'function') onDrawerShown();", INDEX)
        self.assertIn("if (typeof onDrawerHidden === 'function') onDrawerHidden();", INDEX)
        self.assertIn("fetchTasks();", INDEX)
        self.assertIn("fetch('/api/tasks'", INDEX)
        self.assertIn("var TASK_POLL_FAST_MS = 5000;", INDEX)
        self.assertIn("var TASK_POLL_IDLE_MS = 30000;", INDEX)
        self.assertIn("var TASKS_INFLIGHT = false", INDEX)
        self.assertIn("TASKS_REFETCH", INDEX)
        schedule = block("function scheduleTaskPoll(", "function ingestTasks(")
        self.assertIn("isOverlayOpen('drawer') || hasLiveTasks()", schedule)
        self.assertIn("TASK_POLL_FAST_MS", schedule)
        self.assertIn("TASK_POLL_IDLE_MS", schedule)
        self.assertIn("setTimeout(function(){", schedule)
        self.assertIn("fetchTasks();", schedule)
        fetch = block("function fetchTasks(", "function handleTaskAction(")
        self.assertIn("if (TASKS_INFLIGHT)", fetch)
        self.assertIn("TASKS_REFETCH = true", fetch)
        self.assertIn("drawerOpen() ? '' : '?view=summary'", fetch)
        self.assertIn("if (!data.compact || drawerOpen()) renderDrawer();", fetch)
        self.assertIn("TASK_POLL_TIMER", INDEX)
        self.assertIn("scheduleTaskPoll();", fetch)
        pill = block("function updatePillFromTasks(", "function hasLiveTasks(")
        for token in (
            "pill.classList.add('live')",
            "pill.classList.add('attn')",
            "pill.classList.add('idle')",
            "pill.setAttribute('data-state'",
            "taskStage(main)",
            "'1 ' + stageWord + ' · ' + fmtElapsed(currentTaskElapsed(main))",
            "b.active.length + ' active'",
            "'Needs attention · ' + n",
            "if (admin)",
            "retrying",
            "Press ready",
            "Queue idle",
        ):
            self.assertIn(token, pill, token)
        # The edition health bar no longer owns the masthead pill.
        health = block("function renderHealth(", "function resolveItemRef(")
        self.assertNotIn("statusPill", health)
        self.assertNotIn("pillText", health)

    def test_drawer_worker_heartbeat_filter_chips_and_refresh_banner(self):
        for element_id in (
            "drawerHealth",
            "drawerChips",
            "drawerRefresh",
            "drawerJobs",
            "drawerEmpty",
            "drawerScheduled",
        ):
            self.assertIn(f'id="{element_id}"', INDEX, element_id)
        for token in (
            'data-f="all"',
            'data-f="active"',
            'data-f="failed"',
            'data-f="scheduled"',
            "Failed / retry",
            "Scheduled",
            "All (0)",
            "Active (0)",
        ):
            self.assertIn(token, INDEX, token)
        health = block("function renderDrawerHealth(", "function updateDrawerChips(")
        for token in (
            "worker.last_heartbeat_at",
            "workerAgeSeconds(worker)",
            "Worker online · heartbeat ",
            "Worker stale",
            "No worker heartbeat",
            "if (admin)",
            "worker.pid",
            "worker.mode",
            "r.running",
            "cooldown_remaining",
            "Refresh cooldown · next print in ",
            "dr-refresh-banner live",
            "drawerRefresh",
        ):
            self.assertIn(token, health, token)
        age = block("function workerAgeSeconds(", "function renderDrawerHealth(")
        self.assertIn("age_seconds", age)
        self.assertIn("last_heartbeat_at", age)
        chips = block("function updateDrawerChips(", "function applyDrawerFilter(")
        for token in ("all:", "active:", "failed:", "scheduled:", "Failed / retry", "aria-pressed"):
            self.assertIn(token, chips, token)
        flt = block("function applyDrawerFilter(", "function renderDrawer(")
        self.assertIn("#drawerBody [data-state]", flt)
        self.assertIn("f === 'scheduled'", flt)
        self.assertIn("el.hidden = !show", flt)
        self.assertIn("No active jobs.", flt)
        self.assertIn("No failed or retrying jobs.", flt)
        self.assertIn("var drawerChip = t.closest('#drawerChips .chip')", INDEX)
        self.assertIn("DRAWER_FILTER", INDEX)

    def test_drawer_job_cards_timer_progress_and_admin_gating(self):
        elapsed = block("function fmtElapsed(", "function fmtCountdownSeconds(")
        self.assertIn("Math.floor(total / 60)", elapsed)
        self.assertIn("total % 60", elapsed)
        self.assertIn("':'", elapsed)
        base = block("function taskElapsedBaseAt(", "function currentTaskElapsed(")
        self.assertIn("t.elapsed_seconds", base)
        self.assertIn("t.started_at", base)
        self.assertIn("t.claimed_at", base)
        ticker = block("function tickTaskClocks(", "function syncTaskTicker(")
        for token in ("[data-elapsed-id]", "TASK_ELAPSED_BASE", "fmtElapsed(sec)", "updatePillFromTasks()"):
            self.assertIn(token, ticker, token)
        sync = block("function syncTaskTicker(", "function drawerOpen(")
        self.assertIn("setInterval(function(){ tickTaskClocks(); }, 1000)", sync)
        self.assertIn("hasLiveTasks()", sync)
        progress = block("function progressHtml(", "function renderTaskCard(")
        for token in (
            "chunk_total > 1",
            "Math.round((chunk_idx / chunk_total) * 100)",
            "role=\"progressbar\"",
            "chunk ",
            "%",
            "prog indeterminate",
            "if (active)",
            "aria-valuenow",
        ):
            self.assertIn(token, progress, token)
        card = block("function renderTaskCard(", "function fmtRetryCountdown(")
        for token in (
            "data-elapsed-id=",
            "job-elapsed",
            "progressHtml(t, true)",
            "if (admin)",
            "redactErrorText(t.last_error || '')",
            "taskDiagnosticHint(t)",
            "Retry now",
            "data-task-action=\"retry\"",
            "Dismiss",
            "data-task-action=\"dismiss\"",
            "Open AI settings ↗",
            'href="/settings#system"',
            "nonAdminFailureText(t)",
        ):
            self.assertIn(token, card, token)
        non_admin = block("function nonAdminFailureText(", "function progressHtml(")
        self.assertIn("Transcript delayed — retrying automatically", non_admin)
        self.assertIn("Transcript unavailable", non_admin)
        self.assertIn("Article delayed — retrying automatically", non_admin)
        self.assertIn("Article unavailable", non_admin)
        diag = block("function taskDiagnosticHint(", "function nonAdminFailureText(")
        for token in (
            "prefix_mismatch",
            "unreachable",
            "timeout_hint",
            "Audio path prefix mismatch",
            "ASR endpoint looks unreachable",
            "check the ASR timeout",
        ):
            self.assertIn(token, diag, token)
        redact = block("function redactErrorText(", "function taskDiagnosticHint(")
        self.assertIn("…/", redact)
        self.assertIn("s.length > 220", redact)
        action = block("function handleTaskAction(", "function onDrawerShown(")
        self.assertIn("apiPost('/api/tasks/retry', {task_id: id})", action)
        self.assertIn("apiPost('/api/tasks/dismiss', {task_id: id})", action)
        self.assertIn("taskAdmin(TASKS_DATA)", action)
        self.assertIn("'X-CSRF-Token': CSRF", INDEX)
        # Recent completed podcast tasks are capped at 5 with a done_count summary.
        buckets = block("function taskBuckets(", "function taskElapsedBaseAt(")
        self.assertIn("data.recent.slice(0, 5)", buckets)
        self.assertIn("podcast_transcribe", buckets)
        self.assertIn("done_count", buckets)
        done = block("function doneSummaryHtml(", "function renderSchedulesHtml(")
        self.assertIn("b.done_count", done)
        self.assertIn("completed task", done)

    def test_press_queue_filters_bulk_actions_and_mobile_pill(self):
        for token in (
            'id="drawerTypeFilter"',
            'id="drawerUserFilter"',
            'id="drawerBulk"',
            'id="drawerBulkRetry"',
            'id="drawerBulkDismiss"',
            'id="drawerSkipped"',
            "data-task-type=",
            "data-task-users=",
            "data-task-select=",
            "DRAWER_TYPE",
            "DRAWER_USER",
            "handleBulkTaskAction",
            "syncDrawerUserFilter",
            "updateBulkBar",
            "/api/tasks/bulk",
            "skipped outcome",
            "not counted as needing attention",
            "max-width:min(12rem, 55vw)",
            ".pill.attn{padding-right:10px}",
            ".pill .pill-text{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}",
            "document.createElement('option')",
            "TASK_BULK_NOTICE",
            "validIds",
        ):
            self.assertIn(token, INDEX, token)

    def test_truthful_scheduled_tasks_table(self):
        self.assertIn('id="drawerScheduled" data-state="scheduled"', INDEX)
        sched = block("function renderSchedulesHtml(", "function workerAgeSeconds(")
        for token in (
            "edition_print",
            "post_print_retention",
            "Auto-print",
            "cadence = 'Off'",
            "s.interval_minutes",
            "s.last_run_at",
            "s.next_run_at",
            "Post-print retention (runs after auto-print)",
            "Runs after auto-print",
            "Never run",
            "After print",
            "Scheduled tasks",
            "table class=\"sched num\"",
            "Last run",
            "Next",
            "State",
        ):
            self.assertIn(token, sched, token)
        self.assertNotIn("Sidecar retention", INDEX)
        self.assertNotIn("Daily 03:00", INDEX)

    def test_desk_ledger_rows_stack_headline_above_meta(self):
        self.assertIn(".desk .row{display:flex;flex-direction:column;", INDEX)
        self.assertIn(".desk .row .meta{display:flex;align-items:center;", INDEX)
        self.assertIn(".desk .row .meta .unread-btn{margin-left:auto}", INDEX)

    def test_podcast_audio_player_and_transcript_sync(self):
        player = block("function safePodcastAudioUrl(", "function renderPodcastBody(")
        for token in (
            "audio_streamable",
            "audio_stream_url",
            "/api/podcast/",
            "podAudio",
            "podAudioTime",
            "loadedmetadata",
            "timeupdate",
            "Audio unavailable here",
            "tr-playing",
            "seek: seek",
        ):
            self.assertIn(token, player, token)
        self.assertIn("setupPodcastAudio(rows)", INDEX)
        self.assertIn("setupPodcastAudio([])", INDEX)
        self.assertIn("function stopPodcastAudio()", INDEX)
        self.assertIn("audio.removeAttribute('src')", INDEX)
        self.assertIn("stopPodcastAudio();\n    rdKind = 'article';", INDEX)
        self.assertIn("stopPodcastAudio();\n    rdKind = 'podcast';", INDEX)
        self.assertIn("function rdModalCleanup(){\n    rdToken++;\n    stopPodcastAudio();", INDEX)
        self.assertIn("function podcastRowAt(rows, sec)", INDEX)
        self.assertIn("var best = podcastRowAt(rows, sec);", INDEX)
        self.assertIn(".tr-audio audio{", INDEX)
        self.assertIn(".tr-seg.tr-playing{", INDEX)
        self.assertIn("audioCtl.seek(sec);", INDEX)
        self.assertIn("jump(start);", INDEX)

    def test_reader_bookmark_and_note_controls(self):
        for token in (
            'id="rdBookmark"',
            'id="rdNoteBtn"',
            'id="rdNoteBox"',
            'id="rdNote"',
            'id="rdNoteSave"',
            'id="rdNoteMsg"',
            ".rd-note-box{",
            "rdLoadNote",
            "rdSaveNote",
            "rdPaintNote",
            "/api/notes?url=",
            "/api/state/note",
            "Bookmark story",
            "Private note",
            "function rdPaintBookmark(",
            "function rdSaveNote(bookmarkOverride, previousBookmark)",
            "if (tok !== rdNoteState.token) return;",
            "rdPaintBookmark(revertBook);",
            ".rd-bar{flex-wrap:wrap;padding:.3rem .4rem .3rem .75rem}",
            ".rd-bar-left{flex:1 1 100%}",
            ".rd-bar-right{flex:1 1 100%;flex-wrap:wrap;justify-content:flex-end;min-width:0}",
        ):
            self.assertIn(token, INDEX, token)

    def test_podcast_reader_has_regenerate_summary_control(self):
        self.assertIn(".tr-regen{", INDEX)
        self.assertIn("min-height:38px", INDEX)
        self.assertIn('id="rdResummarize"', INDEX)
        self.assertIn("data-pod-resummarize", INDEX)
        fn = block("function syncPodcastDigestItem(", "if (rdContent) rdContent.addEventListener")
        self.assertIn("'/resummarize'", fn)
        self.assertIn("renderPodcastBody(", fn)
        self.assertIn("syncPodcastDigestItem(", fn)

    def test_source_quality_and_self_contained_scripts(self):
        scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>.*?</script>", INDEX, flags=re.S | re.I)
        self.assertGreaterEqual(len(scripts), 2)
        # No inline event-handler attributes in the served markup.
        self.assertNotRegex(INDEX, r"<[^>]+\son[a-z]+\s*=")


if __name__ == "__main__":
    unittest.main()
