# DailyMarrow+ internal interfaces (implementation contract)

This file is the coordination contract for the fork implementation. Keep the
APIs below stable so independently written modules integrate cleanly.

## Core modules (already implemented)

- `config.py`: import `config` and read attributes at call time (`config.NEWS_DIR`,
  `config.EXTRACTOR_CHAIN`, `config.ASR_*`, `config.LLM_*`, `config.ABS_*`,
  `config.WORKER_*`, etc.). `config.reload()` re-reads env.
- `storage.py`:
  - `atomic_write_json(path, data)`, `read_json(path, default)`, `FileLock(path)`,
    `locked_json(path, default)`.
  - `news_dir()`, `users_db_path()`, `user_dir(uid)`, `user_settings_path(uid)`,
    `user_edition_path(uid)`, `user_state_path(uid)`, `user_secrets_path(uid)`,
    `article_store_dir()`, `podcast_store_dir()`, `backlog_path()`.
  - `canonicalize_url(url)`, `article_sidecar_id(url)`,
    `podcast_sidecar_id(audio_sha256, user_id=None, shared=None)`.
  - `read_sidecar(kind, id)`, `write_sidecar(kind, id, data)` where kind is
    `"article"` / `"podcast"`; convenience `read_article_sidecar`,
    `write_article_sidecar`, `read_podcast_sidecar`, `write_podcast_sidecar`.
  - `load_user_settings/save_user_settings`, `load_user_state/save_user_state`,
    `load_user_edition/save_user_edition`.
  - Queue: backlog schema `{"schema_version":1,"tasks":[task]}`. Task fields:
    `id`, `type` (`"article_extract"` or `"podcast_transcribe"`),
    `payload` dict, `status` (`pending|running|done|failed`), `attempts`,
    `max_attempts`, `created_at`, `updated_at`, `next_attempt_at` (unix float or
    None), `last_error`, optional `user_ids` list, optional `dedupe_key`.
    Functions: `enqueue_task(task)->id`, `claim_due_tasks(limit, now=None,
    types=None)->list`, `complete_task(id)`, `fail_task(id, backoff_sec=None,
    permanent=False, error=None)`, `update_task(id, **fields)`, `get_task(id)`,
    `list_tasks(status=None)`, `queue_size()`.
    Claiming increments `attempts`.
- `security.py`:
  - `validate_public_url(url, allow_loopback=False) -> (SplitResult, ip_str)`.
  - `safe_fetch_url(url, timeout=None, max_bytes=None, max_redirects=4,
    headers=None, allow_loopback=False, validate_redirect_host=None,
    method="GET", body=None) -> FetchResult`. `FetchResult` has `.url`,
    `.status`, `.headers` (dict), `.body` (bytes), `.content_type`,
    `.redirect_history`, `.text()`, `.header(name)`. Non-2xx statuses are
    returned normally; SSRF/size/network errors raise `UnsafeURLError`,
    `ContentTooLarge`, `FetchError`.
  - `RobotsCache(fetcher=None, ttl=None, respect=None, allow_loopback=False)`
    with `.can_fetch(url) -> bool`.
  - `sanitize_article_html(raw_html) -> str`.
  - `TokenBucketRateLimiter(limit, window=60.0)` with `.allow(key) -> bool`.
  - `safe_join_under(root_dir, target_path) -> Path | None`.
  - exceptions `UnsafeURLError`, `FetchError`, `ContentTooLarge`.
- `auth.py`:
  - `create_user`, `verify_user`, `get_user`, `list_users`, `set_password`,
    `set_role`, `delete_user`, `ensure_bootstrap_admin`.
  - `create_session(user_id, role, ttl=None)->token`,
    `verify_session(token)->session|None`, `verify_csrf(session, token)->bool`.
    Session dict keys: `uid`, `user_id`, `role`, `iat`, `exp`, `csrf`.
  - `resolve_user_abs_token(user_id, settings=None) -> str|None`.
  - vault: `secrets_vault_enabled()`, `save_user_secret(user_id, token)`,
    `load_user_secret(user_id)`, `has_user_secret(user_id)`,
    `delete_user_secret(user_id)`.
  - cookies: name `marrow_session`.

## Extractor contract (`extractor.py`)

- `extract_article(url, feed_summary="", *, chain=None, timeout=None,
  max_bytes=None, allow_loopback=False, fetcher=None, robots=None) -> dict`
  returning a complete article sidecar:
  ```json
  {"schema_version":1,"id":"<sidecar_id>","canonical_url":"...","final_url":"...",
   "title":"...","byline":"...","feed_summary":"...",
   "body_text":"paragraphs separated by \\n\\n","body_html":"<sanitized>",
   "provenance":{"status":"ok|degraded|paywalled|blocked|pending|error",
     "extractor":"jsonld|readability_stdlib|dailymarrow_legacy|trafilatura|rss_summary",
     "fallback_chain_tried":[...],"http_status":200,"content_type":"...",
     "fetched_at":"...Z","word_count":123,"char_count":456,
     "paywall_detected":false,"robots_allowed":true,"attempts":1,
     "next_retry_at":null,"last_error":null}}
  ```
  - `fetcher` injection: callable `(url, timeout=..., max_bytes=...)` returning
    `FetchResult` or object with `.status/.body/.text()/.content_type/.url`
    (tests pass loopback fetcher). If None use `security.safe_fetch_url`.
  - `robots` injection: `RobotsCache` instance (tests pass `allow_loopback=True`).
  - `status` rules: `ok` if extracted words >= `ARTICLE_MIN_WORDS`;
    `paywalled` when markers/402/403/JSON-LD not free; `blocked` for robots or
    401/451/SSRF; `degraded` if partial/short/fallback; `error` for transient
    network/5xx (retryable); always preserve `feed_summary` and return dict
    rather than raising.
- `extractors` chain names: optional `trafilatura`, `jsonld`,
  `readability_stdlib`, `dailymarrow_legacy`, `rss_summary`.

## ASR / podcast contracts (`asr_client.py`, `podcast_ingest.py`)

- `asr_client.transcribe_audio(audio_path, duration_seconds=None) -> dict`
  returns `{"status":"ok|error|too_large|pending","model":...,"language":...,
  "full_text":...,"segments":[{"id":0,"start":0.0,"end":6.4,"text":"..."}],
  "timestamps_estimated":bool,"attempts":n,"last_error":...}`.
  Supports `ASR_API_MODE=openai|whisper_cpp|llama_chat` via
  `config.ASR_BASE_URL`, streaming multipart uploads, optional ffmpeg chunking,
  `ASR_MAX_FILE_MB`.
- `asr_client.summarize_transcript(segments, episode_meta) -> dict` returns
  `{"status":"ok|degraded","model":...,"generated_at":...,"executive_summary":"...",
  "takeaways":["..."],"highlights":[{"start_sec":..,"end_sec":..,"title":"...",
  "summary":"...","quote":"..."}]}`. Calls `LLM_BASE_URL` OpenAI chat
  completions, validates timestamps `[0, duration_seconds]`; deterministic
  extractive fallback with `status:"degraded"` on any failure.
- `podcast_ingest`:
  - `AudiobookshelfClient(base_url, token, timeout=20)` with
    `list_podcast_libraries()`, `get_recent_episodes(library_id, limit=None)`,
    `get_item_expanded(item_id)`.
  - `resolve_local_audio_path(remote_path, remote_prefix=None, local_mount=None)
    -> Path | None`.
  - `build_abs_episode_url(public_url, library_item_id, episode_id,
    start_sec=None) -> str` using `config.ABS_EPISODE_URL_TEMPLATE`.
  - `discover_user_podcasts(user_id, settings, abs_token, budget=None) -> list[dict]`
    returns edition-ready podcast card dicts (schema in plan section 2.2),
    reading/writing `store/podcasts/<id>.json`, enqueueing new episodes into
    backlog (`type="podcast_transcribe"`), and transcribing up to
    `FETCH_ASR_BUDGET_EPISODES` synchronously. Must degrade cleanly on missing
    mount/API/ASR errors and never raise for a single bad episode.

## `backlog_worker.py`

- `run_once(now=None) -> dict` claims and processes due article/podcast tasks,
  patches referencing users' `edition.json` atomically, returns counts.
- `start_background(stop_event=None) -> Thread` daemon loop polling
  `config.WORKER_POLL_SECONDS`.
- CLI `python3 backlog_worker.py` runs one pass or `--loop`.

## `news_fetch.py`

- Keeps existing parsing/dedupe/interleaving helpers (`parse_feed`, `pull`,
  `reader_ok`, `dedupe_key`, `strip_html`, `clean_summary`, `item_fields`,
  `DEFAULT_SECTIONS`, `catalog_json`, etc.).
- `default_feeds.json` holds the default feed template for new users.
- `refresh_user(user_id) -> dict` writes `users/<id>/edition.json` schema v2
  (plan section 2.2) with fields `schema_version`, `edition_id`, `generated_at`,
  `user_id`, `stats`, `lead_story`, `sections`, `feed_errors`, plus backwards
  friendly `generated`, `generated_human`, `masthead_date`, `errors`, `curated`
  where useful.
- `refresh_all_users(user_ids=None) -> dict`; CLI `--user <uid>`, `--all-users`
  (default all users). Cross-user feed URL fetch deduplication. Hybrid extract
  budget (`FETCH_EXTRACT_BUDGET_ITEMS`, `FETCH_EXTRACT_BUDGET_SECONDS`),
  enqueue overflow/failures. Each edition item carries `sidecar` object.

## `news_server.py`

- Multi-user HTTP server, default port `config.PORT` (8080), host `config.HOST`.
- Routes:
  - `GET/POST /login`, `POST /logout`, `GET /api/me` (session JSON).
  - `GET /` -> `index.html` (redirect `/login` if unauthenticated).
  - `GET /api/edition` -> current user's edition JSON.
  - `GET /api/article/<sidecar_id>` -> sidecar only if referenced by user's
    edition (else 403/404).
  - `GET /api/podcast/<sidecar_id>` -> podcast sidecar only if referenced.
  - `GET /read?url=...` -> auth required, exact URL allow-list in current user's
    edition, per-user rate limit, return cached sidecar if `status=="ok"`,
    otherwise live `extract_article`, update sidecar. JSON response compatible
    with old reader (`{"ok":true,"html":...,"title":...,"byline":...,"words":...}`
    or error reason); include `body_html`, `body_text`, provenance where useful.
  - `GET /settings` -> `settings.html` (auth required).
  - `GET/POST /api/settings` -> current user settings, CSRF protected on POST;
    never return ABS token; accepts feeds/sections/abs_url/abs_public_url/
    abs_library_ids/abs_token_env, optional write-only `abs_token` when
    `auth.secrets_vault_enabled()`.
  - `POST /api/refresh` -> CSRF protected, rate-limited, triggers refresh_user
    in background; JSON status.
  - `GET /api/settings/export` OPML/XML; `POST /api/settings/import` optional.
  - Absence/presence of `abs_token` never in settings.json.
  - Admin routes `GET/POST /api/admin/users`, `DELETE /api/admin/users/<uid>`
    (create/delete/reset password), admin-only, CSRF protected for mutations.
  - `GET /api/weather`, `/weather.json`, `/diversions.json`, `/refresh-status`,
    static fonts/favicons optionally retained for old UI.
  - Background threads: optional periodic refresh scheduler
    (`REFRESH_INTERVAL_MINUTES`) and `backlog_worker.start_background()`.
  - Security headers/CSP adapted from old server; CSRF header `X-CSRF-Token`
    (also accept form field) for POST/PUT/DELETE.
  - Login sets cookie `marrow_session`; CSRF token exposed to frontend via
    `/api/me` (`{"authenticated":true,"user":{...},"csrf":"..."}`) and on login
    response. Cookie `HttpOnly`, `SameSite=Lax`, `Secure` when
    `config.COOKIE_SECURE` or trusted-proxy HTTPS.

## Frontend (`index.html`, `settings.html`, `login.html`)

- Login page posts JSON to `/login` or `/api/login` (server accepts both),
  sets cookie, redirects `/`.
- Frontend uses `/api/me`, `/api/edition`, `/api/article/<id>`,
  `/api/podcast/<id>`, `/api/settings`, CSRF header for mutations, CSRF from
  `/api/me`. Logout control.
- Podcast cards: show name, title, published time, duration, summary,
  takeaways, Key Moments accordion with timestamp links (`abs_url`), "Read
  Transcript" modal with search and clickable timestamped segments, canonical
  "Listen in Audiobookshelf" link.
- Article cards: status badge (Full text/Summary only/Extracting), read time,
  modal loads `/api/article/<id>` and falls back to `/read?url=`.
- Account menu/masthead controls: account name, Settings, Refresh, Logout.
- `settings.html` adds account/ABS panel (ABS API URL, Public URL, Library IDs,
  Token Env Var Name, write-only token when vault enabled, Test ABS Connection)
  and admin Accounts tab.
