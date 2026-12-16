#!/usr/bin/env python3
"""Create and restore compressed archives of the DailyMarrow+ data folder."""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath

import config
import storage

EXCLUDED_NAMES = {"search.db", "search.db-wal", "search.db-shm"}
MAX_ARCHIVE_MEMBERS = 100_000
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024 * 1024


def _excluded(rel: PurePosixPath) -> bool:
    if "__pycache__" in rel.parts or "feed_cache" in rel.parts:
        return True
    if any(part.startswith(".restore-") for part in rel.parts):
        return True
    name = rel.name
    if name in EXCLUDED_NAMES:
        return True
    if name.endswith(".lock"):
        return True
    if ".tmp." in name:
        return True
    if ".pre-restore-" in name and name.endswith(".tar.gz"):
        return True
    return False


def _iter_backup_files(root: Path):
    if not root.is_dir():
        raise FileNotFoundError(f"data directory not found: {root}")
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = PurePosixPath(*path.relative_to(root).parts)
        if _excluded(rel):
            continue
        yield path, rel


def write_archive(fileobj, *, root: str | Path | None = None) -> int:
    """Write a deterministic tar.gz of *root* to a binary file object."""
    root_path = Path(root if root is not None else config.NEWS_DIR)
    count = 0
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with tarfile.open(fileobj=fileobj, mode="w:gz") as tf:
        for path, rel in _iter_backup_files(root_path):
            fd = os.open(str(path), flags)
            with os.fdopen(fd, "rb") as fh:
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode):
                    continue
                info = tarfile.TarInfo(name=str(rel))
                info.size = st.st_size
                info.mode = 0o600
                info.mtime = int(st.st_mtime)
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                tf.addfile(info, fh)
                count += 1
    return count


def create_archive(dest: str | Path | None = None, *, root: str | Path | None = None) -> Path:
    """Create a backup archive and return its path."""
    root_path = Path(root if root is not None else config.NEWS_DIR).resolve()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    default_name = f"dailymarrow-backup-{stamp}.tar.gz"
    if dest is None:
        target = Path.cwd() / default_name
    else:
        target = Path(dest)
        if target.exists() and target.is_dir():
            target = target / default_name
    target = target.resolve()
    if target == root_path or root_path in target.parents:
        raise ValueError("backup destination must be outside NEWS_DIR")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            write_archive(fh, root=root_path)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        with contextlib.suppress(OSError):
            target.unlink()
        raise
    with contextlib.suppress(OSError):
        os.chmod(target, 0o600)
    return target


def _safe_member_path(name: str) -> PurePosixPath:
    raw = str(name or "").replace("\\", "/")
    if not raw or raw.startswith("/") or "\\" in str(name or ""):
        raise ValueError(f"unsafe archive member path: {name!r}")
    rel = PurePosixPath(raw)
    if rel.is_absolute() or not rel.parts or ".." in rel.parts:
        raise ValueError(f"unsafe archive member path: {name!r}")
    return rel


def _validated_members(tf: tarfile.TarFile):
    members = []
    total_bytes = 0
    file_count = 0
    for member in tf.getmembers():
        if member.isdir():
            continue
        if not member.isfile():
            raise ValueError(f"archive contains non-file member: {member.name!r}")
        rel = _safe_member_path(member.name)
        if _excluded(rel):
            continue
        file_count += 1
        size = int(member.size or 0)
        if size < 0:
            raise ValueError(f"archive member has invalid size: {member.name!r}")
        total_bytes += size
        if file_count > MAX_ARCHIVE_MEMBERS:
            raise ValueError("archive contains too many files")
        if total_bytes > MAX_ARCHIVE_BYTES:
            raise ValueError("archive is too large to restore")
        members.append((member, rel))
    if not members:
        raise ValueError("archive contains no data files")
    return members


def _unique_path(candidate: Path) -> Path:
    n = 2
    out = candidate
    while out.exists():
        out = candidate.with_name(f"{candidate.name.rsplit('.tar.gz', 1)[0]}-{n}.tar.gz")
        n += 1
    return out


def _write_pre_restore_backup(root: Path) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidates = [
        root.with_name(f"{root.name}.pre-restore-{stamp}.tar.gz"),
        root / f".{root.name}.pre-restore-{stamp}.tar.gz",
    ]
    for candidate in candidates:
        pre = _unique_path(candidate)
        try:
            fd = os.open(str(pre), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError:
            continue
        try:
            with os.fdopen(fd, "wb") as fh:
                write_archive(fh, root=root)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            with contextlib.suppress(OSError):
                pre.unlink()
            raise
        with contextlib.suppress(OSError):
            os.chmod(pre, 0o600)
        return str(pre)
    raise OSError("could not create a pre-restore backup on the data volume")


def restore_archive(archive: str | Path, dest: str | Path | None = None) -> dict:
    """Safely restore *archive* into *dest* (default NEWS_DIR).

    Staging happens inside the data directory so moves stay on one filesystem,
    and existing data is archived before its contents are replaced. The
    pre-restore backup goes beside the data directory when writable, otherwise
    inside it as a hidden archive.
    """
    archive_path = Path(archive)
    if not archive_path.is_file():
        raise FileNotFoundError(f"backup archive not found: {archive_path}")
    root = Path(dest if dest is not None else config.NEWS_DIR).resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = None
    lock_cls = getattr(storage, "InstanceLock", None)
    if lock_cls is not None:
        lock = lock_cls(root / ".server.lock")
        if not lock.acquire():
            raise RuntimeError(f"stop the DailyMarrow server using {root} before restoring")
    extracted = 0
    pre_backup = None
    stage = None
    try:
        stage = Path(tempfile.mkdtemp(prefix=".restore-", dir=str(root)))
        with tarfile.open(archive_path, "r:gz") as tf:
            members = _validated_members(tf)
            for member, rel in members:
                out = stage.joinpath(*rel.parts)
                out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                src = tf.extractfile(member)
                if src is None:
                    raise ValueError(f"could not read archive member: {member.name!r}")
                fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    shutil.copyfileobj(src, fh, 64 * 1024)
                with contextlib.suppress(OSError):
                    os.chmod(out, 0o600)
                extracted += 1
        existing = [
            child for child in root.iterdir()
            if child.name not in (stage.name, ".server.lock")
        ]
        preserve = {stage.name, ".server.lock"}
        if existing:
            pre_backup = _write_pre_restore_backup(root)
            pre_path = Path(pre_backup)
            if pre_path.parent == root:
                preserve.add(pre_path.name)
            for child in list(root.iterdir()):
                if child.name in preserve:
                    continue
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
        for src in sorted(stage.rglob("*")):
            if src.is_dir():
                continue
            rel = src.relative_to(stage)
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.replace(src, target)
            with contextlib.suppress(OSError):
                os.chmod(target, 0o600)
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        if lock is not None:
            lock.release()
    return {
        "restored_to": str(root),
        "files": extracted,
        "pre_restore_backup": pre_backup,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DailyMarrow+ backup and restore")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_create = sub.add_parser("create", help="create a backup archive of NEWS_DIR")
    p_create.add_argument("dest", nargs="?", help="archive output path (or existing directory)")
    p_restore = sub.add_parser("restore", help="restore a backup archive into NEWS_DIR")
    p_restore.add_argument("archive", help="backup .tar.gz archive")
    p_restore.add_argument("dest", nargs="?", help="target data directory (default NEWS_DIR)")
    p_restore.add_argument("--yes", action="store_true", help="replace non-empty data without prompting")
    args = parser.parse_args(argv)

    if args.cmd == "create":
        try:
            path = create_archive(args.dest)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"backup failed: {exc}\n")
            return 1
        print(path)
        return 0
    if args.cmd == "restore":
        root = Path(args.dest if args.dest is not None else config.NEWS_DIR).resolve()
        if root.exists() and any(root.iterdir()) and not args.yes:
            if not sys.stdin.isatty():
                sys.stderr.write(
                    "refusing to restore into a non-empty data directory without --yes\n"
                )
                return 1
            answer = input(
                f"Replace data in {root}? A pre-restore backup will be created. [y/N] "
            ).strip().lower()
            if answer not in ("y", "yes"):
                print("Cancelled.")
                return 1
        try:
            result = restore_archive(args.archive, args.dest)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"restore failed: {exc}\n")
            return 1
        print(f"Restored {result['files']} files to {result['restored_to']}")
        if result.get("pre_restore_backup"):
            print(f"Previous data saved to {result['pre_restore_backup']}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
