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


def reload() -> None:
    """Re-read every configuration value from ``os.environ``."""
    global NEWS_DIR, PORT, NEWS_PORT, HOST, NEWS_HOST, STATIC_DIR, APP_DIR
    global MARROW_SECRET_KEY, SECRET_KEY, BOOTSTRAP_ADMIN_USER, BOOTSTRAP_ADMIN_PASSWORD
    global COOKIE_SECURE, COOKIE_TTL_SECONDS, SESSION_KEY_FILENAME
    global ABS_LOCAL_MEDIA_DIR, ABS_REMOTE_MEDIA_PREFIX, ABS_RECENT_LIMIT
    global ABS_EPISODE_URL_TEMPLATE, PODCAST_LOOKBACK_HOURS, SHARED_TRANSCRIPT_CACHE
    global ABS_ALLOW_SHARED_DEFAULT_TOKEN, ABS_TOKEN
    global ASR_BASE_URL, ASR_API_MODE, ASR_MODEL, ASR_API_KEY, ASR_TIMEOUT_SECONDS
    global ASR_MAX_FILE_MB, ASR_CHUNK_SECONDS
    global LLM_BASE_URL, LLM_MODEL, LLM_API_KEY, LLM_TIMEOUT_SECONDS, LLM_MAX_INPUT_CHARS
    global EXTRACTOR_CHAIN, FETCH_EXTRACT_BUDGET_ITEMS, FETCH_EXTRACT_BUDGET_SECONDS
    global FETCH_ASR_BUDGET_EPISODES, EXTRACT_TIMEOUT_SECONDS, EXTRACT_MAX_BYTES
    global ARTICLE_MIN_WORDS, RESPECT_ROBOTS_TXT, ARTICLE_CACHE_TTL_HOURS
    global EXTRACT_MAX_RETRIES, EXTRACT_WORKERS
    global REFRESH_INTERVAL_MINUTES, SIDECAR_RETENTION_DAYS
    global WORKER_POLL_SECONDS, WORKER_EXTRACT_CONCURRENCY, WORKER_ASR_CONCURRENCY
    global ROBOTS_CACHE_TTL_SECONDS, HOST_REQUEST_DELAY_SECONDS
    global REFRESH_COOLDOWN_SECONDS, READ_RATE_PER_MINUTE, LOGIN_RATE_PER_MINUTE

    APP_DIR = Path(__file__).resolve().parent
    NEWS_DIR = Path(os.environ.get("NEWS_DIR") or _default_news_dir(Path.home())).resolve()
    PORT = env_int("PORT", env_int("NEWS_PORT", 8080), 1, 65535)
    NEWS_PORT = PORT
    HOST = env_str("NEWS_HOST", "127.0.0.1")
    NEWS_HOST = HOST
    STATIC_DIR = Path(os.environ.get("NEWS_STATIC_DIR", str(APP_DIR))).resolve()

    # Auth / secrets -------------------------------------------------------
    MARROW_SECRET_KEY = env_str("MARROW_SECRET_KEY", "")
    SECRET_KEY = MARROW_SECRET_KEY
    BOOTSTRAP_ADMIN_USER = env_str("BOOTSTRAP_ADMIN_USER", "admin")
    BOOTSTRAP_ADMIN_PASSWORD = env_str("BOOTSTRAP_ADMIN_PASSWORD", "")
    COOKIE_SECURE = env_bool("COOKIE_SECURE", False)
    COOKIE_TTL_SECONDS = env_int("SESSION_TTL_SECONDS", 14 * 24 * 3600, 300, 365 * 24 * 3600)
    SESSION_KEY_FILENAME = ".session_key"

    # Audiobookshelf / podcasts -------------------------------------------
    ABS_LOCAL_MEDIA_DIR = Path(env_str("ABS_LOCAL_MEDIA_DIR", "/media/podcasts")).resolve()
    ABS_REMOTE_MEDIA_PREFIX = env_str("ABS_REMOTE_MEDIA_PREFIX", "/podcasts")
    ABS_RECENT_LIMIT = env_int("ABS_RECENT_LIMIT", 25, 1, 500)
    ABS_EPISODE_URL_TEMPLATE = env_str(
        "ABS_EPISODE_URL_TEMPLATE",
        "{base}/item/{library_item_id}?episode={episode_id}",
    )
    PODCAST_LOOKBACK_HOURS = env_float("PODCAST_LOOKBACK_HOURS", 72, 0, 24 * 365)
    SHARED_TRANSCRIPT_CACHE = env_bool("SHARED_TRANSCRIPT_CACHE", True)
    ABS_ALLOW_SHARED_DEFAULT_TOKEN = env_bool("ABS_ALLOW_SHARED_DEFAULT_TOKEN", False)
    ABS_TOKEN = env_str("ABS_TOKEN", "")

    # llama.cpp ASR / LLM --------------------------------------------------
    ASR_BASE_URL = env_str("ASR_BASE_URL", "").rstrip("/")
    ASR_API_MODE = env_str("ASR_API_MODE", "openai").strip().lower()
    ASR_MODEL = env_str("ASR_MODEL", "")
    ASR_API_KEY = env_str("ASR_API_KEY", "")
    ASR_TIMEOUT_SECONDS = env_int("ASR_TIMEOUT_SECONDS", 600, 1, 24 * 3600)
    ASR_MAX_FILE_MB = env_int("ASR_MAX_FILE_MB", 200, 1, 100_000)
    ASR_CHUNK_SECONDS = env_int("ASR_CHUNK_SECONDS", 0, 0, 24 * 3600)

    LLM_BASE_URL = (env_str("LLM_BASE_URL", "") or ASR_BASE_URL).rstrip("/")
    LLM_MODEL = env_str("LLM_MODEL", "")
    LLM_API_KEY = env_str("LLM_API_KEY", "") or ASR_API_KEY
    LLM_TIMEOUT_SECONDS = env_int("LLM_TIMEOUT_SECONDS", 120, 1, 24 * 3600)
    LLM_MAX_INPUT_CHARS = env_int("LLM_MAX_INPUT_CHARS", 48000, 1000, 10_000_000)

    # Article extraction ---------------------------------------------------
    EXTRACTOR_CHAIN = [
        s.strip().lower()
        for s in env_str(
            "EXTRACTOR_CHAIN",
            "jsonld,readability_stdlib,dailymarrow_legacy,rss_summary",
        ).split(",")
        if s.strip()
    ]
    FETCH_EXTRACT_BUDGET_ITEMS = env_int("FETCH_EXTRACT_BUDGET_ITEMS", 30, 0, 100_000)
    FETCH_EXTRACT_BUDGET_SECONDS = env_float("FETCH_EXTRACT_BUDGET_SECONDS", 45.0, 0, 24 * 3600)
    FETCH_ASR_BUDGET_EPISODES = env_int("FETCH_ASR_BUDGET_EPISODES", 0, 0, 1000)
    EXTRACT_TIMEOUT_SECONDS = env_float("EXTRACT_TIMEOUT_SECONDS", 12.0, 0.5, 300)
    EXTRACT_MAX_BYTES = env_int("EXTRACT_MAX_BYTES", 2 * 1024 * 1024, 1024, 100 * 1024 * 1024)
    ARTICLE_MIN_WORDS = env_int("ARTICLE_MIN_WORDS", 120, 0, 100_000)
    RESPECT_ROBOTS_TXT = env_bool("RESPECT_ROBOTS_TXT", True)
    ARTICLE_CACHE_TTL_HOURS = env_float("ARTICLE_CACHE_TTL_HOURS", 168, 0, 24 * 365 * 10)
    EXTRACT_MAX_RETRIES = env_int("EXTRACT_MAX_RETRIES", 3, 0, 100)
    EXTRACT_WORKERS = env_int("EXTRACT_WORKERS", 6, 1, 128)

    # Scheduler / worker ---------------------------------------------------
    REFRESH_INTERVAL_MINUTES = env_int("REFRESH_INTERVAL_MINUTES", 360, 0, 60 * 24 * 365)
    SIDECAR_RETENTION_DAYS = env_int("SIDECAR_RETENTION_DAYS", 14, 0, 100_000)
    WORKER_POLL_SECONDS = env_float("WORKER_POLL_SECONDS", 15.0, 0.05, 3600)
    WORKER_EXTRACT_CONCURRENCY = env_int("WORKER_EXTRACT_CONCURRENCY", 2, 1, 64)
    WORKER_ASR_CONCURRENCY = env_int("WORKER_ASR_CONCURRENCY", 1, 1, 16)

    # Security / politeness ------------------------------------------------
    ROBOTS_CACHE_TTL_SECONDS = env_float("ROBOTS_CACHE_TTL_SECONDS", 6 * 3600, 0, 7 * 24 * 3600)
    HOST_REQUEST_DELAY_SECONDS = env_float("HOST_REQUEST_DELAY_SECONDS", 0.0, 0.0, 60)
    REFRESH_COOLDOWN_SECONDS = env_int("REFRESH_COOLDOWN_SECONDS", 900, 0, 24 * 3600)
    READ_RATE_PER_MINUTE = env_int("READ_RATE_PER_MINUTE", 20, 1, 100_000)
    LOGIN_RATE_PER_MINUTE = env_int("LOGIN_RATE_PER_MINUTE", 10, 1, 100_000)


# Populate module attributes on import.
for _name in (
    "APP_DIR", "NEWS_DIR", "PORT", "NEWS_PORT", "HOST", "NEWS_HOST", "STATIC_DIR",
    "MARROW_SECRET_KEY", "SECRET_KEY", "BOOTSTRAP_ADMIN_USER", "BOOTSTRAP_ADMIN_PASSWORD",
    "COOKIE_SECURE", "COOKIE_TTL_SECONDS", "SESSION_KEY_FILENAME",
    "ABS_LOCAL_MEDIA_DIR", "ABS_REMOTE_MEDIA_PREFIX", "ABS_RECENT_LIMIT",
    "ABS_EPISODE_URL_TEMPLATE", "PODCAST_LOOKBACK_HOURS", "SHARED_TRANSCRIPT_CACHE",
    "ABS_ALLOW_SHARED_DEFAULT_TOKEN", "ABS_TOKEN",
    "ASR_BASE_URL", "ASR_API_MODE", "ASR_MODEL", "ASR_API_KEY", "ASR_TIMEOUT_SECONDS",
    "ASR_MAX_FILE_MB", "ASR_CHUNK_SECONDS",
    "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_TIMEOUT_SECONDS", "LLM_MAX_INPUT_CHARS",
    "EXTRACTOR_CHAIN", "FETCH_EXTRACT_BUDGET_ITEMS", "FETCH_EXTRACT_BUDGET_SECONDS",
    "FETCH_ASR_BUDGET_EPISODES", "EXTRACT_TIMEOUT_SECONDS", "EXTRACT_MAX_BYTES",
    "ARTICLE_MIN_WORDS", "RESPECT_ROBOTS_TXT", "ARTICLE_CACHE_TTL_HOURS",
    "EXTRACT_MAX_RETRIES", "EXTRACT_WORKERS",
    "REFRESH_INTERVAL_MINUTES", "SIDECAR_RETENTION_DAYS",
    "WORKER_POLL_SECONDS", "WORKER_EXTRACT_CONCURRENCY", "WORKER_ASR_CONCURRENCY",
    "ROBOTS_CACHE_TTL_SECONDS", "HOST_REQUEST_DELAY_SECONDS",
    "REFRESH_COOLDOWN_SECONDS", "READ_RATE_PER_MINUTE", "LOGIN_RATE_PER_MINUTE",
):
    globals().setdefault(_name, None)
reload()
