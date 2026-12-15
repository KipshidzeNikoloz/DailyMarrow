#!/usr/bin/env python3
"""Central configuration for DailyMarrow+.

All values are read from the environment.  Secrets (API keys, tokens, the
secret key) are only ever held in memory / read from ``os.environ`` and are
never written into ``settings.json``.

Modules should import ``config`` (not individual constants) and access
attributes such as ``config.NEWS_DIR`` so tests can monkeypatch them.
"""

from __future__ import annotations

import os
from pathlib import Path


def _default_news_dir(home: Path) -> Path:
    new, old = home / ".daily-marrow", home / ".hermes" / "news"

    def has_data(d: Path) -> bool:
        return (d / "settings.json").is_file() or (d / "edition.json").is_file()

    return old if has_data(old) and not has_data(new) else new


def env_str(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def env_int(name: str, default: int, lo: int | None = None, hi: int | None = None) -> int:
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    if lo is not None and value < lo:
        value = lo
    if hi is not None and value > hi:
        value = hi
    return value


def env_float(name: str, default: float, lo: float | None = None, hi: float | None = None) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    if lo is not None and value < lo:
        value = lo
    if hi is not None and value > hi:
        value = hi
    return value


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# Module attributes populated by reload() below; declared here so static
# checkers know their types.
APP_DIR: Path
NEWS_DIR: Path
PORT: int
HOST: str
STATIC_DIR: Path
MARROW_SECRET_KEY: str
BOOTSTRAP_ADMIN_USER: str
BOOTSTRAP_ADMIN_PASSWORD: str
COOKIE_SECURE: bool
COOKIE_TTL_SECONDS: int
SESSION_KEY_FILENAME: str
ABS_LOCAL_MEDIA_DIR: Path
ABS_REMOTE_MEDIA_PREFIX: str
ABS_RECENT_LIMIT: int
ABS_EPISODE_URL_TEMPLATE: str
PODCAST_LOOKBACK_HOURS: float
SHARED_TRANSCRIPT_CACHE: bool
ABS_ALLOW_SHARED_DEFAULT_TOKEN: bool
ABS_ALLOW_PRIVATE_NETWORK: bool
ABS_TOKEN: str
ASR_BASE_URL: str
ASR_API_MODE: str
ASR_MODEL: str
ASR_API_KEY: str
ASR_TIMEOUT_SECONDS: int
ASR_MAX_FILE_MB: int
ASR_CHUNK_SECONDS: int
LLM_BASE_URL: str
LLM_MODEL: str
LLM_API_KEY: str
LLM_TIMEOUT_SECONDS: int
LLM_MAX_INPUT_CHARS: int
EXTRACTOR_CHAIN: list[str]
FETCH_EXTRACT_BUDGET_ITEMS: int
FETCH_EXTRACT_BUDGET_SECONDS: float
FETCH_ASR_BUDGET_EPISODES: int
EXTRACT_TIMEOUT_SECONDS: float
EXTRACT_MAX_BYTES: int
ARTICLE_MIN_WORDS: int
RESPECT_ROBOTS_TXT: bool
ARTICLE_CACHE_TTL_HOURS: float
EXTRACT_MAX_RETRIES: int
EXTRACT_WORKERS: int
REFRESH_INTERVAL_MINUTES: int
SIDECAR_RETENTION_DAYS: int
WORKER_POLL_SECONDS: float
WORKER_EXTRACT_CONCURRENCY: int
WORKER_ASR_CONCURRENCY: int
WORKER_TASK_STALE_SECONDS: int
ROBOTS_CACHE_TTL_SECONDS: float
REFRESH_COOLDOWN_SECONDS: int
READ_RATE_PER_MINUTE: int
LOGIN_RATE_PER_MINUTE: int

def reload() -> None:
    """Re-read every configuration value from ``os.environ``."""
    app_dir = Path(__file__).resolve().parent
    asr_base_url = env_str("ASR_BASE_URL", "").rstrip("/")
    asr_api_key = env_str("ASR_API_KEY", "")
    values = {
        "APP_DIR": app_dir,
        "NEWS_DIR": Path(os.environ.get("NEWS_DIR") or _default_news_dir(Path.home())).resolve(),
        "PORT": env_int("PORT", 8080, 1, 65535),
        "HOST": env_str("HOST", "127.0.0.1"),
        "STATIC_DIR": Path(os.environ.get("NEWS_STATIC_DIR", str(app_dir))).resolve(),
        # Auth / secrets
        "MARROW_SECRET_KEY": env_str("MARROW_SECRET_KEY", ""),
        "BOOTSTRAP_ADMIN_USER": env_str("BOOTSTRAP_ADMIN_USER", "admin"),
        "BOOTSTRAP_ADMIN_PASSWORD": env_str("BOOTSTRAP_ADMIN_PASSWORD", ""),
        "COOKIE_SECURE": env_bool("COOKIE_SECURE", False),
        "COOKIE_TTL_SECONDS": env_int("SESSION_TTL_SECONDS", 14 * 24 * 3600, 300, 365 * 24 * 3600),
        "SESSION_KEY_FILENAME": ".session_key",
        # Audiobookshelf / podcasts
        "ABS_LOCAL_MEDIA_DIR": Path(env_str("ABS_LOCAL_MEDIA_DIR", "/media/podcasts")).resolve(),
        "ABS_REMOTE_MEDIA_PREFIX": env_str("ABS_REMOTE_MEDIA_PREFIX", "/podcasts"),
        "ABS_RECENT_LIMIT": env_int("ABS_RECENT_LIMIT", 25, 1, 500),
        "ABS_EPISODE_URL_TEMPLATE": env_str(
            "ABS_EPISODE_URL_TEMPLATE",
            "{base}/item/{library_item_id}?episode={episode_id}",
        ),
        "PODCAST_LOOKBACK_HOURS": env_float("PODCAST_LOOKBACK_HOURS", 72, 0, 24 * 365),
        "SHARED_TRANSCRIPT_CACHE": env_bool("SHARED_TRANSCRIPT_CACHE", True),
        "ABS_ALLOW_SHARED_DEFAULT_TOKEN": env_bool("ABS_ALLOW_SHARED_DEFAULT_TOKEN", False),
        "ABS_ALLOW_PRIVATE_NETWORK": env_bool("ABS_ALLOW_PRIVATE_NETWORK", True),
        "ABS_TOKEN": env_str("ABS_TOKEN", ""),
        # llama.cpp ASR / LLM
        "ASR_BASE_URL": asr_base_url,
        "ASR_API_MODE": env_str("ASR_API_MODE", "openai").strip().lower(),
        "ASR_MODEL": env_str("ASR_MODEL", ""),
        "ASR_API_KEY": asr_api_key,
        "ASR_TIMEOUT_SECONDS": env_int("ASR_TIMEOUT_SECONDS", 600, 1, 24 * 3600),
        "ASR_MAX_FILE_MB": env_int("ASR_MAX_FILE_MB", 200, 1, 100_000),
        "ASR_CHUNK_SECONDS": env_int("ASR_CHUNK_SECONDS", 0, 0, 24 * 3600),
        "LLM_BASE_URL": (env_str("LLM_BASE_URL", "") or asr_base_url).rstrip("/"),
        "LLM_MODEL": env_str("LLM_MODEL", ""),
        "LLM_API_KEY": env_str("LLM_API_KEY", "") or asr_api_key,
        "LLM_TIMEOUT_SECONDS": env_int("LLM_TIMEOUT_SECONDS", 120, 1, 24 * 3600),
        "LLM_MAX_INPUT_CHARS": env_int("LLM_MAX_INPUT_CHARS", 48000, 1000, 10_000_000),
        # Article extraction
        "EXTRACTOR_CHAIN": [
            s.strip().lower()
            for s in env_str(
                "EXTRACTOR_CHAIN",
                "jsonld,readability_stdlib,dailymarrow_legacy,rss_summary",
            ).split(",")
            if s.strip()
        ],
        "FETCH_EXTRACT_BUDGET_ITEMS": env_int("FETCH_EXTRACT_BUDGET_ITEMS", 30, 0, 100_000),
        "FETCH_EXTRACT_BUDGET_SECONDS": env_float("FETCH_EXTRACT_BUDGET_SECONDS", 45.0, 0, 24 * 3600),
        "FETCH_ASR_BUDGET_EPISODES": env_int("FETCH_ASR_BUDGET_EPISODES", 0, 0, 1000),
        "EXTRACT_TIMEOUT_SECONDS": env_float("EXTRACT_TIMEOUT_SECONDS", 12.0, 0.5, 300),
        "EXTRACT_MAX_BYTES": env_int("EXTRACT_MAX_BYTES", 2 * 1024 * 1024, 1024, 100 * 1024 * 1024),
        "ARTICLE_MIN_WORDS": env_int("ARTICLE_MIN_WORDS", 120, 0, 100_000),
        "RESPECT_ROBOTS_TXT": env_bool("RESPECT_ROBOTS_TXT", True),
        "ARTICLE_CACHE_TTL_HOURS": env_float("ARTICLE_CACHE_TTL_HOURS", 168, 0, 24 * 365 * 10),
        "EXTRACT_MAX_RETRIES": env_int("EXTRACT_MAX_RETRIES", 3, 0, 100),
        "EXTRACT_WORKERS": env_int("EXTRACT_WORKERS", 6, 1, 128),
        # Scheduler / worker
        "REFRESH_INTERVAL_MINUTES": env_int("REFRESH_INTERVAL_MINUTES", 360, 0, 60 * 24 * 365),
        "SIDECAR_RETENTION_DAYS": env_int("SIDECAR_RETENTION_DAYS", 14, 0, 100_000),
        "WORKER_POLL_SECONDS": env_float("WORKER_POLL_SECONDS", 15.0, 0.05, 3600),
        "WORKER_EXTRACT_CONCURRENCY": env_int("WORKER_EXTRACT_CONCURRENCY", 2, 1, 64),
        "WORKER_ASR_CONCURRENCY": env_int("WORKER_ASR_CONCURRENCY", 1, 1, 16),
        "WORKER_TASK_STALE_SECONDS": env_int("WORKER_TASK_STALE_SECONDS", 1800, 60, 86400),
        # Security / politeness
        "ROBOTS_CACHE_TTL_SECONDS": env_float("ROBOTS_CACHE_TTL_SECONDS", 6 * 3600, 0, 7 * 24 * 3600),
        "REFRESH_COOLDOWN_SECONDS": env_int("REFRESH_COOLDOWN_SECONDS", 900, 0, 24 * 3600),
        "READ_RATE_PER_MINUTE": env_int("READ_RATE_PER_MINUTE", 20, 1, 100_000),
        "LOGIN_RATE_PER_MINUTE": env_int("LOGIN_RATE_PER_MINUTE", 10, 1, 100_000),
    }
    globals().update(values)


reload()
