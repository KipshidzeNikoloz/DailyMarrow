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
  feed summary with a link to the original. Bookmark stories, keep private notes and export your
  saved list as JSON or Markdown.
- **Podcasts alongside the news.** Connect an Audiobookshelf server to see recent podcast episodes
  with an executive summary, key moments and a searchable, timestamped transcript. Play episodes in
  the built-in audio player, jump straight to transcript timestamps and search episode titles,
  summaries and transcripts alongside your articles. Episodes also link back to Audiobookshelf.
- **Your feeds, your rules.** Discover RSS/Atom links from a site address, see per-feed health and
  conditional-fetch caching, and set keyword include/exclude rules or mute a feed entirely.
- **Library tools.** Saved and archived stories support tags, filters and sorting; the archive has
  a guarded clear action, and Settings shows stored story counts.
- **Installable and offline-friendly.** Install Daily Marrow+ as a PWA; the service worker caches
  the app shell and bounded authenticated reading responses so recently loaded editions and stories
  remain readable offline. Logging out clears cached account data.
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

Your data lives in `./data` (accounts, sessions, editions and saved article/podcast text). To
update, stop the service or make a backup first (see [Backup and restore](#backup-and-restore)), then:

```bash
docker compose pull && docker compose up -d
```

For production, pin `MARROW_IMAGE` to a version tag (for example
`ghcr.io/kipshidzenikoloz/dailymarrow:<version>`) instead of `:latest` so you can roll back to the
previous image if needed.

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
tool. Stop the server first if you want a completely consistent snapshot. Derived caches such as
`search.db` and `feed_cache/` are left out of archives:

```bash
python3 backup.py create ./dailymarrow-backup.tar.gz
python3 backup.py restore ./dailymarrow-backup.tar.gz ./data --yes
```

Admins can also download a full archive from `GET /api/admin/backup` (requires an authenticated
admin session). A restore keeps the previous data folder as a sibling
`<name>.pre-restore-<timestamp>.tar.gz`. Lock files, temporary files and the rebuildable
`search.db` search index are excluded from archives.

Podcast audio plays directly from the read-only podcast mount through an authorized Range-capable
stream endpoint, so no separate audio server or copy is needed. Article notes/bookmarks live in
`users/<uid>/notes.json`; tags live on saved/archive entries.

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

### Running behind a reverse proxy (HTTPS)

The server does not terminate TLS itself. Put it behind a reverse proxy (Caddy, nginx, Traefik,
etc.) that serves HTTPS, and keep the app port bound to loopback or a private Docker network where
possible. If you publish it directly without TLS, session cookies, passwords and article traffic
are sent in clear text.

- Set `COOKIE_SECURE=true` when the public URL is HTTPS. Secure cookies are then issued and
  `Strict-Transport-Security` (HSTS) is sent on responses.
- Set `NEWS_TRUSTED_PROXIES` to the reverse proxy's IP addresses or CIDRs, not to client networks.
  Only those peers may supply `X-Forwarded-For` (used for rate limits and audit logs) and
  `X-Forwarded-Proto: https` (used for Secure cookie/HSTS detection). The default `127.0.0.1,::1`
  works for a proxy on the same host; Docker-network proxies need their subnet, for example
  `172.16.0.0/12`.
- Have the proxy preserve the original `Host` header and set `X-Forwarded-For` and
  `X-Forwarded-Proto`. For nginx:

```nginx
location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

Do not enable `COOKIE_SECURE` for plain-HTTP local testing, and do not trust proxy headers from
networks you do not control.

### Audiobookshelf network policy

Audiobookshelf usually runs on the Docker host or your LAN, so `ABS_ALLOW_PRIVATE_NETWORK=true` is
the default. Set `ABS_ALLOW_PRIVATE_NETWORK=false` to reject loopback/LAN/internal Audiobookshelf
URLs (and audio fallback downloads) for stricter SSRF protection.

`ABS_ALLOWED_HOSTS` is an optional comma-separated allowlist of hostnames or `host:port` values.
When set, every Audiobookshelf API URL must match an entry (hostname, `host:port`, or netloc), and
non-admin accounts cannot point Audiobookshelf at private-network targets unless their host is
allowlisted. When the allowlist is empty and `ABS_ALLOW_PRIVATE_NETWORK=true`, only administrator
accounts may use private-network Audiobookshelf targets; non-admin accounts stay limited to public
targets.

## Configuration

Most people only need the settings in `.env.example`. The essentials are:

| Setting | What it does |
| --- | --- |
| `MARROW_SECRET_KEY` | Signs sessions and protects saved tokens. Keep it secret and stable. |
| `BOOTSTRAP_ADMIN_USER` / `BOOTSTRAP_ADMIN_PASSWORD` | The first administrator account, created on first start when no accounts exist. |
| `PORT` | Port the website listens on (default `8080`). |
| `COOKIE_SECURE` | Set to `true` when the site is served over HTTPS (adds Secure cookies and HSTS). |
| `NEWS_TRUSTED_PROXIES` | Reverse-proxy IPs/CIDRs trusted for `X-Forwarded-For`/`X-Forwarded-Proto` (default `127.0.0.1,::1`). |
| `HOST` | Bind address inside the container (default `127.0.0.1` locally, `0.0.0.0` in Docker). |
| `NEWS_HOST_DIR` | Host folder for saved data (mounted at `/data` in the container). |
| `ABS_HOST_PODCAST_DIR` | Host folder containing your Audiobookshelf podcast library, mounted read-only. |
| `ABS_LOCAL_MEDIA_DIR` / `ABS_REMOTE_MEDIA_PREFIX` | Where the podcast folder appears inside the container and the path prefix Audiobookshelf reports. |
| `ABS_TOKEN_<USERNAME>` | Per-user Audiobookshelf token kept in the environment instead of on disk. |
| `ABS_ALLOWED_HOSTS` | Optional comma-separated host allowlist for Audiobookshelf API URLs; non-admin private-network ABS targets require an entry. |
| `ASR_BASE_URL` / `ASR_API_MODE` / `ASR_MODEL` | Local transcription server used for podcast episodes. |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | Local chat model used for podcast summaries and highlights. |
| `REFRESH_INTERVAL_MINUTES` | How often editions are printed automatically (`0` turns the schedule off). |

The remaining optional tuning settings are documented in `.env.example`. Readers can also enable
**Block remote article images** in Settings to stop article thumbnails and reader images loading
from publishers, configure keyword include/exclude and muted-feed rules, and manage private
bookmarks/notes. Administrators can review/revoke account sessions, inspect login throttles, use
Press Queue type/user filters and bulk retry/dismiss actions, and download backup archives from the
web UI.

## License

MIT — see [LICENSE](LICENSE). DailyMarrow+ is based on [Daily Marrow](https://github.com/doctorniz/DailyMarrow).
