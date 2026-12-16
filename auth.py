#!/usr/bin/env python3
"""Multi-user accounts, signed sessions, CSRF tokens, and the per-user
encrypted secret vault.  Pure Python 3.11 stdlib."""

from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path

import config
import storage
import text_utils

PBKDF2_ITERATIONS = 600_000
MIN_PASSWORD_LENGTH = 8
HASH_ALGO = "pbkdf2_sha256"
_VAULT_ITERATIONS = 200_000
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_ENV_NAME_RE = re.compile(r"^ABS_TOKEN_[A-Z0-9_]+$")
DEFAULT_TOKEN_FIELD = "abs" + "_token"
_PLACEHOLDER_SECRET_KEY = "change-me-to-a-long-random-string"
_PLACEHOLDER_ADMIN_PASSWORD = "change-me-at-least-8-chars"

_USERS_CACHE_LOCK = threading.Lock()
_USERS_CACHE: tuple[tuple[str, int, int], dict] | None = None
_SESSIONS_CACHE_LOCK = threading.Lock()
_SESSIONS_CACHE: tuple[tuple[int, str, int, int, int], dict] | None = None
_SESSIONS_CACHE_GEN = 0
MAX_SESSIONS_PER_USER = 50
_SESSION_SECRET_LOCK = threading.Lock()
_SESSION_SECRET_CACHE: tuple[tuple[str, int, int], bytes] | None = None
_SECRET_LOCKS_GUARD = threading.Lock()
_SECRET_LOCKS: dict[str, threading.RLock] = {}
_SYSTEM_SECRET_LOCK = threading.RLock()
_VAULT_ITERATIONS_MIN = 10_000
_VAULT_ITERATIONS_MAX = 10_000_000
_DUMMY_HASH_LOCK = threading.Lock()
_DUMMY_HASHES: dict[int, str] = {}


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


# --------------------------------------------------------------------------
# Password hashing
# --------------------------------------------------------------------------


def hash_password(password: str, salt: bytes | None = None, iterations: int | None = None) -> str:
    if iterations is None:
        iterations = PBKDF2_ITERATIONS
    if not isinstance(password, str):
        raise TypeError("password must be a string")
    salt = salt if salt is not None else secrets.token_bytes(16)
    if len(salt) < 8:
        raise ValueError("salt must be at least 8 bytes")
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    salt_b64 = base64.b64encode(salt).decode("ascii")
    digest_b64 = base64.b64encode(digest).decode("ascii")
    return f"{HASH_ALGO}${iterations}${salt_b64}${digest_b64}"


def verify_password(password: str, encoded: str) -> bool:
    if not isinstance(password, str) or not isinstance(encoded, str):
        return False
    try:
        algo, iters_s, salt_b64, hash_b64 = encoded.split("$", 3)
        if algo != HASH_ALGO:
            return False
        iterations = int(iters_s)
        if iterations < 10_000 or iterations > 10_000_000:
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


# --------------------------------------------------------------------------
# Users database
# --------------------------------------------------------------------------


def _normalise_users(data) -> dict:
    if not isinstance(data, dict):
        return {"users": {}}
    users = data.get("users")
    if not isinstance(users, dict):
        users = {}
    return {"schema_version": 1, "users": users}


def _invalidate_users_cache() -> None:
    global _USERS_CACHE
    with _USERS_CACHE_LOCK:
        _USERS_CACHE = None


def _load_users() -> dict:
    global _USERS_CACHE
    path = storage.users_db_path()
    try:
        st = path.stat()
        key: tuple[str, int, int] | None = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is not None:
        with _USERS_CACHE_LOCK:
            cached = _USERS_CACHE
            if cached is not None and cached[0] == key:
                return copy.deepcopy(cached[1])
    data = _normalise_users(storage.read_json(path, {"users": {}}))
    if key is not None:
        with _USERS_CACHE_LOCK:
            _USERS_CACHE = (key, copy.deepcopy(data))
    return data


def _save_users(data: dict) -> None:
    path = storage.users_db_path()
    with storage.FileLock(path.with_name(path.name + ".lock")):
        storage.atomic_write_json(path, _normalise_users(data))
    _invalidate_users_cache()


def _sessions_path() -> Path:
    return storage.news_dir() / "sessions.json"


def _epoch_iso(epoch: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(epoch)))


def _normalise_sessions(data) -> dict:
    if not isinstance(data, dict):
        return {"schema_version": 1, "sessions": {}}
    sessions = data.get("sessions")
    if not isinstance(sessions, dict):
        sessions = {}
    return {"schema_version": 1, "sessions": sessions}


def _invalidate_sessions_cache() -> None:
    global _SESSIONS_CACHE, _SESSIONS_CACHE_GEN
    with _SESSIONS_CACHE_LOCK:
        _SESSIONS_CACHE = None
        _SESSIONS_CACHE_GEN += 1


def _load_sessions() -> dict:
    global _SESSIONS_CACHE
    path = _sessions_path()
    with _SESSIONS_CACHE_LOCK:
        generation = _SESSIONS_CACHE_GEN
    try:
        st = path.stat()
        key: tuple[int, str, int, int, int] | None = (
            generation, str(path), st.st_ino, st.st_mtime_ns, st.st_size
        )
    except OSError:
        key = None
    if key is not None:
        with _SESSIONS_CACHE_LOCK:
            cached = _SESSIONS_CACHE
            if cached is not None and cached[0] == key:
                return copy.deepcopy(cached[1])
    data = _normalise_sessions(
        storage.read_json(path, {"schema_version": 1, "sessions": {}})
    )
    if key is not None:
        with _SESSIONS_CACHE_LOCK:
            if _SESSIONS_CACHE_GEN == generation:
                _SESSIONS_CACHE = (key, copy.deepcopy(data))
    return data


def _remove_sessions_for_user(user_id: str) -> int:
    path = _sessions_path()
    if not path.is_file():
        return 0
    removed = 0
    with storage.locked_json(
        path, {"schema_version": 1, "sessions": {}}
    ) as (data, save):
        body = _normalise_sessions(data)
        sessions = body["sessions"]
        for sid in [k for k, v in sessions.items() if isinstance(v, dict) and v.get("uid") == user_id]:
            sessions.pop(sid, None)
            removed += 1
        if removed:
            data.clear()
            data.update(body)
            save()
    if removed:
        _invalidate_sessions_cache()
    return removed


def _ensure_users_shape(data: dict) -> None:
    if not isinstance(data.get("users"), dict):
        data["users"] = {}
    data["schema_version"] = 1


def _tokens_valid_after(previous=None) -> int:
    # One second ahead so a token issued in the same wall-clock second as the
    # credential change is rejected, while create_session() adjusts new tokens.
    # Keep it strictly monotonic across rapid changes within one second.
    boundary = int(time.time()) + 1
    try:
        prev = int(previous or 0)
    except (TypeError, ValueError):
        prev = 0
    return max(boundary, prev + 1)


def _public(record_user_id: str, rec: dict) -> dict:
    return {
        "user_id": record_user_id,
        "username": rec.get("username", record_user_id),
        "role": rec.get("role", "user"),
        "created_at": rec.get("created_at", ""),
    }


def create_user(username: str, password: str, role: str = "user") -> str:
    username = (username or "").strip()
    if not _USERNAME_RE.fullmatch(username):
        raise ValueError("username must be 1-64 letters, digits, '.', '_' or '-'")
    if not storage.valid_user_id(username):
        raise ValueError("username must not be '.' or '..'")
    if not isinstance(password, str) or not password:
        raise ValueError("password must not be empty")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    if role not in ("admin", "user"):
        raise ValueError("role must be 'admin' or 'user'")
    password_hash = hash_password(password)
    with storage.locked_json(
        storage.users_db_path(), {"schema_version": 1, "users": {}}
    ) as (data, save):
        _ensure_users_shape(data)
        for uid, rec in data["users"].items():
            existing = (rec.get("username") or uid).lower()
            if uid.lower() == username.lower() or existing == username.lower():
                raise ValueError(f"user already exists: {username}")
        record = {
            "username": username,
            "role": role,
            "password_hash": password_hash,
            "created_at": storage.now_iso(),
        }
        data["users"][username] = record
        save()
    _invalidate_users_cache()
    storage.user_dir(username).mkdir(parents=True, exist_ok=True, mode=0o700)
    return username


def _find_record(data: dict, identifier: str) -> tuple[str, dict] | None:
    if identifier in data["users"]:
        return identifier, data["users"][identifier]
    wanted = (identifier or "").lower()
    for uid, rec in data["users"].items():
        if uid.lower() == wanted or str(rec.get("username", "")).lower() == wanted:
            return uid, rec
    return None


def get_user(user_id: str) -> dict | None:
    found = _find_record(_load_users(), user_id)
    if not found:
        return None
    uid, rec = found
    return _public(uid, rec)


def list_users() -> list[dict]:
    data = _load_users()
    return [_public(uid, rec) for uid, rec in sorted(data["users"].items())]


def _dummy_password_hash(iterations: int) -> str:
    with _DUMMY_HASH_LOCK:
        cached = _DUMMY_HASHES.get(iterations)
        if cached is None:
            cached = hash_password("timing-equalizer-unused-password", iterations=iterations)
            _DUMMY_HASHES[iterations] = cached
        return cached


def verify_user(username: str, password: str) -> dict | None:
    found = _find_record(_load_users(), username)
    if not found:
        # Equalise unknown-account timing with a dummy PBKDF2 verification.
        if isinstance(password, str):
            verify_password(password, _dummy_password_hash(PBKDF2_ITERATIONS))
        return None
    uid, rec = found
    if not verify_password(password, rec.get("password_hash", "")):
        return None
    return _public(uid, rec)


def set_password(user_id: str, password: str) -> bool:
    if not isinstance(password, str) or not password:
        raise ValueError("password must not be empty")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    password_hash = hash_password(password)
    found_any = False
    canonical_uid = ""
    with storage.locked_json(
        storage.users_db_path(), {"schema_version": 1, "users": {}}
    ) as (data, save):
        _ensure_users_shape(data)
        found = _find_record(data, user_id)
        if not found:
            return False
        found_any = True
        canonical_uid, rec = found
        boundary = _tokens_valid_after(rec.get("tokens_valid_after"))
        rec["password_hash"] = password_hash
        rec["updated_at"] = storage.now_iso()
        rec["tokens_valid_after"] = boundary
        save()
    if found_any:
        _invalidate_users_cache()
        _remove_sessions_for_user(canonical_uid)
    return found_any


def set_role(user_id: str, role: str) -> bool:
    if role not in ("admin", "user"):
        raise ValueError("role must be 'admin' or 'user'")
    found_any = False
    canonical_uid = ""
    with storage.locked_json(
        storage.users_db_path(), {"schema_version": 1, "users": {}}
    ) as (data, save):
        _ensure_users_shape(data)
        found = _find_record(data, user_id)
        if not found:
            return False
        found_any = True
        canonical_uid, rec = found
        boundary = _tokens_valid_after(rec.get("tokens_valid_after"))
        rec["role"] = role
        rec["updated_at"] = storage.now_iso()
        rec["tokens_valid_after"] = boundary
        save()
    if found_any:
        _invalidate_users_cache()
        _remove_sessions_for_user(canonical_uid)
    return found_any


def _strip_user_from_backlog(uid: str) -> None:
    try:
        if not storage.backlog_path().is_file():
            return
        with storage.locked_json(
            storage.backlog_path(), {"schema_version": 1, "tasks": []}
        ) as (data, save):
            tasks = data.get("tasks")
            if not isinstance(tasks, list):
                return
            kept: list = []
            changed = False
            for task in tasks:
                if not isinstance(task, dict):
                    kept.append(task)
                    continue
                if task.get("status") not in ("pending", "running"):
                    kept.append(task)
                    continue
                payload = task.get("payload")
                payload = payload if isinstance(payload, dict) else {}
                task_users = task.get("user_ids")
                task_users = task_users if isinstance(task_users, list) else []
                payload_users = payload.get("user_ids")
                payload_users = payload_users if isinstance(payload_users, list) else []
                referenced = (
                    uid in task_users
                    or uid in payload_users
                    or payload.get("user_id") == uid
                )
                if not referenced:
                    kept.append(task)
                    continue
                changed = True
                remaining = [u for u in task_users if str(u) != uid] if task_users else []
                p_remaining = (
                    [u for u in payload_users if str(u) != uid] if payload_users else []
                )
                other_users = remaining or p_remaining
                if task_users and not remaining and not other_users:
                    # The task only belonged to the deleted user.
                    continue
                if payload_users and not p_remaining and not remaining:
                    # The task only belonged to the deleted user.
                    continue
                if payload.get("user_id") == uid and not other_users:
                    # The task only belonged to the deleted user.
                    continue
                if task_users:
                    task["user_ids"] = remaining
                if payload_users:
                    if p_remaining:
                        payload["user_ids"] = p_remaining
                    else:
                        payload.pop("user_ids", None)
                if payload.get("user_id") == uid:
                    payload["user_id"] = other_users[0]
                kept.append(task)
            if changed:
                data["tasks"] = kept
                save()
    except Exception:  # noqa: BLE001 - never fail user deletion on queue cleanup
        _ = None


def delete_user(user_id: str) -> bool:
    uid = ""
    with storage.locked_json(
        storage.users_db_path(), {"schema_version": 1, "users": {}}
    ) as (data, save):
        _ensure_users_shape(data)
        found = _find_record(data, user_id)
        if not found:
            return False
        uid, _rec = found
        if data["users"][uid].get("role") == "admin":
            admins = [k for k, v in data["users"].items() if v.get("role") == "admin"]
            if len(admins) <= 1:
                raise ValueError("cannot delete the last admin account")
        del data["users"][uid]
        save()
    _invalidate_users_cache()
    _remove_sessions_for_user(uid)
    _strip_user_from_backlog(uid)
    target = storage.user_dir(uid)
    root = storage.users_root().resolve()
    if target.resolve() != root and root in target.resolve().parents:
        _remove_tree(target)
    return True


def _remove_tree(path: Path) -> None:
    try:
        entries = list(path.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            _remove_tree(entry)
        else:
            with contextlib.suppress(OSError):
                entry.unlink()
    with contextlib.suppress(OSError):
        path.rmdir()


def warn_insecure_defaults() -> list[str]:
    """Warn loudly when .env.example placeholder secrets are still in use."""
    warnings: list[str] = []
    if config.MARROW_SECRET_KEY == _PLACEHOLDER_SECRET_KEY:
        msg = (
            "SECURITY WARNING: MARROW_SECRET_KEY is still set to the .env.example "
            f"placeholder ({_PLACEHOLDER_SECRET_KEY!r}). Generate a unique random "
            "secret before exposing this server to untrusted networks."
        )
        warnings.append(msg)
        sys.stderr.write(msg + "\n")
    if config.BOOTSTRAP_ADMIN_PASSWORD == _PLACEHOLDER_ADMIN_PASSWORD:
        msg = (
            "SECURITY WARNING: BOOTSTRAP_ADMIN_PASSWORD is still set to the "
            f".env.example placeholder ({_PLACEHOLDER_ADMIN_PASSWORD!r}). "
            "Set a strong unique password before first boot."
        )
        warnings.append(msg)
        sys.stderr.write(msg + "\n")
    return warnings


def ensure_bootstrap_admin() -> str | None:
    """Create the initial admin from env vars when users.json is empty."""
    username = (config.BOOTSTRAP_ADMIN_USER or "admin").strip()
    password = config.BOOTSTRAP_ADMIN_PASSWORD
    existing = _load_users()
    if existing["users"]:
        return None
    if not password:
        sys.stderr.write(
            "No accounts exist and BOOTSTRAP_ADMIN_PASSWORD is not set; "
            "set it (and BOOTSTRAP_ADMIN_USER) or run: python3 auth.py create-user <name> --admin\n"
        )
        return None
    if len(password) < 8:
        sys.stderr.write("BOOTSTRAP_ADMIN_PASSWORD must be at least 8 characters; admin not created.\n")
        return None
    if not _USERNAME_RE.fullmatch(username) or not storage.valid_user_id(username):
        sys.stderr.write("BOOTSTRAP_ADMIN_USER is not a valid username; admin not created.\n")
        return None
    password_hash = hash_password(password)
    created = False
    with storage.locked_json(
        storage.users_db_path(), {"schema_version": 1, "users": {}}
    ) as (data, save):
        _ensure_users_shape(data)
        if data["users"]:
            return None
        data["users"][username] = {
            "username": username,
            "role": "admin",
            "password_hash": password_hash,
            "created_at": storage.now_iso(),
        }
        save()
        created = True
    if created:
        _invalidate_users_cache()
        storage.user_dir(username).mkdir(parents=True, exist_ok=True, mode=0o700)
        return username
    return None


# --------------------------------------------------------------------------
# Secret key & sessions
# --------------------------------------------------------------------------


def _session_key_path() -> Path:
    return storage.news_dir() / getattr(config, "SESSION_KEY_FILENAME", ".session_key")


def get_session_secret() -> bytes:
    global _SESSION_SECRET_CACHE
    if config.MARROW_SECRET_KEY:
        return config.MARROW_SECRET_KEY.encode("utf-8")
    path = _session_key_path()

    def _cache_key() -> tuple[str, int, int] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        return (str(path), st.st_mtime_ns, st.st_size)

    cache_key = _cache_key()
    with _SESSION_SECRET_LOCK:
        cached = _SESSION_SECRET_CACHE
        if cache_key is not None and cached is not None and cached[0] == cache_key:
            return cached[1]
        try:
            raw = path.read_text("utf-8").strip()
            if raw:
                secret = raw.encode("utf-8")
                entry_key = _cache_key() or cache_key
                if entry_key is not None:
                    _SESSION_SECRET_CACHE = (entry_key, secret)
                return secret
        except OSError:
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        with storage.FileLock(path.with_name(path.name + ".lock")):
            try:
                raw = path.read_text("utf-8").strip()
            except OSError:
                raw = ""
            if raw:
                secret = raw.encode("utf-8")
            else:
                key = secrets.token_hex(32)
                storage.atomic_write_text(path, key)
                with contextlib.suppress(OSError):
                    os.chmod(path, 0o600)
                secret = key.encode("ascii")
        entry_key = _cache_key()
        if entry_key is not None:
            _SESSION_SECRET_CACHE = (entry_key, secret)
        return secret


def create_session(
    user_id: str,
    role: str,
    ttl: int | None = None,
    *,
    ip: str = "",
    user_agent: str = "",
) -> str:
    ttl = int(config.COOKIE_TTL_SECONDS if ttl is None else ttl)
    now = int(time.time())
    iat = now
    found = _find_record(_load_users(), user_id)
    if found:
        try:
            boundary = int(found[1].get("tokens_valid_after") or 0)
        except (TypeError, ValueError):
            boundary = 0
        if boundary > iat:
            iat = boundary
    sid = secrets.token_hex(16)
    payload = {
        "uid": user_id,
        "role": role,
        "sid": sid,
        "iat": iat,
        "exp": iat + ttl,
        "csrf": secrets.token_urlsafe(24),
    }
    body = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = hmac.new(get_session_secret(), body.encode("ascii"), hashlib.sha256).digest()
    token = f"{body}.{_b64e(sig)}"
    if iat + ttl > now:
        with storage.locked_json(
            _sessions_path(), {"schema_version": 1, "sessions": {}}
        ) as (data, save):
            body_data = _normalise_sessions(data)
            sessions = body_data["sessions"]
            for key in [
                k for k, v in sessions.items()
                if not isinstance(v, dict)
                or (text_utils.parse_iso_epoch(v.get("expires_at")) or 0) <= now
            ]:
                sessions.pop(key, None)
            mine = sorted(
                (
                    (text_utils.parse_iso_epoch(v.get("created_at")) or 0, k)
                    for k, v in sessions.items()
                    if isinstance(v, dict) and v.get("uid") == user_id
                ),
            )
            overflow = len(mine) - (MAX_SESSIONS_PER_USER - 1)
            for _ts, key in mine[:max(0, overflow)]:
                sessions.pop(key, None)
            sessions[sid] = {
                "uid": user_id,
                "created_at": _epoch_iso(iat),
                "expires_at": _epoch_iso(iat + ttl),
                "iat": iat,
                "ip": str(ip or "")[:64],
                "user_agent": str(user_agent or "")[:200],
            }
            data.clear()
            data.update(body_data)
            save()
        _invalidate_sessions_cache()
    return token


def verify_session(token: str) -> dict | None:
    if not token or "." not in token:
        return None
    body, _, sig_b64 = token.partition(".")
    if not body or not sig_b64:
        return None
    expected = hmac.new(get_session_secret(), body.encode("ascii"), hashlib.sha256).digest()
    try:
        supplied = _b64d(sig_b64)
    except (ValueError, TypeError):
        return None
    if not hmac.compare_digest(expected, supplied):
        return None
    try:
        payload = json.loads(_b64d(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        if int(payload.get("exp", 0)) <= int(time.time()):
            return None
    except (TypeError, ValueError):
        return None
    uid = payload.get("uid")
    if not isinstance(uid, str) or not storage.valid_user_id(uid):
        return None
    found = _find_record(_load_users(), uid)
    if not found:
        return None
    rec = found[1]
    boundary = rec.get("tokens_valid_after")
    if boundary is not None:
        try:
            if int(payload.get("iat") or 0) < int(boundary):
                return None
        except (TypeError, ValueError):
            return None
    sid = payload.get("sid")
    if not isinstance(sid, str) or len(sid) != 32:
        return None
    sessions = _load_sessions()["sessions"]
    record = sessions.get(sid)
    if not isinstance(record, dict) or record.get("uid") != uid:
        return None
    payload["user_id"] = uid
    payload["role"] = rec.get("role", "user")
    return payload


def list_sessions(user_id: str, current_sid: str = "") -> list[dict]:
    now = time.time()
    items = []
    for sid, rec in _load_sessions()["sessions"].items():
        if not isinstance(rec, dict) or rec.get("uid") != user_id:
            continue
        expires = text_utils.parse_iso_epoch(rec.get("expires_at"))
        if expires is not None and expires <= now:
            continue
        items.append(
            {
                "id": sid,
                "created_at": str(rec.get("created_at") or ""),
                "expires_at": str(rec.get("expires_at") or ""),
                "ip": str(rec.get("ip") or ""),
                "user_agent": str(rec.get("user_agent") or ""),
                "current": bool(current_sid and sid == current_sid),
            }
        )
    items.sort(key=lambda item: (str(item.get("created_at") or ""), item["id"]), reverse=True)
    return items


def revoke_session(user_id: str, sid: str) -> bool:
    if not user_id or not sid:
        return False
    path = _sessions_path()
    if not path.is_file():
        return False
    removed = False
    with storage.locked_json(
        path, {"schema_version": 1, "sessions": {}}
    ) as (data, save):
        body = _normalise_sessions(data)
        rec = body["sessions"].get(sid)
        if isinstance(rec, dict) and rec.get("uid") == user_id:
            body["sessions"].pop(sid, None)
            data.clear()
            data.update(body)
            save()
            removed = True
    if removed:
        _invalidate_sessions_cache()
    return removed


def revoke_all_sessions(user_id: str) -> dict:
    """Invalidate every existing session for *user_id* (including other tabs/devices)."""
    boundary = 0
    canonical_uid = ""
    with storage.locked_json(
        storage.users_db_path(), {"schema_version": 1, "users": {}}
    ) as (data, save):
        _ensure_users_shape(data)
        found = _find_record(data, user_id)
        if not found:
            return {"ok": False, "revoked": 0, "tokens_valid_after": 0}
        canonical_uid, rec = found
        boundary = _tokens_valid_after(rec.get("tokens_valid_after"))
        rec["tokens_valid_after"] = boundary
        rec["updated_at"] = storage.now_iso()
        save()
    _invalidate_users_cache()
    revoked = _remove_sessions_for_user(canonical_uid)
    return {"ok": True, "revoked": revoked, "tokens_valid_after": boundary}


def verify_csrf(session: dict | None, token: str) -> bool:
    if not session or not token:
        return False
    expected = session.get("csrf") or ""
    return bool(expected) and hmac.compare_digest(str(expected), str(token))


# --------------------------------------------------------------------------
# Encrypted per-user secret vault (stdlib EtM)
# --------------------------------------------------------------------------


def secrets_vault_enabled() -> bool:
    return bool(config.MARROW_SECRET_KEY)


def _vault_keys(secret: bytes, salt: bytes, iterations: int) -> tuple[bytes, bytes]:
    material = hashlib.pbkdf2_hmac("sha256", secret, salt, iterations, dklen=64)
    return material[:32], material[32:]


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def _xor(data: bytes, stream: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(data, stream, strict=True))


def encrypt_vault(payload: dict, secret_text: str | None = None) -> dict:
    secret_text = secret_text if secret_text is not None else config.MARROW_SECRET_KEY
    if not secret_text:
        raise RuntimeError("MARROW_SECRET_KEY is not configured")
    plain = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(16)
    enc_key, mac_key = _vault_keys(secret_text.encode("utf-8"), salt, _VAULT_ITERATIONS)
    ciphertext = _xor(plain, _keystream(enc_key, nonce, len(plain)))
    tag = hmac.new(mac_key, b"\x01" + salt + nonce + ciphertext, hashlib.sha256).digest()
    return {
        "v": 1,
        "kdf": "pbkdf2_sha256",
        "iterations": _VAULT_ITERATIONS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
    }


def decrypt_vault(blob: dict, secret_text: str | None = None) -> dict:
    secret_text = secret_text if secret_text is not None else config.MARROW_SECRET_KEY
    if not secret_text:
        raise RuntimeError("MARROW_SECRET_KEY is not configured")
    if not isinstance(blob, dict) or blob.get("v") != 1:
        raise ValueError("unsupported vault format")
    if blob.get("kdf") != "pbkdf2_sha256":
        raise ValueError("unsupported vault KDF")
    try:
        iterations = int(blob.get("iterations"))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid vault iterations") from exc
    if not _VAULT_ITERATIONS_MIN <= iterations <= _VAULT_ITERATIONS_MAX:
        raise ValueError("invalid vault iterations")
    salt = base64.b64decode(blob["salt"])
    nonce = base64.b64decode(blob["nonce"])
    ciphertext = base64.b64decode(blob["ciphertext"])
    tag = base64.b64decode(blob["tag"])
    enc_key, mac_key = _vault_keys(secret_text.encode("utf-8"), salt, iterations)
    expected = hmac.new(mac_key, b"\x01" + salt + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        raise ValueError("vault integrity check failed")
    plain = _xor(ciphertext, _keystream(enc_key, nonce, len(ciphertext)))
    try:
        data = json.loads(plain.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("invalid vault payload") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid vault payload")
    return data


def load_user_secrets(user_id: str) -> dict:
    path = storage.user_secrets_path(user_id)
    blob = storage.read_json(path)
    if not isinstance(blob, dict) or not secrets_vault_enabled():
        return {}
    try:
        return decrypt_vault(blob)
    except (ValueError, KeyError, RuntimeError, TypeError):
        return {}


def _user_secret_lock(user_id: str) -> threading.RLock:
    with _SECRET_LOCKS_GUARD:
        lock = _SECRET_LOCKS.get(user_id)
        if lock is None:
            lock = threading.RLock()
            _SECRET_LOCKS[user_id] = lock
        return lock


def _decrypt_secret_blob(blob) -> dict:
    if not isinstance(blob, dict) or not secrets_vault_enabled():
        return {}
    try:
        return decrypt_vault(blob)
    except (ValueError, KeyError, RuntimeError, TypeError):
        return {}


def _write_secret_vault(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = encrypt_vault(dict(data))
    storage.atomic_write_json(path, blob)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def save_user_secrets(user_id: str, data: dict) -> None:
    if not secrets_vault_enabled():
        raise RuntimeError("MARROW_SECRET_KEY is not configured")
    path = storage.user_secrets_path(user_id)
    with _user_secret_lock(user_id):
        with storage.FileLock(path.with_name(path.name + ".lock")):
            _write_secret_vault(path, data)


def save_user_secret(user_id: str, token: str, field: str = DEFAULT_TOKEN_FIELD) -> None:
    if not secrets_vault_enabled():
        raise RuntimeError("MARROW_SECRET_KEY is not configured")
    path = storage.user_secrets_path(user_id)
    with _user_secret_lock(user_id):
        with storage.FileLock(path.with_name(path.name + ".lock")):
            data = _decrypt_secret_blob(storage.read_json(path))
            data[field] = token
            _write_secret_vault(path, data)


def delete_user_secret(user_id: str, field: str | None = None) -> bool:
    path = storage.user_secrets_path(user_id)
    with _user_secret_lock(user_id):
        if not path.exists():
            return False
        try:
            if field is None:
                path.unlink()
                return True
            with storage.FileLock(path.with_name(path.name + ".lock")):
                if not path.exists():
                    return False
                data = _decrypt_secret_blob(storage.read_json(path))
                if field not in data:
                    return False
                data.pop(field, None)
                if data:
                    _write_secret_vault(path, data)
                else:
                    path.unlink()
            return True
        except OSError:
            return False


def load_user_secret(user_id: str, field: str = DEFAULT_TOKEN_FIELD) -> str | None:
    value = load_user_secrets(user_id).get(field)
    return value if isinstance(value, str) and value else None


def has_user_secret(user_id: str, field: str = DEFAULT_TOKEN_FIELD) -> bool:
    return load_user_secret(user_id, field) is not None


# --------------------------------------------------------------------------
# Encrypted system-wide secret vault (AI API keys, etc.)
# --------------------------------------------------------------------------


def load_system_secrets() -> dict:
    path = storage.system_secrets_path()
    blob = storage.read_json(path)
    return _decrypt_secret_blob(blob)


def save_system_secret(field: str, val: str) -> None:
    if not secrets_vault_enabled():
        raise RuntimeError("MARROW_SECRET_KEY is not configured")
    path = storage.system_secrets_path()
    with _SYSTEM_SECRET_LOCK:
        with storage.FileLock(path.with_name(path.name + ".lock")):
            data = _decrypt_secret_blob(storage.read_json(path))
            data[field] = str(val)
            _write_secret_vault(path, data)


def delete_system_secret(field: str | None = None) -> bool:
    path = storage.system_secrets_path()
    with _SYSTEM_SECRET_LOCK:
        if not path.exists():
            return False
        try:
            if field is None:
                path.unlink()
                return True
            with storage.FileLock(path.with_name(path.name + ".lock")):
                if not path.exists():
                    return False
                data = _decrypt_secret_blob(storage.read_json(path))
                if field not in data:
                    return False
                data.pop(field, None)
                if data:
                    _write_secret_vault(path, data)
                else:
                    path.unlink()
            return True
        except OSError:
            return False


def load_system_secret(field: str) -> str | None:
    value = load_system_secrets().get(field)
    return value if isinstance(value, str) and value else None


def has_system_secret(field: str) -> bool:
    return load_system_secret(field) is not None


def abs_token_env_name(user_id: str) -> str:
    rec = get_user(user_id)
    username = str(rec.get("username") if rec else user_id) or user_id
    return "ABS_TOKEN_" + re.sub(r"[^A-Za-z0-9_]", "_", username).upper()


def abs_token_env_allowed(user_id: str, env_name: str) -> bool:
    """Only admins may reference an arbitrary token environment variable."""
    name = str(env_name or "").strip()
    if not name or not _ENV_NAME_RE.fullmatch(name):
        return False
    if name == abs_token_env_name(user_id):
        return True
    rec = get_user(user_id) or {}
    return rec.get("role") == "admin"


def has_abs_token_configured(user_id: str, settings: dict | None = None) -> bool:
    """Cheap existence check used by settings views (never decrypts the vault)."""
    if settings is None:
        settings = storage.load_user_settings(user_id)
    settings = settings if isinstance(settings, dict) else {}
    env_name = str(settings.get("abs_token_env") or "").strip()
    if (
        env_name
        and abs_token_env_allowed(user_id, env_name)
        and os.environ.get(env_name, "")
    ):
        return True
    var_name = abs_token_env_name(user_id)
    if os.environ.get(var_name, ""):
        return True
    if config.ABS_ALLOW_SHARED_DEFAULT_TOKEN and config.ABS_TOKEN:
        return True
    if secrets_vault_enabled():
        try:
            if storage.user_secrets_path(user_id).is_file():
                return True
        except ValueError:
            pass
    return False


# --------------------------------------------------------------------------
# ABS token resolution
# --------------------------------------------------------------------------


def resolve_user_abs_token(user_id: str, settings: dict | None = None) -> str | None:
    """Resolve a user's Audiobookshelf token without storing it in settings.json.

    Precedence: settings.abs_token_env -> ABS_TOKEN_<USERNAME> -> encrypted
    vault -> global ABS_TOKEN (only when ABS_ALLOW_SHARED_DEFAULT_TOKEN is on).
    """
    if settings is None:
        settings = storage.load_user_settings(user_id)
    settings = settings if isinstance(settings, dict) else {}
    env_name = str(settings.get("abs_token_env") or "").strip()
    if env_name and abs_token_env_allowed(user_id, env_name):
        value = os.environ.get(env_name, "")
        if value:
            return value
    var_name = abs_token_env_name(user_id)
    value = os.environ.get(var_name, "")
    if value:
        return value
    vault_value = load_user_secret(user_id)
    if vault_value:
        return vault_value
    if config.ABS_ALLOW_SHARED_DEFAULT_TOKEN and config.ABS_TOKEN:
        return config.ABS_TOKEN
    return None


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DailyMarrow+ account management")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_create = sub.add_parser("create-user", help="create a new account")
    p_create.add_argument("username")
    p_create.add_argument("--password", help="password (prompted if omitted)")
    p_create.add_argument("--admin", action="store_true", help="grant admin role")

    p_delete = sub.add_parser("delete-user", help="delete an account")
    p_delete.add_argument("username")

    p_reset = sub.add_parser("reset-password", help="set a new password")
    p_reset.add_argument("username")
    p_reset.add_argument("--password", help="new password (prompted if omitted)")

    p_role = sub.add_parser("set-role", help="change an account role")
    p_role.add_argument("username")
    p_role.add_argument("role", choices=("admin", "user"))

    sub.add_parser("list-users", help="list accounts")

    args = parser.parse_args(argv)
    if args.cmd == "create-user":
        password = args.password
        if password is None:
            import getpass

            password = getpass.getpass("Password: ")
            if getpass.getpass("Confirm: ") != password:
                sys.stderr.write("passwords do not match\n")
                return 2
        uid = create_user(args.username, password, role="admin" if args.admin else "user")
        print(f"created {uid} ({'admin' if args.admin else 'user'})")
        return 0
    if args.cmd == "delete-user":
        print("deleted" if delete_user(args.username) else "not found")
        return 0
    if args.cmd == "reset-password":
        password = args.password
        if password is None:
            import getpass

            password = getpass.getpass("New password: ")
        print("updated" if set_password(args.username, password) else "not found")
        return 0
    if args.cmd == "set-role":
        print("updated" if set_role(args.username, args.role) else "not found")
        return 0
    if args.cmd == "list-users":
        for u in list_users():
            print(f"{u['user_id']}\t{u['role']}\t{u['created_at']}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(_main())
