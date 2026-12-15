# AGENTS.md

## Project shape

DailyMarrow+ is a self-hosted, multi-user newspaper-style RSS/Atom/YouTube reader with
Audiobookshelf podcast summaries. Backend is Python 3.11+, standard library only (no
`requirements.txt`). Frontend is three self-contained HTML files with no bundler or JS
dependencies. Docker Compose is the primary deployment path.

## Commands

```bash
# Run locally (defaults to 127.0.0.1:8080; see .env.example for all settings)
NEWS_DIR=./data \
MARROW_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')" \
BOOTSTRAP_ADMIN_USER=admin BOOTSTRAP_ADMIN_PASSWORD=change-me-now \
python3 news_server.py

# All tests (offline, loopback mocks + temp NEWS_DIR, ~8s)
python3 -m unittest discover -s tests -v

# Focused test file / test name
python3 -m unittest discover -s tests -p 'test_server.py' -v
python3 -m unittest discover -s tests -p 'test_server.py' -k AuthTests -v

# Lint (same as CI; pyproject.toml sets line-length 120, rules E/F/B/I/UP)
ruff check .

# Docker image smoke test (builds, starts, checks auth/CSP/health/non-root/shutdown)
./test-docker.sh
SKIP_BUILD=1 IMAGE=daily-marrow-plus:test ./test-docker.sh
```

Other CLIs: `python3 auth.py {create-user,delete-user,reset-password,set-role,list-users}`,
`python3 news_fetch.py --user <id>` (or `--all-users`), `python3 backlog_worker.py [--loop]`.
`news_server.py` starts the backlog worker and refresh scheduler itself.

## GitHub workflow

- When asked to fix or implement repository work, create a GitHub issue and a **small, atomic PR**
  for each discrete fix/feature; do not bundle unrelated changes into one PR. Reference the issue
  in the PR body and keep every branch independently testable.

## High-signal conventions and gotchas

- **Run tests via `discover -s tests`.** Test modules prepend the repo root and import
  `_support` as a top-level module, so direct paths like `python3 -m unittest tests/test_x.py`
  or dotted module names fail. Tests mutate process-global config/env and must stay offline.
- **Target Python 3.11** (CI and Docker pin 3.11 even if local Python is newer). Do not add
  runtime dependencies. Optional `trafilatura` and `ffmpeg` are installed only through Docker
  build args `INSTALL_TRAFILATURA=1` / `INSTALL_FFMPEG=1`.
- **Import `config` as a module**, never `from config import X`; read `config.X` at call time so
  tests can monkeypatch attributes. `config.reload()` re-reads env; `config.sync_ai_runtime()`
  overlays WebUI AI settings (`$NEWS_DIR/ai_config.json`) onto env defaults unless
  `AI_CONFIG_ENV_LOCK=true`. Secrets live in encrypted vault files, never `settings.json`.
- **All JSON persistence goes through `storage.py`** (atomic temp+fsync+replace, `FileLock` /
  `locked_json` under `NEWS_DIR`). Do not write JSON files ad hoc. Layout:
  `users.json`, `users/<uid>/{settings,edition,state,reserve}.json`,
  `store/articles`, `store/podcasts`, `queue/{backlog,live_stages,worker_status,scheduler_status}.json`.
- **Outbound fetching belongs in `security.py`** (SSRF checks, robots.txt, size limits, safe
  redirects, sanitization, rate limits, path containment). Do not bypass with raw `urllib`.
- **Frontend CSP is hash-based.** `news_server.py` computes `script-src` SHA-256 hashes for every
  bare inline `<script>...</script>` block in the HTML files. Keep scripts as bare `<script>` tags
  (no `type`, `src`, or other attributes); inline `style` remains allowed via `'unsafe-inline'`.
  No JS build step: edit `index.html`, `settings.html`, `login.html` directly. Static tests enforce
  exact DOM/CSS tokens, design-token palettes (no pure black), and CSP-safe scripts; settings
  scripts are syntax-checked with `node --check` when Node is available.
- **Docker copies files explicitly.** A new Python module or static/frontend asset must be added to
  the `COPY` lines in `Dockerfile` (`.dockerignore` excludes docs, tests, and dotfiles). The
  container starts as root only to chown `/data`, then drops to uid 10001.
- **Entrypoints / boundaries:**
  - `news_server.py`: stdlib threaded HTTP server, auth/CSRF routes, static serving, background
    threads, CLI `--host/--port`.
  - `news_fetch.py`: per-user feed fetch pipeline, edition building, article/podcast sidecar
    attachment and queueing.
  - `backlog_worker.py`: claims `queue/backlog.json` tasks (article extraction, podcast ASR) and
    patches affected users' `edition.json`.
  - `auth.py`: accounts (`users.json`), PBKDF2 passwords, signed sessions, CSRF, encrypted secret
    vault, bootstrap admin, CLI.
  - `security.py`: SSRF/robots/safe HTTP/sanitization/rate limiting/path checks.
  - `extractor.py`: tiered `extract_article()` pipeline (JSON-LD, readability, legacy, RSS
    fallback; optional trafilatura). `podcast_ingest.py` + `asr_client.py`: Audiobookshelf
    discovery, read-only local audio mount mapping, local llama.cpp ASR/LLM calls.
  - `settings_io.py` (validation/OPML), `diversions.py`, `weather.py`, `text_utils.py`,
    `config.py` (env source of truth).
- CI (`.github/workflows/docker-build.yml`) runs `ruff check .`, the unittest suite, then
  `test-docker.sh`; pushes to `main`/`v*` tags publish multi-arch images. Check `README.md` and
  `.env.example` for deployment settings rather than duplicating them.
