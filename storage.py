#!/usr/bin/env python3
"""Atomic JSON persistence, sidecar storage, and the persistent backlog queue.

All writes go through a sibling temp file + ``fsync`` + ``os.replace`` so a
crash can never expose a half-written JSON document.  Cross-process mutations
are serialised with :class:`FileLock` (``fcntl.flock``).
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import config
import text_utils

# --------------------------------------------------------------------------
# Low-level helpers
# --------------------------------------------------------------------------


def news_dir() -> Path:
    return Path(config.NEWS_DIR)


def now_iso() -> str:
    return text_utils.now_iso()


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)


_BACKUP_JSON_NAMES = frozenset(
    {
        "users.json",
        "settings.json",
        "edition.json",
        "state.json",
        "reserve.json",
        "backlog.json",
        "ai_config.json",
        "worker_status.json",
        "live_stages.json",
        "scheduler_status.json",
    }
)


def atomic_write_bytes(path: Path | str, data: bytes) -> None:
    path = Path(path)
    _ensure_parent(path)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if path.name in _BACKUP_JSON_NAMES and path.is_file():
            backup = path.with_name(path.name + ".bak")
            backup_tmp = path.with_name(
                f"{backup.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
            )
            try:
                shutil.copyfile(path, backup_tmp)
                try:
                    os.chmod(backup_tmp, 0o600)
                except OSError:
                    pass
                os.replace(backup_tmp, backup)
            except OSError:
                try:
                    if backup_tmp.exists():
                        backup_tmp.unlink()
                except OSError:
                    pass
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        try:
            dir_fd = os.open(str(path.parent), os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        with contextlib.suppress(OSError):
            if tmp.exists():
                tmp.unlink()


def atomic_write_text(path: Path | str, text: str, encoding: str = "utf-8") -> None:
    atomic_write_bytes(path, text.encode(encoding))


def atomic_write_json(path: Path | str, data) -> None:
    # compact enough, but stable and human-inspectable
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def _quarantine_corrupt(path: Path) -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    target = path.with_name(f"{path.name}.corrupt-{stamp}-{int(time.time() * 1000) % 1000:03d}")
    try:
        if target.exists():
            target = path.with_name(
                f"{path.name}.corrupt-{stamp}-{uuid.uuid4().hex[:8]}"
            )
        os.replace(path, target)
        sys.stderr.write(f"storage: quarantined corrupt JSON {path} -> {target}\n")
    except OSError as exc:
        sys.stderr.write(f"storage: could not quarantine corrupt JSON {path}: {exc}\n")


def read_json(path: Path | str, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, NotADirectoryError):
        return default
    except (ValueError, UnicodeDecodeError):
        _quarantine_corrupt(Path(path))
        return default
    except OSError as exc:
        sys.stderr.write(f"storage: could not read JSON {path}: {exc}\n")
        return default


class FileLock:
    """Exclusive advisory lock using ``fcntl.flock``.

    The lock file itself is never removed (removing it races with waiters);
    it is tiny and lives next to the protected file.
    """

    def __init__(self, path: Path | str, timeout: float = 30.0, poll: float = 0.05):
        self.path = Path(path)
        self.timeout = timeout
        self.poll = poll
        self._fd: int | None = None

    def acquire(self) -> None:
        _ensure_parent(self.path)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fd = fd
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise TimeoutError(f"timed out waiting for lock {self.path}") from None
                time.sleep(self.poll)

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


class InstanceLock:
    """Non-blocking single-instance lock for the server process."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> bool:
        _ensure_parent(self.path)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            os.close(fd)
            return False
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.fsync(fd)
            with contextlib.suppress(OSError):
                os.chmod(self.path, 0o600)
        except OSError:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            with contextlib.suppress(OSError):
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None


@contextlib.contextmanager
def locked_json(
    path: Path | str, default=None, timeout: float = 30.0
) -> Iterator[tuple[dict, Callable[[], None]]]:
    """Yield (current_data, save_function) protected by an exclusive lock.

    Example::

        with locked_json(path, {"items": []}) as (data, save):
            data["items"].append(x)
            save()
    """
    path = Path(path)
    lock_path = path.with_name(path.name + ".lock")
    with FileLock(lock_path, timeout=timeout):
        loaded = read_json(path, default)
        if not isinstance(loaded, dict):
            loaded = dict(default) if isinstance(default, dict) else {}
        data: dict = loaded

        def save():
            atomic_write_json(path, data)

        yield data, save


SCHEMA_VERSIONS = {
    "users.json": 1,
    "sessions.json": 1,
    "login_attempts.json": 1,
    "backlog.json": 1,
    "index.json": 1,
    "archive.json": 1,
    "saved.json": 1,
    "notes.json": 1,
}


def _schema_targets(root: Path):
    yield root / "users.json", "users.json"
    yield root / "sessions.json", "sessions.json"
    yield root / "login_attempts.json", "login_attempts.json"
    yield root / "queue" / "backlog.json", "backlog.json"
    yield root / "store" / "podcasts" / "index.json", "index.json"
    users_root = root / "users"
    try:
        entries = sorted(users_root.iterdir()) if users_root.is_dir() else []
    except OSError:
        entries = []
    for entry in entries:
        if not entry.is_dir() or not valid_user_id(entry.name):
            continue
        yield entry / "archive.json", "archive.json"
        yield entry / "saved.json", "saved.json"
        yield entry / "notes.json", "notes.json"


def migrate_storage_schemas(root: str | Path | None = None) -> dict:
    """Stamp missing schema versions and report unsupported document versions.

    Migrations currently only need to add ``schema_version: 1`` to legacy
    versioned documents.  A document with a newer version than this code
    supports is left untouched and reported so startup can refuse to run
    against it instead of corrupting data.
    """
    base = Path(root if root is not None else news_dir()).resolve()
    migrated = 0
    problems: list[dict] = []
    for path, kind in _schema_targets(base):
        if not path.is_file():
            continue
        expected = SCHEMA_VERSIONS[kind]
        with FileLock(path.with_name(path.name + ".lock")):
            # Parse directly: read_json() quarantines corrupt documents, which
            # would let a corrupt users.json vanish across a container restart.
            try:
                data = json.loads(path.read_text("utf-8"))
            except (ValueError, UnicodeDecodeError):
                problems.append({
                    "path": str(path), "kind": kind, "found": None,
                    "supported": expected, "error": "document is not valid JSON",
                })
                continue
            if not isinstance(data, dict):
                problems.append({
                    "path": str(path), "kind": kind, "found": None,
                    "supported": expected, "error": "document is not a JSON object",
                })
                continue
            version = data.get("schema_version")
            if version is None:
                data["schema_version"] = expected
                atomic_write_json(path, data)
                migrated += 1
            elif (
                isinstance(version, bool)
                or not isinstance(version, int)
                or version != expected
            ):
                problems.append({
                    "path": str(path), "kind": kind, "found": version,
                    "supported": expected,
                })
    return {"ok": not problems, "migrated": migrated, "problems": problems}


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------

_USER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def valid_user_id(user_id: str) -> bool:
    return bool(_USER_ID_RE.fullmatch(user_id or "")) and user_id not in (".", "..")


def _uid(user_id: str) -> str:
    if not valid_user_id(user_id):
        raise ValueError(f"invalid user id: {user_id!r}")
    return user_id


def users_db_path() -> Path:
    return news_dir() / "users.json"


def users_root() -> Path:
    return news_dir() / "users"


def user_dir(user_id: str) -> Path:
    return users_root() / _uid(user_id)


def user_settings_path(user_id: str) -> Path:
    return user_dir(user_id) / "settings.json"


def user_edition_path(user_id: str) -> Path:
    return user_dir(user_id) / "edition.json"


def user_state_path(user_id: str) -> Path:
    return user_dir(user_id) / "state.json"


READ_URLS_CAP = 2000
READ_URLS_MAX_LENGTH = 2048


def user_secrets_path(user_id: str) -> Path:
    return user_dir(user_id) / "secrets.enc"


def user_reserve_path(user_id: str) -> Path:
    return user_dir(user_id) / "reserve.json"


def ai_config_path() -> Path:
    return news_dir() / "ai_config.json"


def system_secrets_path() -> Path:
    return news_dir() / "system_secrets.enc"


def article_store_dir() -> Path:
    return news_dir() / "store" / "articles"


def podcast_store_dir() -> Path:
    return news_dir() / "store" / "podcasts"


def podcast_index_path() -> Path:
    return podcast_store_dir() / "index.json"


def queue_dir() -> Path:
    return news_dir() / "queue"


def backlog_path() -> Path:
    return queue_dir() / "backlog.json"


def live_stages_path() -> Path:
    return queue_dir() / "live_stages.json"


def worker_status_path() -> Path:
    return queue_dir() / "worker_status.json"


def scheduler_status_path() -> Path:
    return queue_dir() / "scheduler_status.json"


def _sidecar_dir(kind: str) -> Path:
    if kind in ("article", "articles"):
        return article_store_dir()
    if kind in ("podcast", "podcasts"):
        return podcast_store_dir()
    raise ValueError(f"unknown sidecar kind: {kind}")


def _safe_sid(sidecar_id: str) -> str:
    if not re.fullmatch(r"[A-Fa-f0-9]{8,128}", sidecar_id or ""):
        raise ValueError(f"invalid sidecar id: {sidecar_id!r}")
    return sidecar_id.lower()


# --------------------------------------------------------------------------
# IDs and URL canonicalisation
# --------------------------------------------------------------------------


def canonicalize_url(url: str) -> str:
    """Canonical form used for sidecar keys and dedupe.

    Lower-cases scheme/host, drops the fragment and ``utm_*`` parameters, sorts
    remaining query parameters, and strips a trailing slash from the path.
    """
    url = (url or "").strip()
    parts = urllib.parse.urlsplit(url)
    query = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
    ]
    query.sort()
    path = parts.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, urllib.parse.urlencode(query), "")
    )


def validate_read_url(url) -> str | None:
    """Return a canonical http(s) URL safe for durable read-state storage."""
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw or len(raw) > READ_URLS_MAX_LENGTH:
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    canonical = canonicalize_url(raw)
    if not canonical or len(canonical) > READ_URLS_MAX_LENGTH:
        return None
    return canonical


def sanitize_read_urls(values) -> list[str]:
    """Validate, canonicalise, deduplicate (preserving order), and cap."""
    if not isinstance(values, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        canonical = validate_read_url(raw)
        if not canonical or canonical in seen:
            continue
        seen.add(canonical)
        out.append(canonical)
        if len(out) >= READ_URLS_CAP:
            break
    return out


def article_sidecar_id(url: str) -> str:
    return hashlib.sha256(canonicalize_url(url).encode("utf-8")).hexdigest()


def podcast_sidecar_id(audio_sha256: str, user_id: str | None = None, shared: bool | None = None) -> str:
    if shared is None:
        shared = bool(config.SHARED_TRANSCRIPT_CACHE)
    key = audio_sha256 or ""
    if user_id and not shared:
        key = f"{user_id}:{key}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Sidecars
# --------------------------------------------------------------------------


def article_sidecar_path(sidecar_id: str) -> Path:
    return article_store_dir() / (_safe_sid(sidecar_id) + ".json")


def podcast_sidecar_path(sidecar_id: str) -> Path:
    return podcast_store_dir() / (_safe_sid(sidecar_id) + ".json")


def read_sidecar(kind: str, sidecar_id: str, default=None):
    return read_json(_sidecar_dir(kind) / (_safe_sid(sidecar_id) + ".json"), default)


def write_sidecar(kind: str, sidecar_id: str, data: dict) -> None:
    path = _sidecar_dir(kind) / (_safe_sid(sidecar_id) + ".json")
    lock = path.with_name(path.name + ".lock")
    with FileLock(lock):
        atomic_write_json(path, data)


def read_article_sidecar(sidecar_id: str, default=None):
    return read_sidecar("article", sidecar_id, default)


def write_article_sidecar(sidecar_id: str, data: dict) -> None:
    write_sidecar("article", sidecar_id, data)


def read_podcast_sidecar(sidecar_id: str, default=None):
    return read_sidecar("podcast", sidecar_id, default)


def _podcast_index_record(sidecar: dict, user_id: str | None = None) -> dict:
    audio_raw = sidecar.get("audio")
    audio = audio_raw if isinstance(audio_raw, dict) else {}
    abs_raw = sidecar.get("abs")
    abs_info = abs_raw if isinstance(abs_raw, dict) else {}
    scope_user = str(user_id or sidecar.get("user_id") or "")
    record = {
        "sidecar_id": str(sidecar.get("id") or "").lower(),
        "relative_path": str(audio.get("relative_path") or ""),
        "library_item_id": str(abs_info.get("library_item_id") or ""),
        "episode_id": str(abs_info.get("episode_id") or ""),
        "size": int(audio.get("size_bytes") or 0),
        "mtime": audio.get("mtime"),
        "sha256": str(audio.get("sha256") or ""),
    }
    if scope_user:
        record["user_id"] = scope_user
    return record


def _index_keys_for_record(record: dict) -> list[str]:
    keys = []
    prefix = ""
    if not config.SHARED_TRANSCRIPT_CACHE:
        scope_user = str(record.get("user_id") or "")
        if scope_user:
            prefix = f"user:{scope_user}:"
    if record.get("relative_path"):
        keys.append(prefix + "path:" + str(record["relative_path"]))
    lib = record.get("library_item_id") or ""
    ep = record.get("episode_id") or ""
    if lib or ep:
        keys.append(prefix + f"episode:{lib}:{ep}")
    return keys


def _save_podcast_index(index: dict) -> None:
    path = podcast_index_path()
    with FileLock(path.with_name(path.name + ".lock")):
        atomic_write_json(path, index)


def _update_podcast_index(sidecar: dict, user_id: str | None = None) -> None:
    path = podcast_index_path()
    with FileLock(path.with_name(path.name + ".lock")):
        existing = read_json(path, None)
        if not isinstance(existing, dict) or not isinstance(existing.get("entries"), dict):
            existing = {"schema_version": 1, "entries": {}}
        entries = dict(existing["entries"])
        record = _podcast_index_record(sidecar, user_id=user_id)
        sid = record["sidecar_id"]
        if sid:
            entries = {
                k: v
                for k, v in entries.items()
                if not (isinstance(v, dict) and v.get("sidecar_id") == sid)
            }
            for key in _index_keys_for_record(record):
                entries[key] = record
        atomic_write_json(path, {"schema_version": 1, "entries": entries})


def write_podcast_sidecar(sidecar_id: str, data: dict, user_id: str | None = None) -> None:
    if user_id and not data.get("user_id"):
        data["user_id"] = user_id
    write_sidecar("podcast", sidecar_id, data)
    _update_podcast_index(data, user_id=user_id)


def _rebuild_podcast_index() -> dict:
    entries: dict[str, dict] = {}
    directory = podcast_store_dir()
    try:
        files = sorted(directory.glob("*.json"))
    except OSError:
        files = []
    for entry in files:
        if entry.name == "index.json":
            continue
        sidecar = read_json(entry, None)
        if not isinstance(sidecar, dict):
            continue
        raw_audio = sidecar.get("audio")
        audio = raw_audio if isinstance(raw_audio, dict) else {}
        if not str(audio.get("sha256") or "").strip():
            # missing_audio/pending sidecars must not overwrite real entries.
            continue
        record = _podcast_index_record(sidecar)
        if not record["sidecar_id"]:
            continue
        for key in _index_keys_for_record(record):
            entries[key] = record
    index = {"schema_version": 1, "entries": entries}
    _save_podcast_index(index)
    return index


def read_podcast_index() -> dict:
    data = read_json(podcast_index_path(), None)
    if isinstance(data, dict) and isinstance(data.get("entries"), dict):
        return data
    return _rebuild_podcast_index()


def lookup_podcast_index(
    *,
    relative_path: str = "",
    library_item_id: str = "",
    episode_id: str = "",
    user_id: str | None = None,
) -> dict | None:
    index = read_podcast_index()
    entries = index.get("entries") or {}
    for key in _index_keys_for_record({
        "relative_path": relative_path,
        "library_item_id": library_item_id,
        "episode_id": episode_id,
        "user_id": user_id or "",
    }):
        record = entries.get(key)
        if isinstance(record, dict):
            return dict(record)
    return None


def prune_old_sidecars(retention_days: float | None = None, keep_ids: set[str] | None = None) -> int:
    """Remove sidecars last modified more than ``retention_days`` ago.

    ``keep_ids`` (if given) is a collection of sidecar ids to preserve no
    matter the age.  Returns the number of files removed.
    """
    if retention_days is None:
        retention_days = float(config.SIDECAR_RETENTION_DAYS)
    if retention_days <= 0:
        return 0
    cutoff = time.time() - retention_days * 86400
    keep = {str(x).lower() for x in (keep_ids or set())}
    removed = 0
    podcast_removed = False
    for directory in (article_store_dir(), podcast_store_dir()):
        is_podcast_dir = directory == podcast_store_dir()
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.endswith(".json.lock"):
                # Never remove the podcast index lock; only prune orphaned
                # sidecar locks whose 64-hex sidecar JSON no longer exists.
                if entry.name == "index.json.lock":
                    continue
                sid_name = entry.name[: -len(".json.lock")].lower()
                if not re.fullmatch(r"[0-9a-f]{64}", sid_name):
                    continue
                base = entry.with_name(entry.name[: -len(".lock")])
                if not base.exists():
                    with contextlib.suppress(OSError):
                        entry.unlink()
                continue
            if not entry.name.endswith(".json") or entry.name == "index.json":
                continue
            sid = entry.name[:-5].lower()
            if sid in keep:
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    lock_path = entry.with_name(entry.name + ".lock")
                    with contextlib.suppress(OSError):
                        if lock_path.exists():
                            lock_path.unlink()
                    removed += 1
                    if is_podcast_dir:
                        podcast_removed = True
            except OSError:
                pass
    if removed or podcast_removed:
        index_path = podcast_index_path()
        with FileLock(index_path.with_name(index_path.name + ".lock")):
            existing = read_json(index_path, None)
            if isinstance(existing, dict) and isinstance(existing.get("entries"), dict):
                entries = {}
                for k, v in existing["entries"].items():
                    if not isinstance(v, dict):
                        continue
                    sid = str(v.get("sidecar_id") or "").strip().lower()
                    if not sid:
                        continue
                    try:
                        exists = podcast_sidecar_path(sid).exists()
                    except ValueError:
                        continue
                    if exists:
                        entries[k] = v
                atomic_write_json(index_path, {"schema_version": 1, "entries": entries})
    return removed


# --------------------------------------------------------------------------
# Per-user JSON documents
# --------------------------------------------------------------------------


def load_user_settings(user_id: str) -> dict:
    data = read_json(user_settings_path(user_id), {})
    return data if isinstance(data, dict) else {}


def save_user_settings(user_id: str, data: dict) -> None:
    path = user_settings_path(user_id)
    with FileLock(path.with_name(path.name + ".lock")):
        atomic_write_json(path, data)


def load_user_state(user_id: str) -> dict:
    data = read_json(user_state_path(user_id), {})
    return data if isinstance(data, dict) else {}


def save_user_state(user_id: str, data: dict) -> None:
    path = user_state_path(user_id)
    with FileLock(path.with_name(path.name + ".lock")):
        atomic_write_json(path, data)


def load_read_urls(user_id: str) -> list[str]:
    state = load_user_state(user_id)
    return sanitize_read_urls(state.get("read_urls") or [])


def update_user_read_urls(user_id: str, urls, read: bool) -> list[str]:
    """Atomically add/remove canonical read URLs in ``state.json``.

    Newly read URLs are stored most-recent-first; unread removes matching
    canonical URLs. Invalid URLs raise ``ValueError`` so callers can reject
    malformed mutations before touching disk.
    """
    raw_values = [urls] if isinstance(urls, str) else list(urls or [])
    canonical_values: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        canonical = validate_read_url(raw)
        if not canonical:
            raise ValueError("invalid read-state URL")
        if canonical not in seen:
            seen.add(canonical)
            canonical_values.append(canonical)
    with locked_json(user_state_path(user_id), {}) as (state, save):
        existing = sanitize_read_urls(state.get("read_urls") or [])
        if read:
            merged = canonical_values + [u for u in existing if u not in seen]
            updated = sanitize_read_urls(merged)
        else:
            remove = set(canonical_values)
            updated = [u for u in existing if u not in remove]
        state["read_urls"] = updated
        save()
    return updated


def load_user_edition(user_id: str) -> dict | None:
    data = read_json(user_edition_path(user_id))
    return data if isinstance(data, dict) else None


def save_user_edition(user_id: str, data: dict) -> None:
    path = user_edition_path(user_id)
    with FileLock(path.with_name(path.name + ".lock")):
        atomic_write_json(path, data)


def load_user_reserve(user_id: str) -> dict:
    data = read_json(user_reserve_path(user_id), {})
    return data if isinstance(data, dict) else {}


def save_user_reserve(user_id: str, data: dict) -> None:
    path = user_reserve_path(user_id)
    with FileLock(path.with_name(path.name + ".lock")):
        atomic_write_json(path, data)


# --------------------------------------------------------------------------
# Per-user article archive and saved/read-later metadata
# --------------------------------------------------------------------------


def user_archive_path(user_id: str) -> Path:
    return user_dir(user_id) / "archive.json"


def user_saved_path(user_id: str) -> Path:
    return user_dir(user_id) / "saved.json"


def _load_article_library(path: Path) -> dict[str, dict]:
    data = read_json(path, {})
    raw_items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw_items, dict):
        return {}
    items: dict[str, dict] = {}
    for raw_sid, meta in raw_items.items():
        try:
            sid = _safe_sid(str(raw_sid))
        except ValueError:
            continue
        if isinstance(meta, dict):
            items[sid] = dict(meta)
    return items


def _save_article_library(path: Path, items: dict[str, dict]) -> None:
    clean = {}
    for raw_sid, meta in (items or {}).items():
        try:
            sid = _safe_sid(str(raw_sid))
        except ValueError:
            continue
        if isinstance(meta, dict):
            clean[sid] = dict(meta)
    with FileLock(path.with_name(path.name + ".lock")):
        atomic_write_json(path, {"schema_version": 1, "items": clean})


def load_user_archive(user_id: str) -> dict[str, dict]:
    return _load_article_library(user_archive_path(user_id))


def load_user_saved(user_id: str) -> dict[str, dict]:
    return _load_article_library(user_saved_path(user_id))


def save_user_archive(user_id: str, items: dict[str, dict]) -> None:
    _save_article_library(user_archive_path(user_id), items)


def save_user_saved(user_id: str, items: dict[str, dict]) -> None:
    _save_article_library(user_saved_path(user_id), items)


def archive_sidecar_ids(user_id: str) -> set[str]:
    return set(load_user_archive(user_id))


def saved_sidecar_ids(user_id: str) -> set[str]:
    return set(load_user_saved(user_id))


def merge_user_archive(user_id: str, entries: dict[str, dict]) -> int:
    """Merge compact archive metadata keyed by sidecar id; preserve archived_at."""
    if not isinstance(entries, dict) or not entries:
        return 0
    added = 0
    changed = False
    now = now_iso()
    with locked_json(user_archive_path(user_id), {"schema_version": 1, "items": {}}) as (data, save):
        items = data.get("items")
        if not isinstance(items, dict):
            items = {}
            data["items"] = items
        data["schema_version"] = 1
        for raw_sid, meta in entries.items():
            try:
                sid = _safe_sid(str(raw_sid))
            except ValueError:
                continue
            if not isinstance(meta, dict):
                continue
            existing = items.get(sid)
            if not isinstance(existing, dict):
                clean = {k: v for k, v in meta.items() if v not in (None, "")}
                clean.setdefault("archived_at", now)
                items[sid] = clean
                added += 1
                changed = True
                continue
            updated = False
            for key, value in meta.items():
                if value in (None, ""):
                    continue
                if existing.get(key) != value:
                    existing[key] = value
                    updated = True
            if updated:
                changed = True
        if changed:
            save()
    return added


def set_user_saved(user_id: str, sidecar_id: str, entry: dict | None = None, saved: bool = True) -> dict[str, dict]:
    """Add, update, or remove one saved article and return the full saved map."""
    sid = _safe_sid(str(sidecar_id))
    path = user_saved_path(user_id)
    with locked_json(path, {"schema_version": 1, "items": {}}) as (data, save):
        items = data.get("items")
        if not isinstance(items, dict):
            items = {}
            data["items"] = items
        data["schema_version"] = 1
        if saved:
            clean = dict(items.get(sid) or {})
            if isinstance(entry, dict):
                for key, value in entry.items():
                    if value not in (None, ""):
                        clean[key] = value
            clean.setdefault("saved_at", now_iso())
            clean["sidecar_id"] = sid
            items[sid] = clean
        else:
            items.pop(sid, None)
        save()
        return {k: dict(v) for k, v in items.items() if isinstance(v, dict)}


def set_library_tags(user_id: str, library: str, sidecar_id: str, tags: list[str]) -> dict | None:
    """Replace tags on one saved or archived article; return the updated entry."""
    if library not in ("saved", "archive"):
        raise ValueError("library must be saved or archive")
    sid = _safe_sid(str(sidecar_id))
    path = user_saved_path(user_id) if library == "saved" else user_archive_path(user_id)
    entry = None
    with locked_json(path, {"schema_version": 1, "items": {}}) as (data, save):
        items = data.get("items")
        if not isinstance(items, dict):
            return None
        current = items.get(sid)
        if not isinstance(current, dict):
            return None
        entry = dict(current)
        clean = []
        seen = set()
        for raw in tags or []:
            tag = " ".join(str(raw or "").strip().lower().split())
            if tag and tag not in seen:
                seen.add(tag)
                clean.append(tag)
        if clean:
            entry["tags"] = clean
        else:
            entry.pop("tags", None)
        items[sid] = entry
        data["schema_version"] = 1
        save()
    return dict(entry)


def clear_user_archive(user_id: str) -> int:
    path = user_archive_path(user_id)
    with locked_json(path, {"schema_version": 1, "items": {}}) as (data, save):
        items = data.get("items")
        count = len(items) if isinstance(items, dict) else 0
        data.clear()
        data.update({"schema_version": 1, "items": {}})
        save()
    return count


# --------------------------------------------------------------------------
# Worker telemetry (live stages, heartbeat, scheduler)
# --------------------------------------------------------------------------


def _locked_read_dict(path: Path) -> dict:
    lock_path = path.with_name(path.name + ".lock")
    with FileLock(lock_path):
        data = read_json(path, {})
    return data if isinstance(data, dict) else {}


def _locked_write_dict(path: Path, data: dict) -> None:
    lock_path = path.with_name(path.name + ".lock")
    with FileLock(lock_path):
        atomic_write_json(path, data)


def load_live_stages() -> dict:
    return _locked_read_dict(live_stages_path())


def save_live_stages(data: dict) -> None:
    _locked_write_dict(live_stages_path(), data)


def update_live_stage(task_id: str, **fields) -> dict:
    with locked_json(live_stages_path(), {"stages": {}}) as (data, save):
        stages = data.get("stages")
        if not isinstance(stages, dict):
            stages = {}
            data["stages"] = stages
        current = stages.get(task_id)
        record = dict(current) if isinstance(current, dict) else {}
        record.update(fields)
        record["task_id"] = task_id
        stages[task_id] = record
        save()
        return dict(record)


def clear_live_stage(task_id: str) -> None:
    with locked_json(live_stages_path(), {"stages": {}}) as (data, save):
        stages = data.get("stages")
        if isinstance(stages, dict) and task_id in stages:
            del stages[task_id]
            save()


def read_worker_status() -> dict:
    return _locked_read_dict(worker_status_path())


def write_worker_status(data: dict) -> None:
    _locked_write_dict(worker_status_path(), data)


def read_scheduler_status() -> dict:
    return _locked_read_dict(scheduler_status_path())


def write_scheduler_status(data: dict) -> None:
    _locked_write_dict(scheduler_status_path(), data)


# --------------------------------------------------------------------------
# Backlog queue
# --------------------------------------------------------------------------

_BACKOFF_SCHEDULE = (300, 1800, 7200)


def _empty_queue() -> dict:
    return {"schema_version": 1, "tasks": []}


def _load_queue() -> dict:
    data = read_json(backlog_path(), None)
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        data = _empty_queue()
    data.setdefault("schema_version", 1)
    return data


def _new_task_id() -> str:
    return "task_" + uuid.uuid4().hex[:16]


def _task_dedupe_key(task: dict) -> str:
    if task.get("dedupe_key"):
        return str(task["dedupe_key"])
    payload = task.get("payload") or {}
    for key in ("sidecar_id", "url", "episode_key", "audio_path"):
        if payload.get(key):
            return f"{task.get('type')}:{payload[key]}"
    return ""


def enqueue_task(task: dict) -> str:
    """Add a task to the persistent queue and return its id.

    Pending/running tasks with the same dedupe key are reused rather than
    duplicated.  Terminal (done/failed) tasks do not block a new enqueue.
    """
    now = time.time()
    entry = {
        "id": task.get("id") or _new_task_id(),
        "type": task.get("type", "article_extract"),
        "payload": dict(task.get("payload") or {}),
        "status": "pending",
        "attempts": int(task.get("attempts", 0) or 0),
        "max_attempts": int(task.get("max_attempts", config.EXTRACT_MAX_RETRIES) or 0),
        "created_at": task.get("created_at") or now_iso(),
        "updated_at": now_iso(),
        "next_attempt_at": task.get("next_attempt_at") if task.get("next_attempt_at") is not None else now,
        "last_error": task.get("last_error"),
    }
    if task.get("user_ids"):
        entry["user_ids"] = list(task["user_ids"])
    if task.get("dedupe_key"):
        entry["dedupe_key"] = str(task["dedupe_key"])
    key = _task_dedupe_key(entry)
    with locked_json(backlog_path(), _empty_queue()) as (data, save):
        if key:
            for existing in data["tasks"]:
                if (
                    existing.get("status") in ("pending", "running")
                    and _task_dedupe_key(existing) == key
                ):
                    # make sure newer references are not lost
                    if entry.get("user_ids"):
                        users = set(existing.get("user_ids") or []) | set(entry["user_ids"])
                        existing["user_ids"] = sorted(users)
                    save()
                    return existing["id"]
        data["tasks"].append(entry)
        save()
    return entry["id"]


def _task_due(task: dict, now: float) -> bool:
    if task.get("status") != "pending":
        return False
    nxt = task.get("next_attempt_at")
    if isinstance(nxt, str):
        # accept ISO strings as a convenience
        try:
            import datetime

            nxt = datetime.datetime.fromisoformat(nxt.replace("Z", "+00:00")).timestamp()
        except ValueError:
            nxt = 0
    if nxt is None:
        return True
    try:
        return float(nxt) <= now
    except (TypeError, ValueError):
        return True


def claim_due_tasks(
    limit: int | None = 10,
    now: float | None = None,
    types=None,
    stale_failed: list[dict] | None = None,
) -> list[dict]:
    """Mark up to ``limit`` due pending tasks as running and return copies.

    ``limit=None`` claims every due task.  Stale ``running`` tasks left over
    from a crashed/restarted worker are recovered (reset to pending, or marked
    failed once they have exhausted their attempts).  When ``stale_failed`` is
    supplied, copies of tasks failed by stale recovery are appended so the
    caller can update their editions.
    """
    now = time.time() if now is None else float(now)
    claimed: list[dict] = []
    changed = False
    stale_seconds = float(getattr(config, "WORKER_TASK_STALE_SECONDS", 1800))
    with locked_json(backlog_path(), _empty_queue()) as (data, save):
        for task in data["tasks"]:
            if task.get("status") != "running":
                continue
            claimed_at = _parse_iso_epoch(task.get("claimed_at"))
            if claimed_at is None or now - claimed_at <= stale_seconds:
                continue
            attempts = int(task.get("attempts", 0) or 0)
            max_attempts = int(
                task.get("max_attempts", config.EXTRACT_MAX_RETRIES) or 0
            )
            task["updated_at"] = now_iso()
            task["claimed_at"] = None
            if attempts >= max_attempts:
                task["status"] = "failed"
                task["next_attempt_at"] = None
                if not task.get("last_error"):
                    task["last_error"] = "stale claim recovery: max attempts reached"
                if stale_failed is not None:
                    stale_failed.append(copy.deepcopy(task))
            else:
                task["status"] = "pending"
                task["next_attempt_at"] = now
            changed = True
        for task in data["tasks"]:
            if limit is not None and len(claimed) >= limit:
                break
            if types is not None and task.get("type") not in types:
                continue
            if not _task_due(task, now):
                continue
            task["status"] = "running"
            task["attempts"] = int(task.get("attempts", 0) or 0) + 1
            task["updated_at"] = now_iso()
            task["claimed_at"] = now
            task["next_attempt_at"] = None
            claimed.append(copy.deepcopy(task))
        if claimed or changed:
            save()
    return claimed


def complete_task(task_id: str) -> dict | None:
    with locked_json(backlog_path(), _empty_queue()) as (data, save):
        for task in data["tasks"]:
            if task.get("id") == task_id:
                task["status"] = "done"
                task["updated_at"] = now_iso()
                task["next_attempt_at"] = None
                task["last_error"] = None
                save()
                return copy.deepcopy(task)
    return None


def fail_task(
    task_id: str,
    backoff_sec: float | None = None,
    permanent: bool = False,
    error: str | None = None,
) -> dict | None:
    """Record a failed attempt, scheduling a retry unless terminal."""
    now = time.time()
    with locked_json(backlog_path(), _empty_queue()) as (data, save):
        for task in data["tasks"]:
            if task.get("id") != task_id:
                continue
            attempts = int(task.get("attempts", 0) or 0)
            max_attempts = int(task.get("max_attempts", config.EXTRACT_MAX_RETRIES) or 0)
            task["updated_at"] = now_iso()
            if error is not None:
                task["last_error"] = error
            if permanent or attempts >= max_attempts:
                task["status"] = "failed"
                task["next_attempt_at"] = None
            else:
                if backoff_sec is None:
                    idx = max(0, min(attempts - 1, len(_BACKOFF_SCHEDULE) - 1))
                    backoff_sec = _BACKOFF_SCHEDULE[idx]
                task["status"] = "pending"
                task["next_attempt_at"] = now + float(backoff_sec)
            save()
            return copy.deepcopy(task)
    return None


def skip_task(task_id: str, error: str | None = None) -> dict | None:
    """Record a terminal non-failure outcome (for example paywalled/blocked)."""
    with locked_json(backlog_path(), _empty_queue()) as (data, save):
        for task in data["tasks"]:
            if task.get("id") != task_id:
                continue
            task["status"] = "skipped"
            task["updated_at"] = now_iso()
            task["next_attempt_at"] = None
            task["claimed_at"] = None
            if error is not None:
                task["last_error"] = str(error)
            save()
            return copy.deepcopy(task)
    return None


def reclassify_legacy_skipped_tasks() -> int:
    """Move old paywalled/blocked failed article tasks to the skipped state."""
    changed = 0
    with locked_json(backlog_path(), _empty_queue()) as (data, save):
        for task in data["tasks"]:
            if (
                task.get("type") == "article_extract"
                and task.get("status") == "failed"
                and str(task.get("last_error") or "").strip().lower()
                in ("paywalled", "blocked")
            ):
                task["status"] = "skipped"
                task["next_attempt_at"] = None
                task["claimed_at"] = None
                changed += 1
        if changed:
            save()
    return changed


def retry_task(task_id: str) -> dict | None:
    """Re-queue a failed/retrying task immediately with a fresh attempt budget."""
    with locked_json(backlog_path(), _empty_queue()) as (data, save):
        for task in data["tasks"]:
            if task.get("id") != task_id:
                continue
            if task.get("status") not in ("failed", "pending"):
                return None
            task["status"] = "pending"
            task["attempts"] = 0
            task["next_attempt_at"] = time.time()
            task["claimed_at"] = None
            task["updated_at"] = now_iso()
            task["last_error"] = None
            save()
            return copy.deepcopy(task)
    return None


def dismiss_task(task_id: str) -> dict | None:
    """Remove a failed/retrying task from the queue."""
    with locked_json(backlog_path(), _empty_queue()) as (data, save):
        kept = []
        removed = None
        for task in data["tasks"]:
            if task.get("id") == task_id and task.get("status") in ("failed", "pending"):
                removed = copy.deepcopy(task)
                continue
            kept.append(task)
        if removed is not None:
            data["tasks"] = kept
            save()
        return removed


def get_task(task_id: str) -> dict | None:
    for task in _load_queue()["tasks"]:
        if task.get("id") == task_id:
            return copy.deepcopy(task)
    return None


def list_tasks(status: str | None = None) -> list[dict]:
    tasks = _load_queue()["tasks"]
    if status is not None:
        tasks = [t for t in tasks if t.get("status") == status]
    return [copy.deepcopy(t) for t in tasks]


def queue_size() -> int:
    return len(_load_queue()["tasks"])


def _parse_iso_epoch(value) -> float | None:
    return text_utils.parse_iso_epoch(value)


def prune_backlog(
    max_age_hours: float = 48.0, keep_ids: set[str] | None = None
) -> int:
    """Drop terminal (done/failed) queue entries older than ``max_age_hours``."""
    if max_age_hours <= 0:
        return 0
    cutoff = time.time() - float(max_age_hours) * 3600
    keep = {str(x) for x in (keep_ids or set())}
    removed = 0
    with locked_json(backlog_path(), _empty_queue()) as (data, save):
        kept = []
        for task in data["tasks"]:
            if task.get("status") in ("done", "failed", "skipped") and task.get("id") not in keep:
                age_ts = _parse_iso_epoch(task.get("updated_at")) or _parse_iso_epoch(
                    task.get("created_at")
                )
                if age_ts is not None and age_ts < cutoff:
                    removed += 1
                    continue
            kept.append(task)
        if removed:
            data["tasks"] = kept
            save()
    return removed
