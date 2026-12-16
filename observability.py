"""Structured logs, audit trail, and readiness checks for DailyMarrow+."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import sys
import threading
import time
from pathlib import Path

import config
import storage

_LOG_LOCK = threading.Lock()
AUDIT_MAX_BYTES = 5 * 1024 * 1024
WORKER_HEARTBEAT_STALE_SECONDS = 30.0
SLOW_REQUEST_SECONDS = 1.0


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_request_id() -> str:
    return secrets.token_hex(8)


def log_event(event: str, *, level: str = "info", **fields) -> dict:
    record = {"ts": now_iso(), "level": str(level), "event": str(event)}
    record.update(fields)
    line = json.dumps(record, default=str, ensure_ascii=False)
    with _LOG_LOCK:
        with contextlib.suppress(Exception):
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
    return record


def audit_path() -> Path:
    return storage.news_dir() / "audit.log"


def audit(event: str, *, actor: str = "", ip: str = "", details: dict | None = None) -> dict:
    record = {
        "ts": now_iso(),
        "event": str(event),
        "actor": str(actor or "")[:128],
        "ip": str(ip or "")[:64],
    }
    if isinstance(details, dict) and details:
        record["details"] = details
    path = audit_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = (json.dumps(record, default=str, ensure_ascii=False) + "\n").encode("utf-8")
    lock_path = path.with_name(path.name + ".lock")
    with storage.FileLock(lock_path):
        if path.exists():
            try:
                if path.stat().st_size + len(payload) > AUDIT_MAX_BYTES:
                    os.replace(path, path.with_name(path.name + ".1"))
            except OSError:
                pass
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, payload)
            with contextlib.suppress(OSError):
                os.fsync(fd)
        finally:
            os.close(fd)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
    return record


def read_audit(limit: int = 100) -> list[dict]:
    path = audit_path()
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
        if len(out) >= max(1, int(limit or 100)):
            break
    return out


def _worker_check(now: float) -> dict:
    try:
        status = storage.read_worker_status()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "present": False, "age_seconds": None, "error": str(exc)}
    hb = status.get("last_heartbeat_at") if isinstance(status, dict) else None
    hb_epoch = storage._parse_iso_epoch(hb)
    age = round(max(0.0, now - hb_epoch), 1) if hb_epoch is not None else None
    mode = status.get("mode") if isinstance(status, dict) else None
    ok = bool(
        isinstance(status, dict)
        and status
        and mode != "stopped"
        and age is not None
        and age <= WORKER_HEARTBEAT_STALE_SECONDS
    )
    return {
        "ok": ok,
        "present": bool(status),
        "age_seconds": age,
        "stale_after_seconds": WORKER_HEARTBEAT_STALE_SECONDS,
        "mode": mode,
    }


def _backlog_check(now: float) -> dict:
    try:
        tasks = storage.list_tasks()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    counts = {"pending": 0, "running": 0, "failed": 0, "skipped": 0, "done": 0}
    stale_running = 0
    stale_after = float(getattr(config, "WORKER_TASK_STALE_SECONDS", 1800))
    for task in tasks:
        if not isinstance(task, dict):
            continue
        status = str(task.get("status") or "")
        if status in counts:
            counts[status] += 1
        if status == "running":
            claimed = storage._parse_iso_epoch(task.get("claimed_at"))
            if claimed is not None and now - claimed > stale_after:
                stale_running += 1
    return {
        "ok": stale_running == 0,
        "counts": counts,
        "stale_running": stale_running,
        "stale_after_seconds": stale_after,
    }


def _search_check(root: Path) -> dict:
    db = root / "search.db"
    if not db.exists():
        return {"ok": True, "present": False, "rebuildable": True}
    return {"ok": os.access(db, os.R_OK), "present": True, "rebuildable": True}


def readiness(root: str | Path | None = None) -> dict:
    root_path = Path(root if root is not None else storage.news_dir())
    now = time.time()
    checks: dict[str, dict] = {}
    writable = root_path.is_dir() and os.access(root_path, os.W_OK | os.X_OK)
    checks["news_dir"] = {"ok": bool(writable), "path": str(root_path)}
    min_mb = int(getattr(config, "READINESS_MIN_FREE_MB", 100) or 0)
    try:
        usage = shutil.disk_usage(root_path)
        free_mb = round(usage.free / (1024 * 1024), 1)
        checks["disk"] = {
            "ok": free_mb >= min_mb,
            "free_mb": free_mb,
            "min_free_mb": min_mb,
        }
    except OSError as exc:
        checks["disk"] = {"ok": False, "free_mb": None, "min_free_mb": min_mb, "error": str(exc)}
    checks["worker"] = _worker_check(now)
    checks["backlog"] = _backlog_check(now)
    checks["search_index"] = _search_check(root_path)
    overall = all(bool(check.get("ok")) for check in checks.values())
    return {"ok": overall, "checked_at": now_iso(), "checks": checks}


def slow_request_ms(monotonic_start: float | None) -> float:
    if monotonic_start is None:
        return 0.0
    return round(max(0.0, time.monotonic() - monotonic_start) * 1000.0, 1)
