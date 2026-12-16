"""Persistent HTTP validator cache (ETag / Last-Modified) for RSS/Atom feeds."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from pathlib import Path

import storage

MAX_CACHE_ENTRIES = 500


def cache_dir() -> Path:
    return storage.news_dir() / "feed_cache"


def _paths(url: str) -> tuple[Path, Path]:
    key = hashlib.sha256(str(url or "").encode("utf-8")).hexdigest()
    root = cache_dir()
    return root / f"{key}.json", root / f"{key}.body"


def _lock_path() -> Path:
    return cache_dir() / ".feed_cache.lock"


def _ensure_dir() -> Path:
    root = cache_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(root, 0o700)
    return root


def load(url: str) -> dict | None:
    """Return cached ``{etag, last_modified, body}`` for *url*, or None."""
    if not url:
        return None
    meta_path, body_path = _paths(url)
    if not meta_path.is_file():
        return None
    with storage.FileLock(_lock_path()):
        try:
            meta = json.loads(meta_path.read_text("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        if not isinstance(meta, dict) or meta.get("url") != url:
            return None
        etag = str(meta.get("etag") or "")
        last_modified = str(meta.get("last_modified") or "")
        if not etag and not last_modified:
            return None
        expected_hash = str(meta.get("body_sha256") or "")
        if not expected_hash:
            return None
        try:
            body = body_path.read_bytes()
        except OSError:
            return None
        if not body or hashlib.sha256(body).hexdigest() != expected_hash:
            return None
        return {"etag": etag, "last_modified": last_modified, "body": body}


def _prune() -> None:
    root = cache_dir()
    metas = []
    try:
        candidates = list(root.glob("*.json"))
    except OSError:
        return
    for path in candidates:
        try:
            metas.append((path.stat().st_mtime, path))
        except OSError:
            continue
    metas.sort(key=lambda pair: pair[0])
    overflow = len(metas) - MAX_CACHE_ENTRIES
    for _mtime, path in metas[: max(0, overflow)]:
        with contextlib.suppress(OSError):
            path.unlink()
        with contextlib.suppress(OSError):
            path.with_suffix(".body").unlink()


def save(url: str, *, etag: str = "", last_modified: str = "", body: bytes = b"") -> bool:
    if not url or not body or (not etag and not last_modified):
        return False
    _ensure_dir()
    meta_path, body_path = _paths(url)
    body_hash = hashlib.sha256(body).hexdigest()
    with storage.FileLock(_lock_path()):
        try:
            storage.atomic_write_bytes(body_path, body)
            storage.atomic_write_json(
                meta_path,
                {
                    "schema_version": 1,
                    "url": url,
                    "etag": str(etag or ""),
                    "last_modified": str(last_modified or ""),
                    "body_sha256": body_hash,
                    "saved_at": storage.now_iso(),
                    "saved_epoch": time.time(),
                },
            )
        except Exception:
            for path in (meta_path, body_path):
                with contextlib.suppress(OSError):
                    path.unlink()
            raise
        _prune()
    return True


def discard(url: str) -> None:
    if not url:
        return
    meta_path, body_path = _paths(url)
    if not cache_dir().is_dir():
        return
    with storage.FileLock(_lock_path()):
        for path in (meta_path, body_path):
            with contextlib.suppress(OSError):
                path.unlink()
