#!/usr/bin/env python3
"""Multi-user accounts, signed sessions, CSRF tokens, and the per-user
encrypted secret vault.  Pure Python 3.11 stdlib."""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

import config
import storage

PBKDF2_ITERATIONS = 600_000
HASH_ALGO = "pbkdf2_sha256"
_VAULT_ITERATIONS = 200_000
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_ENV_NAME_RE = re.compile(r"^ABS_TOKEN_[A-Z0-9_]+$")
DEFAULT_TOKEN_FIELD = "abs" + "_token"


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
    return f"{HASH_ALGO}${iterations}${base64.b64encode(salt).decode('ascii')}${base64.b64encode(digest).decode('ascii')}"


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


def _load_users() -> dict:
    return _normalise_users(storage.read_json(storage.users_db_path(), {"users": {}}))


def _save_users(data: dict) -> None:
    path = storage.users_db_path()
    with storage.FileLock(path.with_name(path.name + ".lock")):
        storage.atomic_write_json(path, data)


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
    if not isinstance(password, str) or not password:
        raise ValueError("password must not be empty")
    if role not in ("admin", "user"):
        raise ValueError("role must be 'admin' or 'user'")
    data = _load_users()
    for uid, rec in data["users"].items():
        existing = (rec.get("username") or uid).lower()
        if uid.lower() == username.lower() or existing == username.lower():
            raise ValueError(f"user already exists: {username}")
    record = {
        "username": username,
        "role": role,
        "password_hash": hash_password(password),
        "created_at": storage.now_iso(),
    }
    data["users"][username] = record
    _save_users(data)
    storage.user_dir(username).mkdir(parents=True, exist_ok=True)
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


def verify_user(username: str, password: str) -> dict | None:
    found = _find_record(_load_users(), username)
    if not found:
        return None
    uid, rec = found
    if not verify_password(password, rec.get("password_hash", "")):
        return None
    return _public(uid, rec)


def set_password(user_id: str, password: str) -> bool:
    if not isinstance(password, str) or not password:
        raise ValueError("password must not be empty")
    data = _load_users()
    found = _find_record(data, user_id)
    if not found:
        return False
    uid, rec = found
    rec["password_hash"] = hash_password(password)
    rec["updated_at"] = storage.now_iso()
    _save_users(data)
    return True


def set_role(user_id: str, role: str) -> bool:
    if role not in ("admin", "user"):
        raise ValueError("role must be 'admin' or 'user'")
    data = _load_users()
    found = _find_record(data, user_id)
    if not found:
        return False
    _uid, rec = found
    rec["role"] = role
    _save_users(data)
    return True


def delete_user(user_id: str) -> bool:
    data = _load_users()
    found = _find_record(data, user_id)
    if not found:
        return False
    uid, _rec = found
    if data["users"][uid].get("role") == "admin":
        admins = [k for k, v in data["users"].items() if v.get("role") == "admin"]
        if len(admins) <= 1:
            raise ValueError("cannot delete the last admin account")
    del data["users"][uid]
    _save_users(data)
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


def ensure_bootstrap_admin() -> str | None:
    """Create the initial admin from env vars when users.json is empty."""
    data = _load_users()
    if data["users"]:
        return None
    username = config.BOOTSTRAP_ADMIN_USER or "admin"
    password = config.BOOTSTRAP_ADMIN_PASSWORD
    if not password:
        sys.stderr.write(
            "No accounts exist and BOOTSTRAP_ADMIN_PASSWORD is not set; "
            "set it (and BOOTSTRAP_ADMIN_USER) or run: python3 auth.py create-user <name> --admin\n"
        )
        return None
    if len(password) < 8:
        sys.stderr.write("BOOTSTRAP_ADMIN_PASSWORD must be at least 8 characters; admin not created.\n")
        return None
    try:
        return create_user(username, password, role="admin")
    except ValueError as exc:
        sys.stderr.write(f"could not create bootstrap admin: {exc}\n")
        return None


# --------------------------------------------------------------------------
# Secret key & sessions
# --------------------------------------------------------------------------


def _session_key_path() -> Path:
    return storage.news_dir() / getattr(config, "SESSION_KEY_FILENAME", ".session_key")


def get_session_secret() -> bytes:
    if config.MARROW_SECRET_KEY:
        return config.MARROW_SECRET_KEY.encode("utf-8")
    path = _session_key_path()
    try:
        raw = path.read_text("utf-8").strip()
        if raw:
            return raw.encode("utf-8")
    except OSError:
        pass
    key = secrets.token_hex(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, key.encode("ascii"))
    finally:
        os.close(fd)
    return key.encode("ascii")


def create_session(user_id: str, role: str, ttl: int | None = None) -> str:
    ttl = int(config.COOKIE_TTL_SECONDS if ttl is None else ttl)
    now = int(time.time())
    payload = {
        "uid": user_id,
        "role": role,
        "iat": now,
        "exp": now + ttl,
        "csrf": secrets.token_urlsafe(24),
    }
    body = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = hmac.new(get_session_secret(), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64e(sig)}"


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
    rec = get_user(uid)
    if rec is None:
        return None
    payload["user_id"] = uid
    payload["role"] = rec.get("role", "user")
    return payload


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
    salt = base64.b64decode(blob["salt"])
    nonce = base64.b64decode(blob["nonce"])
    ciphertext = base64.b64decode(blob["ciphertext"])
    tag = base64.b64decode(blob["tag"])
    iterations = int(blob.get("iterations", _VAULT_ITERATIONS))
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


def save_user_secrets(user_id: str, data: dict) -> None:
    if not secrets_vault_enabled():
        raise RuntimeError("MARROW_SECRET_KEY is not configured")
    path = storage.user_secrets_path(user_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = encrypt_vault(dict(data))
    with storage.FileLock(path.with_name(path.name + ".lock")):
        storage.atomic_write_json(path, blob)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def save_user_secret(user_id: str, token: str, field: str = DEFAULT_TOKEN_FIELD) -> None:
    data = load_user_secrets(user_id)
    data[field] = token
    save_user_secrets(user_id, data)


def delete_user_secret(user_id: str, field: str | None = None) -> bool:
    path = storage.user_secrets_path(user_id)
    if not path.exists():
        return False
    try:
        if field is None:
            path.unlink()
            return True
        data = load_user_secrets(user_id)
        if field not in data:
            return False
        data.pop(field, None)
        if data:
            save_user_secrets(user_id, data)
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
    if env_name and _ENV_NAME_RE.fullmatch(env_name):
        value = os.environ.get(env_name, "")
        if value:
            return value
    rec = get_user(user_id)
    username = str(rec.get("username") if rec else user_id) or user_id
    var_name = "ABS_TOKEN_" + re.sub(r"[^A-Za-z0-9_]", "_", username).upper()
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
