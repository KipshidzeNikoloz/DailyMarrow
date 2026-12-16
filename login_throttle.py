"""Persistent per-account failed-login throttle and temporary lockout."""

from __future__ import annotations

import hashlib
import math
import time
from pathlib import Path

import config
import storage

MAX_TRACKED_ENTRIES = 1000
MAX_KEY_LENGTH = 128


def _path() -> Path:
    return storage.news_dir() / "login_attempts.json"


def _normalise(data) -> dict:
    if not isinstance(data, dict):
        return {"schema_version": 1, "accounts": {}}
    accounts = data.get("accounts")
    if not isinstance(accounts, dict):
        accounts = {}
    return {"schema_version": 1, "accounts": accounts}


def _key(value: str) -> str:
    raw = str(value or "").strip().lower()
    if len(raw) > MAX_KEY_LENGTH:
        return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return raw


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(epoch)))


def _window_seconds() -> float:
    base = max(1, int(getattr(config, "LOGIN_LOCKOUT_SECONDS", 300) or 300))
    cap = max(base, int(getattr(config, "LOGIN_LOCKOUT_MAX_SECONDS", 3600) or 3600))
    return max(float(cap) * 4.0, 3600.0)


def _prune(accounts: dict, now: float) -> None:
    window = _window_seconds()
    stale = []
    for key, rec in accounts.items():
        if not isinstance(rec, dict):
            stale.append(key)
            continue
        try:
            last = float(rec.get("last_failure_epoch") or 0)
            locked = float(rec.get("locked_until_epoch") or 0)
        except (TypeError, ValueError):
            stale.append(key)
            continue
        if last <= 0 or (locked <= now and now - last >= window):
            stale.append(key)
    for key in stale:
        accounts.pop(key, None)


def remaining_seconds(value: str, *, now: float | None = None) -> int:
    key = _key(value)
    if not key:
        return 0
    current = time.time() if now is None else float(now)
    data = storage.read_json(_path(), {"schema_version": 1, "accounts": {}})
    rec = _normalise(data)["accounts"].get(key)
    if not isinstance(rec, dict):
        return 0
    try:
        locked = float(rec.get("locked_until_epoch") or 0)
    except (TypeError, ValueError):
        return 0
    if locked <= current:
        return 0
    return max(1, int(math.ceil(locked - current)))


def record_failure(value: str, *, ip: str = "", now: float | None = None) -> dict:
    """Record one failed login and apply exponential lockout after threshold."""
    key = _key(value)
    if not key:
        return {"locked_seconds": 0, "failures": 0}
    current = time.time() if now is None else float(now)
    max_failures = max(1, int(getattr(config, "LOGIN_MAX_FAILURES", 5) or 5))
    base = max(1, int(getattr(config, "LOGIN_LOCKOUT_SECONDS", 300) or 300))
    cap_seconds = max(base, int(getattr(config, "LOGIN_LOCKOUT_MAX_SECONDS", 3600) or 3600))
    window = _window_seconds()
    locked_seconds = 0
    with storage.locked_json(
        _path(), {"schema_version": 1, "accounts": {}}
    ) as (data, save):
        body = _normalise(data)
        accounts = body["accounts"]
        _prune(accounts, current)
        existing = accounts.get(key)
        failures = 0
        if isinstance(existing, dict):
            try:
                failures = int(existing.get("failures") or 0)
                last = float(existing.get("last_failure_epoch") or 0)
            except (TypeError, ValueError):
                failures, last = 0, 0.0
            if last <= 0 or current - last >= window:
                failures = 0
        failures += 1
        locked_until = 0.0
        if failures >= max_failures:
            over = failures - max_failures
            locked_seconds = min(cap_seconds, base * (2 ** min(over, 10)))
            locked_until = current + locked_seconds
        elif isinstance(existing, dict):
            try:
                prev_locked = float(existing.get("locked_until_epoch") or 0)
            except (TypeError, ValueError):
                prev_locked = 0.0
            if prev_locked > current:
                locked_until = prev_locked
        accounts[key] = {
            "username": str(value or "").strip()[:128],
            "failures": failures,
            "last_failure_at": _iso(current),
            "last_failure_epoch": current,
            "locked_until_at": _iso(locked_until) if locked_until else "",
            "locked_until_epoch": locked_until,
            "locked_seconds": locked_seconds,
            "last_ip": str(ip or "")[:64],
        }
        if len(accounts) > MAX_TRACKED_ENTRIES:
            def _eviction_key(pair):
                rec = pair[1] if isinstance(pair[1], dict) else {}
                try:
                    locked = float(rec.get("locked_until_epoch") or 0)
                except (TypeError, ValueError):
                    locked = 0.0
                try:
                    last = float(rec.get("last_failure_epoch") or 0)
                except (TypeError, ValueError):
                    last = 0.0
                # Evict unlocked/expired entries first; keep active lockouts longer.
                return (1 if locked > current else 0, last)

            ordered = sorted(accounts.items(), key=_eviction_key)
            for old_key, _rec in ordered[: len(accounts) - MAX_TRACKED_ENTRIES]:
                accounts.pop(old_key, None)
        data.clear()
        data.update(body)
        save()
    return {"locked_seconds": locked_seconds, "failures": failures}


def clear(value: str) -> bool:
    key = _key(value)
    if not key:
        return False
    path = _path()
    if not path.is_file():
        return False
    removed = False
    with storage.locked_json(
        path, {"schema_version": 1, "accounts": {}}
    ) as (data, save):
        body = _normalise(data)
        if key in body["accounts"]:
            body["accounts"].pop(key, None)
            data.clear()
            data.update(body)
            save()
            removed = True
    return removed


def clear_all() -> int:
    path = _path()
    if not path.is_file():
        return 0
    removed = 0
    with storage.locked_json(
        path, {"schema_version": 1, "accounts": {}}
    ) as (data, save):
        body = _normalise(data)
        removed = len(body["accounts"])
        if removed:
            body["accounts"] = {}
            data.clear()
            data.update(body)
            save()
    return removed


def list_entries(*, now: float | None = None) -> list[dict]:
    current = time.time() if now is None else float(now)
    data = storage.read_json(_path(), {"schema_version": 1, "accounts": {}})
    accounts = _normalise(data)["accounts"]
    out = []
    window = _window_seconds()
    for key, rec in accounts.items():
        if not isinstance(rec, dict):
            continue
        try:
            failures = int(rec.get("failures") or 0)
            last = float(rec.get("last_failure_epoch") or 0)
            locked = float(rec.get("locked_until_epoch") or 0)
        except (TypeError, ValueError):
            continue
        if failures <= 0 or (locked <= current and current - last >= window):
            continue
        remaining = max(0, int(math.ceil(locked - current))) if locked > current else 0
        out.append({
            "key": key,
            "username": str(rec.get("username") or key),
            "failures": failures,
            "last_failure_at": str(rec.get("last_failure_at") or ""),
            "locked": remaining > 0,
            "remaining_seconds": remaining,
            "locked_until_at": str(rec.get("locked_until_at") or "") if remaining > 0 else "",
            "last_ip": str(rec.get("last_ip") or ""),
        })
    out.sort(key=lambda item: (not item["locked"], -item["remaining_seconds"], item["username"]))
    return out[:200]
