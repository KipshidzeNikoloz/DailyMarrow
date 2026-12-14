<div align="center">

# DailyMarrow+ — Daily Edition Reader

**A self-hosted, multi-user daily newspaper built from RSS/Atom/YouTube feeds and transcribed podcasts.**

Forked from [Daily Marrow](https://github.com/doctorniz/DailyMarrow). Keeps the printed-newspaper front page,
fair source interleaving, pure Python 3.11 standard library back end, and strict `/read` security posture,
while adding isolated user accounts, full-text article extraction, and Audiobookshelf podcast summaries with
timestamped highlights and searchable transcripts.

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![Dependencies: none](https://img.shields.io/badge/core%20dependencies-none-2ea44f)
![License: MIT](https://img.shields.io/badge/license-MIT-blue)

</div>

---

## Features

- **Multi-user accounts.** Lightweight PBKDF2 accounts, signed `HttpOnly` session cookies, CSRF protection,
  per-user feeds/sections/settings/editions, and an optional admin UI for managing accounts.
- **Per-user Audiobookshelf.** Each account configures its own ABS URL, library IDs, and token. Tokens are read
  from `ABS_TOKEN_<USERNAME>` / `ABS_TOKEN_<ENV_NAME>` environment variables or an encrypted per-user
  `secrets.enc` vault; secrets are never written into `settings.json`.
- **Full-text article extraction.** Hybrid pipeline: bounded fetch-time extraction plus a persistent
  `backlog_worker.py` retrying overflow/failures with exponential backoff. Multi-tier extractor chain
  (`jsonld`, `readability_stdlib`, `dailymarrow_legacy`, `rss_summary`, optional `trafilatura`) with paywall
  detection, robots.txt support, SSRF/DNS-rebinding protection, and provenance metadata.
- **Podcasts from Audiobookshelf.** Discovers recent episodes through the ABS REST API, reads audio directly from
  a shared read-only mount (no re-downloading), transcribes with a local `llama.cpp`-compatible ASR server, and
  summarizes into an episode card with executive summary, key takeaways, expandable timestamped highlights, a
  searchable full transcript, and canonical Audiobookshelf links.
- **Newspaper front page.** Lead story, section desks, fair source mixing, article/podcast reader modal,
  weather, diversions, responsive light/dark themes.
- **Strict `/read` security.** Authentication required, exact allow-list scoped to the current user's edition,
  public-IP-only DNS pinning on every redirect hop, response byte caps, per-user rate limits, and sanitized
  rebuild-from-scratch HTML output.
- **Zero core dependencies.** Pure Python 3.11 stdlib (`http.server`, `urllib`, `html.parser`, `concurrent.futures`,
  `hashlib`, `hmac`, `ipaddress`, `fcntl`, …). Optional build args enable `trafilatura` and `ffmpeg`.

## Quick start (Docker Compose)

1. Copy the environment template and fill in secrets:

```bash
cp .env.example .env
# Set MARROW_SECRET_KEY (32+ random bytes), BOOTSTRAP_ADMIN_PASSWORD, ABS_HOST_PODCAST_DIR,
# ABS_TOKEN_ADMIN (or ABS_TOKEN_<USERNAME>), and ASR/LLM URLs as needed.
```

2. Start the container:

```bash
docker compose up -d --build
```

3. Open <http://localhost:8080>, sign in with the bootstrap admin account, configure ABS in **Settings**, create
   additional accounts from the admin **Accounts** tab, and trigger **Refresh**.

The compose file mounts `./data:/data` for persistent state (`users.json`, per-user settings/editions, article
and podcast sidecars, backlog queue) and mounts your Audiobookshelf podcast library read-only at
`/media/podcasts`.

### Local run (no Docker)

```bash
export NEWS_DIR=./data
export MARROW_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
export BOOTSTRAP_ADMIN_USER=admin
export BOOTSTRAP_ADMIN_PASSWORD=change-me-at-least-8-chars
python3 auth.py create-user alice --admin   # or rely on bootstrap env vars
python3 news_fetch.py --all-users
python3 news_server.py
```

## Configuration

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `NEWS_DIR` | No | `/data` in Docker, `~/.daily-marrow` locally | Persistent state root. |
| `PORT` / `NEWS_PORT` | No | `8080` | HTTP listen port. |
| `NEWS_HOST` | No | `127.0.0.1` (`0.0.0.0` in Docker) | HTTP listen address. |
| `MARROW_SECRET_KEY` | Recommended | auto-generated `.session_key` | Secret for session signing and the per-user token vault. |
| `BOOTSTRAP_ADMIN_USER` | First boot | `admin` | Initial admin username when `users.json` is absent. |
| `BOOTSTRAP_ADMIN_PASSWORD` | First boot | *(none)* | Initial admin password (min 8 chars). |
| `COOKIE_SECURE` | No | `false` | Set `true` behind HTTPS. |
| `ABS_LOCAL_MEDIA_DIR` | For podcasts | `/media/podcasts` | Local read-only podcast mount. |
| `ABS_REMOTE_MEDIA_PREFIX` | For podcasts | `/podcasts` | Prefix ABS reports in audio paths. |
| `ABS_TOKEN_<USERNAME>` | Per user | *(none)* | Per-user ABS token (never written to disk). |
| `ABS_RECENT_LIMIT` | No | `25` | Recent episodes queried per ABS library. |
| `ABS_EPISODE_URL_TEMPLATE` | No | `{base}/item/{library_item_id}?episode={episode_id}` | Canonical episode link template. |
| `PODCAST_LOOKBACK_HOURS` | No | `72` | Episode age window for the daily edition. |
| `SHARED_TRANSCRIPT_CACHE` | No | `true` | Deduplicate ASR by audio hash across users. |
| `ASR_BASE_URL` | For podcasts | *(none)* | Local `llama.cpp` ASR server base URL. |
| `ASR_API_MODE` | No | `openai` | `openai` (`/v1/audio/transcriptions`), `whisper_cpp` (`/inference`), or `llama_chat`. |
| `ASR_MODEL` / `ASR_API_KEY` | No | *(empty)* | ASR request options. |
| `ASR_TIMEOUT_SECONDS` | No | `600` | Single transcription timeout. |
| `ASR_MAX_FILE_MB` | No | `200` | Max audio size sent without chunking. |
| `ASR_CHUNK_SECONDS` | No | `0` | Optional chunk length (requires `ffmpeg`). |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | No | falls back to ASR URL/key | OpenAI-compatible chat endpoint for summaries. |
| `LLM_TIMEOUT_SECONDS` / `LLM_MAX_INPUT_CHARS` | No | `120` / `48000` | Summarization limits. |
| `EXTRACTOR_CHAIN` | No | `jsonld,readability_stdlib,dailymarrow_legacy,rss_summary` | Ordered extractor fallback chain. |
| `FETCH_EXTRACT_BUDGET_ITEMS` / `FETCH_EXTRACT_BUDGET_SECONDS` | No | `30` / `45` | Synchronous extraction budget per refresh. |
| `FETCH_ASR_BUDGET_EPISODES` | No | `0` | Episodes transcribed synchronously during refresh. |
| `EXTRACT_TIMEOUT_SECONDS` / `EXTRACT_MAX_BYTES` / `ARTICLE_MIN_WORDS` | No | `12` / `2097152` / `120` | Extraction guards. |
| `RESPECT_ROBOTS_TXT` | No | `true` | Honor robots.txt during article extraction. |
| `ARTICLE_CACHE_TTL_HOURS` | No | `168` | Reuse settled article sidecars. |
| `REFRESH_INTERVAL_MINUTES` | No | `360` | Built-in scheduler interval (`0` disables). |
| `SIDECAR_RETENTION_DAYS` | No | `14` | Prune unreferenced sidecars older than N days. |
| `WORKER_POLL_SECONDS` | No | `15` | Backlog worker polling interval. |

## Architecture & data layout

```text
/data/
├── users.json                          # Accounts (PBKDF2 hashes, roles)
├── .session_key                        # Auto-generated when MARROW_SECRET_KEY is unset
├── queue/backlog.json                  # Persistent article/podcast retry queue
├── store/articles/<sha256>.json        # Full text + provenance sidecars
├── store/podcasts/<sha256>.json        # Transcripts + summaries + highlights
└── users/<user_id>/
    ├── settings.json                   # Per-user feeds, sections, ABS config (no secrets)
    ├── secrets.enc                     # Encrypted per-user ABS token (optional)
    ├── state.json                      # Per-user fetch state / feed health
    └── edition.json                    # Compiled newspaper edition (schema v2)
```

All JSON writes use temp file + `fsync` + `os.replace`; queue/user mutations use `fcntl.flock`.

### Python modules

- `config.py` — environment parsing and defaults.
- `storage.py` — atomic JSON, file locks, sidecar IDs/helpers, backlog queue.
- `security.py` — SSRF validation, DNS-pinned fetch, robots cache, HTML sanitizer, rate limiter,
  path containment.
- `auth.py` — PBKDF2 accounts, signed sessions, CSRF, encrypted secret vault, ABS token resolution, CLI.
- `extractor.py` — multi-tier article extraction + provenance/paywall handling.
- `podcast_ingest.py` — Audiobookshelf discovery, mount path mapping, episode cards, backlog enqueueing.
- `asr_client.py` — `llama.cpp` ASR adapters + transcript summarization/extractive fallback.
- `news_fetch.py` — multi-user edition builder with cross-user feed fetch deduplication and extraction budget.
- `backlog_worker.py` — background queue processor with backoff and atomic edition patching.
- `news_server.py` — authenticated HTTP server, scoped sidecar APIs, `/read`, settings/admin endpoints.

### HTTP endpoints

| Route | Auth | Purpose |
| --- | --- | --- |
| `GET/POST /login`, `POST /logout`, `GET /api/me` | public / session | Sign in, sign out, current user + CSRF token. |
| `GET /` | session | Newspaper front page (`redirects /login`). |
| `GET /api/edition` | session | Current user's compiled edition. |
| `GET /api/article/<sidecar_id>` | session + referenced in user's edition | Article full-text sidecar. |
| `GET /api/podcast/<sidecar_id>` | session + referenced in user's edition | Podcast transcript/summary sidecar. |
| `GET /read?url=` | session + current user's edition allow-list | Cached/live article reader with strict guards. |
| `GET/POST /api/settings`, OPML import/export | session + CSRF on POST | Per-user settings and ABS configuration. |
| `POST /api/refresh` | session + CSRF | Trigger background refresh for current user. |
| `GET/POST/DELETE /api/admin/users...` | admin + CSRF on mutations | Account management. |

## CI/CD & published images

`.github/workflows/docker-build.yml` runs on every pull request and push:

1. **Unit/server tests** on Python 3.11 (`python -m unittest discover -s tests -v`).
2. **Docker smoke test** — builds the image and runs `./test-docker.sh` against a live
   container (login, CSRF, settings, security headers, non-root, health, clean shutdown).
3. **Automatic publication to GitHub Container Registry** on pushes to `main`,
   version tags `v*`, and manual `workflow_dispatch`:
   - `main` → `ghcr.io/kipshidzenikoloz/dailymarrow:latest` and `:sha-<short>`
   - `v1.2.3` → `:1.2.3`, `:1.2`, and `:latest`
   - multi-architecture `linux/amd64` + `linux/arm64`
   - Uses the built-in `GITHUB_TOKEN`; no repository secrets are required.
4. **Optional Docker Hub mirror** (`docker.io/<username>/daily-marrow`) runs only when
   `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` repository secrets are configured.

Optional Docker build arguments can be set as repository variables
`INSTALL_TRAFILATURA=1` / `INSTALL_FFMPEG=1`.

GitOps-style deploy/update:

```bash
docker compose pull && docker compose up -d
```

`docker-compose.yml` defaults to the published GHCR image via `MARROW_IMAGE` and still
supports local `docker compose up --build`.

## Testing

All tests are offline and pure `unittest`:

```bash
python3 -m unittest discover -s tests -v
```

The suite covers authentication/secret isolation, SSRF/HTML sanitization/path traversal, extractor fallbacks
and paywall/robots behavior, ASR adapters and summarization fallback, mock Audiobookshelf ingestion,
multi-user fetch/de-duplication/hybrid budget, backlog retries/patching, and live localhost server isolation.

## License

MIT — see [LICENSE](LICENSE). DailyMarrow+ is a fork of DailyMarrow, also MIT licensed.
