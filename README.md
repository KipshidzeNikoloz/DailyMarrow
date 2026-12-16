<div align="center">

# DailyMarrow+

**A personal daily newspaper for your own server.**

DailyMarrow+ turns your RSS, Atom and YouTube feeds into a calm, newspaper-style front page,
adds full article text from the web, and brings recent Audiobookshelf podcast episodes in as
readable summaries with transcripts. Each reader gets their own account, feeds, layout and
Audiobookshelf connection.

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![License: MIT](https://img.shields.io/badge/license-MIT-blue)

</div>

---

## What you get

- **Your own front page.** A lead story, section desks and multi-column layout, with stories mixed
  fairly across sources so one outlet never dominates the page.
- **A clean reader.** Open a story to read its full text in a distraction-free view, with ads,
  navigation and paywall clutter removed. If a publisher blocks access, the card falls back to the
  feed summary with a link to the original.
- **Podcasts alongside the news.** Connect an Audiobookshelf server to see recent podcast episodes
  with an executive summary, key moments and a searchable, timestamped transcript. Episodes link
  straight back to Audiobookshelf.
- **Separate accounts.** Everyone signs in to their own edition with their own feed list, section
  order, weather location and Audiobookshelf connection. Administrators can add or remove accounts.
- **Weather and diversions.** A forecast row for your chosen town, plus the comic, puzzles and other
  features you want on the back page.
- **Yours to run.** Lightweight, self-hosted and private. Works on a small server or a Raspberry Pi.

## Quick start (Docker Compose)

1. Copy the example environment file and fill in your secrets:

```bash
cp .env.example .env
```

At a minimum, set a long random value for `MARROW_SECRET_KEY` and choose a first-admin password for
`BOOTSTRAP_ADMIN_PASSWORD`. Edit the other values if you want podcasts or a custom data folder.

2. Start the service:

```bash
docker compose up -d
```

3. Open <http://localhost:8080>, sign in with the admin account from `.env`, then open **Settings**
   to choose your feeds and configure Audiobookshelf if you use it.

Your data lives in `./data` (accounts, editions and saved article/podcast text). To update:

```bash
docker compose pull && docker compose up -d
```

### Podcasts with Audiobookshelf

1. Mount your Audiobookshelf podcast folder read-only on the host and point `ABS_HOST_PODCAST_DIR`
   in `.env` at it.
2. In **Settings → Account → Audiobookshelf & podcasts**, enter the Audiobookshelf API URL and
   public URL, plus library IDs if you want to limit which podcast libraries are used.
3. Provide an Audiobookshelf API token, either by entering it in Settings (when secure token storage
   is enabled) or by setting `ABS_TOKEN_<USERNAME>` in the server environment and entering the
   variable name in Settings.
4. If you have a local `llama.cpp`-compatible transcription and chat server, set `ASR_BASE_URL`
   (and optionally `LLM_BASE_URL` / `LLM_MODEL`) in `.env`. Without one, episodes still appear with
   their show notes and Audiobookshelf links.

### Backup and restore

The whole server data folder (`NEWS_DIR`, usually `./data`) can be archived with the stdlib backup
tool. Stop the server first if you want a completely consistent snapshot:

```bash
python3 backup.py create ./dailymarrow-backup.tar.gz
python3 backup.py restore ./dailymarrow-backup.tar.gz ./data --yes
```

Admins can also download a full archive from `GET /api/admin/backup` (requires an authenticated
admin session). A restore keeps the previous data folder as a sibling
`<name>.pre-restore-<timestamp>.tar.gz`. Lock files, temporary files and the rebuildable
`search.db` search index are excluded from archives.

For operations, `GET /healthz` is a liveness probe and `GET /readyz` checks the worker heartbeat,
writable data folder, free disk space (see `READINESS_MIN_FREE_MB`), backlog and search index.
Security/account actions are appended as JSON lines to `NEWS_DIR/audit.log`; admins can inspect the
latest entries at `GET /api/admin/audit?limit=100`. On startup the server stamps missing
`schema_version` fields on versioned data documents and refuses to start if it finds a newer schema
version than it supports.

## Local run (without Docker)

```bash
export NEWS_DIR=./data
export MARROW_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
export BOOTSTRAP_ADMIN_USER=admin
export BOOTSTRAP_ADMIN_PASSWORD=change-me-now
python3 news_server.py
```

Then open <http://localhost:8080>. Accounts can also be managed from the command line:

```bash
python3 auth.py create-user alice --admin
python3 news_fetch.py --all-users
```

## Configuration

Most people only need the settings in `.env.example`. The essentials are:

| Setting | What it does |
| --- | --- |
| `MARROW_SECRET_KEY` | Signs sessions and protects saved tokens. Keep it secret and stable. |
| `BOOTSTRAP_ADMIN_USER` / `BOOTSTRAP_ADMIN_PASSWORD` | The first administrator account, created on first start when no accounts exist. |
| `PORT` | Port the website listens on (default `8080`). |
| `COOKIE_SECURE` | Set to `true` when the site is served over HTTPS (adds Secure cookies and HSTS). |
| `NEWS_TRUSTED_PROXIES` | Reverse-proxy IPs/CIDRs trusted for `X-Forwarded-For`/`X-Forwarded-Proto` (default `127.0.0.1,::1`). |
| `NEWS_HOST_DIR` | Host folder for saved data (mounted at `/data` in the container). |
| `ABS_HOST_PODCAST_DIR` | Host folder containing your Audiobookshelf podcast library, mounted read-only. |
| `ABS_LOCAL_MEDIA_DIR` / `ABS_REMOTE_MEDIA_PREFIX` | Where the podcast folder appears inside the container and the path prefix Audiobookshelf reports. |
| `ABS_TOKEN_<USERNAME>` | Per-user Audiobookshelf token kept in the environment instead of on disk. |
| `ABS_ALLOWED_HOSTS` | Optional comma-separated host allowlist for Audiobookshelf API URLs; non-admin private-network ABS targets require an entry. |
| `ASR_BASE_URL` / `ASR_API_MODE` / `ASR_MODEL` | Local transcription server used for podcast episodes. |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | Local chat model used for podcast summaries and highlights. |
| `REFRESH_INTERVAL_MINUTES` | How often editions are printed automatically (`0` turns the schedule off). |

The remaining optional tuning settings are documented in `.env.example`.

## License

MIT — see [LICENSE](LICENSE). DailyMarrow+ is based on [Daily Marrow](https://github.com/doctorniz/DailyMarrow).
