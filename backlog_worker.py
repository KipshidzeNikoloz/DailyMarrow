#!/usr/bin/env python3
"""Background worker for deferred article extraction and podcast transcription.

Claims due tasks from ``queue/backlog.json`` (see ``storage.py``), processes
article extraction and podcast ASR with independent concurrency caps, writes
sidecars, and patches every referencing user's ``edition.json`` atomically.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import auth
import config
import extractor
import news_fetch
import podcast_ingest
import security
import storage

BACKLOG_RETENTION_HOURS = 48.0
HEARTBEAT_INTERVAL_SECONDS = 5.0
_compute_stats = news_fetch._compute_stats


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def _write_worker_status(mode: str = "daemon") -> dict:
    payload = {
        "last_heartbeat_at": storage.now_iso(),
        "pid": os.getpid(),
        "mode": mode,
    }
    try:
        storage.write_worker_status(payload)
    except Exception as exc:  # noqa: BLE001 - heartbeat must never crash the worker
        sys.stderr.write(f"could not write worker status: {exc}\n")
    return payload


def _heartbeat_loop(stop_event: threading.Event, mode: str) -> None:
    while not stop_event.is_set():
        _write_worker_status(mode)
        if stop_event.wait(float(HEARTBEAT_INTERVAL_SECONDS)):
            break


def _make_progress_callback(task_id: str, started_monotonic: float | None = None):
    start = time.monotonic() if started_monotonic is None else started_monotonic

    def progress(stage: str, chunk_idx: int, chunk_total: int) -> None:
        if not task_id:
            return
        try:
            idx = int(chunk_idx)
        except (TypeError, ValueError):
            idx = 0
        try:
            total = int(chunk_total)
        except (TypeError, ValueError):
            total = 1
        record = {
            "stage": str(stage or "working"),
            "chunk_idx": max(0, idx),
            "chunk_total": max(1, total),
            "elapsed_seconds": round(max(0.0, time.monotonic() - start), 2),
            "updated_at": storage.now_iso(),
        }
        try:
            storage.update_live_stage(task_id, **record)
        except Exception as exc:  # noqa: BLE001 - progress is best effort
            sys.stderr.write(f"could not update live stage: {exc}\n")

    return progress


def _task_user_ids(task: dict) -> list[str]:
    raw_payload = task.get("payload")
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    out = []
    seen = set()
    for source in (task.get("user_ids"), payload.get("user_ids")):
        if isinstance(source, list):
            for uid in source:
                uid_s = str(uid)
                if uid_s and uid_s not in seen:
                    seen.add(uid_s)
                    out.append(uid_s)
    return out


def _all_user_ids() -> list[str]:
    root = storage.users_root()
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    return sorted(
        entry.name for entry in entries
        if entry.is_dir() and storage.valid_user_id(entry.name)
    )


def _item_matches(item: dict, sidecar_id: str, canonical_url: str | None, kind: str | None) -> bool:
    sc_raw = item.get("sidecar")
    sc = sc_raw if isinstance(sc_raw, dict) else {}
    if sc.get("id") == sidecar_id or item.get("sidecar_id") == sidecar_id:
        return True
    if canonical_url:
        url = item.get("canonical_url") or item.get("link") or ""
        if url and (storage.canonicalize_url(url) == storage.canonicalize_url(canonical_url)):
            return True
        if kind == "article" and url and storage.article_sidecar_id(url) == sidecar_id:
            return True
    return False


def _item_sidecar_status(item: dict):
    sc_raw = item.get("sidecar")
    if not isinstance(sc_raw, dict):
        return item.get("status")
    return sc_raw.get("status") or item.get("status")


def _edition_urls(edition: dict) -> set[str]:
    urls: set[str] = set()
    containers = []
    sections = edition.get("sections")
    if isinstance(sections, list):
        containers.extend(sections)
    curated = edition.get("curated")
    if isinstance(curated, dict):
        containers.append(curated)
    for container in containers:
        if not isinstance(container, dict):
            continue
        items = container.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            for key in ("canonical_url", "link"):
                raw = item.get(key)
                if isinstance(raw, str) and raw.strip():
                    urls.add(storage.canonicalize_url(raw.strip()))
    return urls


def _pop_reserve_replacement(
    uid: str, section: dict, excluded: set[str], existing_urls: set[str]
) -> bool:
    """Pop the next usable reserve candidate into ``section``."""
    sec_id = str(section.get("id") or "")
    now_ts = time.time()
    chosen = None
    enqueue_info = None
    with storage.locked_json(storage.user_reserve_path(uid), {}) as (reserve, save_reserve):
        bucket = reserve.get(sec_id)
        if not isinstance(bucket, list):
            return False
        mutated = False
        while bucket:
            candidate = bucket.pop(0)
            mutated = True
            if not isinstance(candidate, dict):
                continue
            raw_url = candidate.get("canonical_url") or candidate.get("link") or ""
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue
            key = storage.canonicalize_url(raw_url)
            if key in existing_urls:
                continue
            sid = storage.article_sidecar_id(raw_url)
            sidecar = storage.read_article_sidecar(sid)
            if news_fetch._cache_hit(sid, sidecar, now_ts):
                status = news_fetch._sidecar_status(sidecar)
                if candidate.get("reader") is not False and status in excluded:
                    continue
                news_fetch._attach_article_sidecar(
                    candidate, sid, sidecar, storage.now_iso()
                )
                chosen = candidate
                existing_urls.add(key)
                break
            if candidate.get("reader") is False:
                chosen = candidate
                existing_urls.add(key)
                break
            pending = news_fetch._make_pending_sidecar(sid, raw_url, candidate)
            storage.write_article_sidecar(sid, pending)
            news_fetch._attach_article_sidecar(candidate, sid, pending, storage.now_iso())
            chosen = candidate
            enqueue_info = (sid, raw_url, candidate)
            existing_urls.add(key)
            break
        if mutated:
            reserve[sec_id] = bucket
            save_reserve()
    if chosen is None:
        return False
    section.setdefault("items", []).append(chosen)
    if enqueue_info is not None:
        sid, raw_url, candidate = enqueue_info
        news_fetch._enqueue_article(uid, sid, raw_url, candidate)
    return True


def _patch_editions(
    sidecar_id: str,
    updater,
    candidate_users=None,
    canonical_url: str | None = None,
    kind: str | None = None,
    article_status: str | None = None,
) -> list[str]:
    """Apply ``updater(item)`` to matching items in referencing editions."""
    users: list[str] = []
    seen = set()
    for uid in list(candidate_users or []) + _all_user_ids():
        uid_s = str(uid)
        if uid_s and uid_s not in seen and storage.valid_user_id(uid_s):
            seen.add(uid_s)
            users.append(uid_s)
    patched: list[str] = []
    for uid in users:
        path = storage.user_edition_path(uid)
        if not path.is_file():
            continue
        changed = False
        try:
            user_settings = storage.load_user_settings(uid)
            excluded = (
                news_fetch.excluded_statuses(user_settings)
                if kind == "article"
                else set()
            )
            with storage.locked_json(path, {}) as (edition, save):
                if not isinstance(edition, dict) or not edition:
                    continue
                evicted_count = 0
                existing_urls = _edition_urls(edition) if kind == "article" else set()
                sections_raw = edition.get("sections") or []
                kept_sections = []
                for section in sections_raw:
                    if not isinstance(section, dict):
                        kept_sections.append(section)
                        continue
                    items = section.get("items")
                    if not isinstance(items, list):
                        kept_sections.append(section)
                        continue
                    remaining = []
                    removed_here = 0
                    for item in list(items):
                        if not isinstance(item, dict):
                            remaining.append(item)
                            continue
                        if not _item_matches(item, sidecar_id, canonical_url, kind):
                            remaining.append(item)
                            continue
                        old_status = _item_sidecar_status(item)
                        evict = (
                            kind == "article"
                            and article_status in excluded
                            and old_status == "pending"
                            and item.get("reader") is not False
                        )
                        if evict:
                            changed = True
                            removed_here += 1
                            evicted_count += 1
                            continue
                        if updater(item):
                            changed = True
                        remaining.append(item)
                    if removed_here:
                        section["items"] = remaining
                        if str(section.get("kind") or "news") == "news":
                            for _ in range(removed_here):
                                _pop_reserve_replacement(
                                    uid, section, excluded, existing_urls
                                )
                        if not section.get("items"):
                            continue
                    kept_sections.append(section)
                if kind == "article":
                    edition["sections"] = kept_sections
                curated_raw = edition.get("curated")
                if isinstance(curated_raw, dict):
                    citems = curated_raw.get("items")
                    if isinstance(citems, list):
                        new_cur = []
                        for item in list(citems):
                            if not isinstance(item, dict):
                                new_cur.append(item)
                                continue
                            if not _item_matches(item, sidecar_id, canonical_url, kind):
                                new_cur.append(item)
                                continue
                            old_status = _item_sidecar_status(item)
                            evict = (
                                kind == "article"
                                and article_status in excluded
                                and old_status == "pending"
                                and item.get("reader") is not False
                            )
                            if evict:
                                changed = True
                                evicted_count += 1
                                continue
                            if updater(item):
                                changed = True
                            new_cur.append(item)
                        if len(new_cur) != len(citems):
                            curated_raw["items"] = new_cur
                if changed:
                    prev_stats = edition.get("stats")
                    prev_filtered = 0
                    if isinstance(prev_stats, dict):
                        try:
                            prev_filtered = int(prev_stats.get("articles_filtered") or 0)
                        except (TypeError, ValueError):
                            prev_filtered = 0
                    edition["stats"] = news_fetch._compute_stats(
                        edition.get("sections") or [],
                        edition.get("feed_errors") or [],
                        prev_filtered + evicted_count,
                    )
                    news_fetch._apply_front_layout(
                        edition,
                        settings=user_settings,
                        now_ts=time.time(),
                    )
                    save()
        except Exception as exc:  # noqa: BLE001 - one bad edition must not stop others
            sys.stderr.write(f"could not patch edition for {uid}: {exc}\n")
            continue
        if changed:
            patched.append(uid)
    return patched


# --------------------------------------------------------------------------
# Article extraction
# --------------------------------------------------------------------------


def _pending_article_sidecar(
    sidecar_id: str,
    url: str,
    title: str,
    feed_summary: str,
    last_error: str | None = None,
) -> dict:
    item = {"title": title or "", "summary": feed_summary or ""}
    return news_fetch._make_pending_sidecar(
        sidecar_id, url, item, last_error=last_error
    )


def _patch_article_edition(sidecar_id: str, sidecar: dict, payload: dict, candidate_users) -> None:
    def updater(item: dict) -> bool:
        news_fetch._attach_article_sidecar(
            item, sidecar_id, sidecar, storage.now_iso()
        )
        return True

    canonical_url = payload.get("canonical_url") or payload.get("url")
    article_status = news_fetch._sidecar_status(sidecar)
    _patch_editions(
        sidecar_id, updater, candidate_users=candidate_users,
        canonical_url=str(canonical_url) if canonical_url else None, kind="article",
        article_status=article_status,
    )


def _process_article_task(task: dict) -> dict:
    raw_payload = task.get("payload")
    payload: dict = raw_payload if isinstance(raw_payload, dict) else {}
    url = str(payload.get("url") or payload.get("link") or "")
    sidecar_id = str(payload.get("sidecar_id") or "")
    if not sidecar_id and url:
        sidecar_id = storage.article_sidecar_id(url)
    if not url or not sidecar_id:
        return {"outcome": "permanent", "error": "invalid article_extract payload"}
    feed_summary = str(payload.get("feed_summary") or payload.get("summary") or "")
    title = str(payload.get("title") or "")
    users = _task_user_ids(task)

    if extractor is None:
        return {"outcome": "transient", "error": "extractor unavailable"}

    try:
        result = extractor.extract_article(url, feed_summary)
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        sidecar = _pending_article_sidecar(
            sidecar_id, url, title, feed_summary, last_error=err
        )
        storage.write_article_sidecar(sidecar_id, sidecar)
        _patch_article_edition(sidecar_id, sidecar, payload, users)
        return {"outcome": "transient", "error": err}

    if not isinstance(result, dict):
        err = "extractor returned non-dict"
        sidecar = _pending_article_sidecar(
            sidecar_id, url, title, feed_summary, last_error=err
        )
        storage.write_article_sidecar(sidecar_id, sidecar)
        _patch_article_edition(sidecar_id, sidecar, payload, users)
        return {"outcome": "transient", "error": err}

    prov_raw = result.get("provenance")
    prov = prov_raw if isinstance(prov_raw, dict) else {}
    status = str(prov.get("status") or result.get("status") or "error")
    item = {"title": title, "summary": feed_summary, "author": ""}

    if status in ("ok", "degraded", "paywalled", "blocked"):
        sidecar = news_fetch._normalize_article_sidecar(
            sidecar_id, url, item, result, status
        )
        storage.write_article_sidecar(sidecar_id, sidecar)
        _patch_article_edition(sidecar_id, sidecar, payload, users)
        if status in ("paywalled", "blocked"):
            return {"outcome": "skipped", "error": status}
        return {"outcome": "success"}

    err = str(prov.get("last_error") or result.get("last_error") or f"extractor status {status}")
    sidecar = _pending_article_sidecar(
        sidecar_id, url, title, feed_summary, last_error=err
    )
    storage.write_article_sidecar(sidecar_id, sidecar)
    _patch_article_edition(sidecar_id, sidecar, payload, users)
    return {"outcome": "transient", "error": err}


# --------------------------------------------------------------------------
# Podcast transcription
# --------------------------------------------------------------------------


def _resolve_podcast_audio_path(payload: dict, existing=None) -> Path | None:
    raw_audio = payload.get("audio")
    audio_payload: dict = raw_audio if isinstance(raw_audio, dict) else {}
    existing_audio: dict = {}
    if isinstance(existing, dict):
        raw_existing_audio = existing.get("audio")
        if isinstance(raw_existing_audio, dict):
            existing_audio = raw_existing_audio

    direct_candidates = []
    for key in ("audio_path", "local_path", "local_audio_path", "path"):
        value = payload.get(key)
        if value:
            direct_candidates.append(str(value))
    for value in (
        audio_payload.get("local_path"),
        audio_payload.get("audio_path"),
        audio_payload.get("path"),
    ):
        if value:
            direct_candidates.append(str(value))

    for candidate in direct_candidates:
        path = Path(candidate)
        if path.is_file():
            return path
        if not path.is_absolute():
            joined = security.safe_join_under(config.ABS_LOCAL_MEDIA_DIR, candidate)
            if joined is not None and joined.is_file():
                return joined

    raw_meta = payload.get("episode_meta")
    meta_payload = raw_meta if isinstance(raw_meta, dict) else {}
    relative = (
        payload.get("relative_path")
        or payload.get("remote_path")
        or audio_payload.get("relative_path")
        or existing_audio.get("relative_path")
        or payload.get("audio_relative_path")
        or meta_payload.get("relative_path")
        or meta_payload.get("audio_path")
    )
    if not relative:
        return None
    resolved = podcast_ingest.resolve_local_audio_path(
        str(relative),
        remote_prefix=config.ABS_REMOTE_MEDIA_PREFIX,
        local_mount=config.ABS_LOCAL_MEDIA_DIR,
    )
    if resolved is not None and resolved.is_file():
        return resolved
    return None


def _origin_url(value) -> str:
    if not isinstance(value, str) or not value:
        return ""
    parts = urllib.parse.urlsplit(value)
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def _patch_podcast_edition(
    sidecar_id: str,
    payload: dict,
    sidecar: dict | None = None,
    missing: bool = False,
    status_override: str | None = None,
    candidate_users=None,
) -> None:
    def updater(item: dict) -> bool:
        if sidecar is not None:
            public_url = (
                payload.get("abs_public_url")
                or payload.get("abs_url")
                or _origin_url(item.get("canonical_url"))
            )
            card = podcast_ingest.build_card(
                sidecar, {"abs_public_url": public_url, "abs_url": public_url}
            )
            for key in (
                "id",
                "kind",
                "title",
                "source",
                "published_at",
                "duration_seconds",
                "read_time_minutes",
                "canonical_url",
                "abs",
                "summary",
                "takeaways",
                "highlights",
            ):
                if key in card:
                    item[key] = card[key]
            item["summary"] = card["summary"] or item.get("summary") or ""
            sc = dict(card["sidecar"])
            if status_override:
                sc["status"] = status_override
            item["sidecar"] = sc
        elif missing:
            sc_raw = item.get("sidecar")
            sc = dict(sc_raw) if isinstance(sc_raw, dict) else {}
            sc.update({"type": "podcast", "id": sidecar_id, "status": "missing_audio"})
            item["sidecar"] = sc
        else:
            return False
        return True

    canonical_url = payload.get("canonical_url")
    _patch_editions(
        sidecar_id, updater, candidate_users=candidate_users,
        canonical_url=canonical_url if isinstance(canonical_url, str) else None,
        kind="podcast",
    )


def _payload_abs_value(payload: dict, key: str, default=""):
    for container in (payload, payload.get("episode_meta"), payload.get("abs")):
        if not isinstance(container, dict):
            continue
        value = container.get(key)
        if value not in (None, ""):
            return value
    return default


def _payload_audio_ino(payload: dict) -> str:
    ino = payload.get("audio_ino") or payload.get("ino")
    if ino:
        return str(ino)
    for container in (payload.get("audio"), payload.get("episode_meta")):
        if isinstance(container, dict) and container.get("ino"):
            return str(container.get("ino"))
    return ""


def _process_podcast_http_fallback(
    payload: dict,
    users: list[str],
    old_sidecar_id: str,
    progress_cb=None,
) -> dict | None:
    """Download via Audiobookshelf HTTP, transcribe, and patch editions.

    Returns ``None`` when the fallback is not applicable or the download
    failed so the caller can apply the regular missing-audio handling.
    """
    abs_url = str(
        _payload_abs_value(payload, "abs_url", "")
        or _origin_url(payload.get("canonical_url"))
        or ""
    ).strip()
    library_item_id = str(_payload_abs_value(payload, "library_item_id", "") or "")
    episode_id = str(_payload_abs_value(payload, "episode_id", "") or "")
    audio_ino = _payload_audio_ino(payload)
    if not abs_url or not library_item_id or not audio_ino:
        return None
    user_id = str(payload.get("user_id") or (users[0] if users else "") or "")
    try:
        token = auth.resolve_user_abs_token(user_id) if user_id else None
    except Exception:  # noqa: BLE001
        token = None
    if not token:
        return None
    remote_path = str(
        payload.get("remote_path")
        or payload.get("audio_path")
        or payload.get("relative_path")
        or ""
    )
    tmp_path = podcast_ingest._temp_abs_audio_path(remote_path)
    try:
        try:
            podcast_ingest._download_abs_audio(
                abs_url, token, library_item_id, audio_ino, Path(tmp_path)
            )
        except Exception:  # noqa: BLE001 - degrade to missing audio
            return None
        audio_sha = podcast_ingest._sha256_file(Path(tmp_path))
        content_sidecar_id = storage.podcast_sidecar_id(
            audio_sha, user_id=user_id or None
        )
        temp_stat = Path(tmp_path).stat()
        reported_size = int(
            payload.get("audio_size_reported")
            or podcast_ingest._coerce_number(payload.get("size"))
            or 0
        )
        reported_mtime = payload.get("audio_mtime_reported")
        if reported_mtime is None:
            reported_mtime = payload.get("mtime")
        effective_size = reported_size or int(temp_stat.st_size)
        effective_mtime = (
            float(reported_mtime)
            if reported_mtime is not None
            else float(temp_stat.st_mtime)
        )
        abs_info = podcast_ingest._abs_info_from_meta(payload)
        if not abs_info.get("library_item_id"):
            abs_info["library_item_id"] = library_item_id
        if not abs_info.get("episode_id"):
            abs_info["episode_id"] = episode_id
        relative_path = str(payload.get("relative_path") or remote_path or "")
        sidecar = storage.read_podcast_sidecar(content_sidecar_id)
        audio_update = {
            "relative_path": relative_path,
            "remote_path": remote_path,
            "ino": audio_ino,
            "size_bytes": effective_size,
            "sha256": audio_sha,
            "mtime": effective_mtime,
            "fingerprint": f"{effective_size}:{effective_mtime}",
        }
        if isinstance(sidecar, dict):
            podcast_ingest._update_sidecar_metadata(sidecar, abs_info, audio_update)
        else:
            sidecar = podcast_ingest._make_sidecar(
                content_sidecar_id,
                abs_info,
                relative_path=relative_path,
                size_bytes=effective_size,
                sha256=audio_sha,
                mtime=effective_mtime,
                status="pending",
                remote_path=remote_path,
                ino=audio_ino,
            )
            storage.write_podcast_sidecar(
                content_sidecar_id, sidecar, user_id=user_id or None
            )
        try:
            if progress_cb is not None:
                sidecar = podcast_ingest.transcribe_episode(
                    content_sidecar_id,
                    tmp_path,
                    payload,
                    user_id=user_id or None,
                    progress_cb=progress_cb,
                )
            else:
                sidecar = podcast_ingest.transcribe_episode(
                    content_sidecar_id, tmp_path, payload, user_id=user_id or None
                )
        except Exception as exc:  # noqa: BLE001
            return {"outcome": "transient", "error": f"{type(exc).__name__}: {exc}"}
        transcription = sidecar.get("transcription") if isinstance(sidecar, dict) else {}
        transcription = transcription if isinstance(transcription, dict) else {}
        tstatus = str(transcription.get("status") or "error")

        def _patch_all(**kwargs):
            seen_ids = []
            for sid in (old_sidecar_id, content_sidecar_id):
                if sid and sid not in seen_ids:
                    seen_ids.append(sid)
                    _patch_podcast_edition(
                        sid, payload, candidate_users=users, **kwargs
                    )

        if tstatus == "too_large":
            _patch_all(sidecar=sidecar, status_override="too_large")
            return {"outcome": "permanent", "error": "too_large"}
        if tstatus != "ok":
            err = str(transcription.get("last_error") or f"transcription status {tstatus}")
            _patch_all(sidecar=sidecar, status_override="pending")
            return {"outcome": "transient", "error": err}
        _patch_all(sidecar=sidecar)
        return {"outcome": "success"}
    finally:
        with contextlib.suppress(OSError):
            Path(tmp_path).unlink()


def _process_podcast_task(task: dict) -> dict:
    raw_task_payload = task.get("payload")
    raw_payload: dict = raw_task_payload if isinstance(raw_task_payload, dict) else {}
    episode_meta = raw_payload.get("episode_meta")
    payload: dict = dict(episode_meta) if isinstance(episode_meta, dict) else {}
    payload.update(raw_payload)
    users = _task_user_ids(task)
    sidecar_id = str(payload.get("sidecar_id") or payload.get("episode_key") or "")
    if not sidecar_id:
        raw_audio = payload.get("audio")
        audio_payload = raw_audio if isinstance(raw_audio, dict) else {}
        sha = payload.get("audio_sha256") or audio_payload.get("sha256")
        if sha:
            sidecar_id = storage.podcast_sidecar_id(
                str(sha), user_id=users[0] if users else None
            )
    fallback_possible = bool(
        getattr(config, "ABS_AUDIO_HTTP_FALLBACK", False)
        and _payload_abs_value(payload, "library_item_id", "")
        and _payload_audio_ino(payload)
    )
    if not sidecar_id and not fallback_possible:
        return {"outcome": "permanent", "error": "invalid podcast_transcribe payload"}

    existing = storage.read_podcast_sidecar(sidecar_id) if sidecar_id else None
    audio_path = _resolve_podcast_audio_path(payload, existing)
    progress_cb = _make_progress_callback(str(task.get("id") or ""))
    if audio_path is None or not audio_path.is_file():
        if bool(getattr(config, "ABS_AUDIO_HTTP_FALLBACK", False)):
            fallback_result = _process_podcast_http_fallback(
                payload, users, sidecar_id, progress_cb=progress_cb
            )
            if fallback_result is not None:
                return fallback_result
        if sidecar_id:
            _patch_podcast_edition(
                sidecar_id, payload, missing=True, candidate_users=users
            )
        return {"outcome": "permanent", "error": "missing_file"}

    try:
        sidecar = podcast_ingest.transcribe_episode(
            sidecar_id,
            audio_path,
            payload,
            user_id=users[0] if users else None,
            progress_cb=progress_cb,
        )
    except Exception as exc:
        return {"outcome": "transient", "error": f"{type(exc).__name__}: {exc}"}

    transcription = sidecar.get("transcription") if isinstance(sidecar, dict) else {}
    transcription = transcription if isinstance(transcription, dict) else {}
    tstatus = str(transcription.get("status") or "error")

    if tstatus == "too_large":
        _patch_podcast_edition(
            sidecar_id, payload, sidecar=sidecar, status_override="too_large",
            candidate_users=users,
        )
        return {"outcome": "permanent", "error": "too_large"}

    if tstatus != "ok":
        err = str(transcription.get("last_error") or f"transcription status {tstatus}")
        _patch_podcast_edition(
            sidecar_id, payload, sidecar=sidecar, status_override="pending",
            candidate_users=users,
        )
        return {"outcome": "transient", "error": err}

    # transcribe_episode() already persisted the sidecar (and its index entry).
    _patch_podcast_edition(sidecar_id, payload, sidecar=sidecar, candidate_users=users)
    return {"outcome": "success"}


# --------------------------------------------------------------------------
# Queue pass and background loop
# --------------------------------------------------------------------------


def _mark_article_failed_from_task(task: dict, error: str) -> None:
    raw_task_payload = task.get("payload")
    raw_payload: dict = raw_task_payload if isinstance(raw_task_payload, dict) else {}
    url = str(raw_payload.get("url") or raw_payload.get("link") or "")
    sidecar_id = str(raw_payload.get("sidecar_id") or "")
    if not sidecar_id and url:
        sidecar_id = storage.article_sidecar_id(url)
    if not sidecar_id and not url:
        return
    users = _task_user_ids(task)
    canonical_url = str(raw_payload.get("canonical_url") or url or "")

    def updater(item: dict) -> bool:
        sc_raw = item.get("sidecar")
        sc = dict(sc_raw) if isinstance(sc_raw, dict) else {}
        current = str(sc.get("status") or item.get("status") or "")
        if current in ("ok", "degraded", "paywalled", "blocked"):
            return False
        sc.update(
            {
                "type": "article",
                "status": "error",
                "last_error": str(error or ""),
            }
        )
        if sidecar_id and not sc.get("id"):
            sc["id"] = sidecar_id
        item["sidecar"] = sc
        return True

    _patch_editions(
        sidecar_id,
        updater,
        candidate_users=users,
        canonical_url=canonical_url or None,
        kind="article",
    )


def _mark_podcast_failed_from_task(task: dict, error: str) -> None:
    raw_task_payload = task.get("payload")
    raw_payload: dict = raw_task_payload if isinstance(raw_task_payload, dict) else {}
    episode_meta = raw_payload.get("episode_meta")
    payload: dict = dict(episode_meta) if isinstance(episode_meta, dict) else {}
    payload.update(raw_payload)
    users = _task_user_ids(task)
    sidecar_id = str(payload.get("sidecar_id") or payload.get("episode_key") or "")
    if not sidecar_id:
        raw_audio = payload.get("audio")
        audio_payload = raw_audio if isinstance(raw_audio, dict) else {}
        sha = payload.get("audio_sha256") or audio_payload.get("sha256")
        if sha:
            sidecar_id = storage.podcast_sidecar_id(
                str(sha), user_id=users[0] if users else None
            )
    canonical_url = payload.get("canonical_url")
    if not sidecar_id and not isinstance(canonical_url, str):
        return

    def updater(item: dict) -> bool:
        sc_raw = item.get("sidecar")
        sc = dict(sc_raw) if isinstance(sc_raw, dict) else {}
        current = str(sc.get("status") or item.get("status") or "")
        if current in ("missing_audio", "too_large"):
            return False
        if sc.get("status") == "failed":
            return False
        sc["type"] = "podcast"
        if sidecar_id:
            sc.setdefault("id", sidecar_id)
        sc["status"] = "failed"
        if error:
            sc["last_error"] = str(error)
        item["sidecar"] = sc
        return True

    _patch_editions(
        sidecar_id,
        updater,
        candidate_users=users,
        canonical_url=canonical_url if isinstance(canonical_url, str) else None,
        kind="podcast",
    )


def _execute_claimed(task: dict, now=None) -> dict:
    task_id = str(task.get("id") or "")
    task_type = task.get("type")
    started = time.monotonic()
    if task_id:
        initial_stage = (
            "transcribing" if task_type == "podcast_transcribe" else "extracting"
        )
        try:
            storage.update_live_stage(
                task_id,
                stage=initial_stage,
                chunk_idx=0,
                chunk_total=1,
                elapsed_seconds=0.0,
                started_at=storage.now_iso(),
                updated_at=storage.now_iso(),
            )
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"could not initialize live stage: {exc}\n")
    try:
        if task_type == "article_extract":
            return _process_article_task(task)
        if task_type == "podcast_transcribe":
            return _process_podcast_task(task)
        return {"outcome": "permanent", "error": f"unknown task type: {task_type}"}
    except Exception as exc:
        return {"outcome": "transient", "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if task_id:
            try:
                storage.clear_live_stage(task_id)
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"could not clear live stage: {exc}\n")
        _ = started


def _commit_task_result(task: dict, result: dict, summary: dict) -> None:
    task_type = str(task.get("type") or "")
    if task_type not in summary:
        task_type = "article_extract"
    outcome = result.get("outcome")
    summary["processed"] += 1
    summary[task_type]["claimed"] = summary[task_type].get("claimed", 0) + 1
    if outcome == "success":
        storage.complete_task(task["id"])
        summary["completed"] += 1
        summary[task_type]["completed"] += 1
    elif outcome == "skipped":
        err = str(result.get("error") or "skipped")
        storage.skip_task(task["id"], error=err)
        summary["skipped"] += 1
        summary[task_type]["skipped"] += 1
    elif outcome == "permanent":
        err = str(result.get("error") or "permanent failure")
        failed_task = storage.fail_task(task["id"], permanent=True, error=err)
        if (
            task_type == "podcast_transcribe"
            and failed_task
            and failed_task.get("status") == "failed"
        ):
            _mark_podcast_failed_from_task(task, err)
        summary["failed"] += 1
        summary["permanent_failed"] += 1
        summary[task_type]["failed"] += 1
        summary["errors"].append(err)
    else:
        err = str(result.get("error") or "transient failure")
        failed_task = storage.fail_task(task["id"], error=err)
        if (
            task_type == "podcast_transcribe"
            and failed_task
            and failed_task.get("status") == "failed"
        ):
            _mark_podcast_failed_from_task(task, err)
        summary["failed"] += 1
        summary["retried"] += 1
        summary[task_type]["failed"] += 1
        summary["errors"].append(err)


def run_once(now=None) -> dict:
    """Claim and process all currently-due tasks once."""
    summary = {
        "claimed": 0,
        "processed": 0,
        "completed": 0,
        "failed": 0,
        "retried": 0,
        "permanent_failed": 0,
        "skipped": 0,
        "article_extract": {"claimed": 0, "completed": 0, "failed": 0, "skipped": 0},
        "podcast_transcribe": {"claimed": 0, "completed": 0, "failed": 0, "skipped": 0},
        "errors": [],
    }
    try:
        storage.reclassify_legacy_skipped_tasks()
    except Exception as exc:
        summary["errors"].append(str(exc))
    try:
        storage.prune_backlog(max_age_hours=BACKLOG_RETENTION_HOURS)
    except Exception as exc:
        summary["errors"].append(str(exc))
    stale_failed: list[dict] = []
    try:
        claimed = storage.claim_due_tasks(
            limit=None, now=now, stale_failed=stale_failed
        )
    except Exception as exc:
        summary["errors"].append(str(exc))
        return summary
    for task in stale_failed:
        err = str(task.get("last_error") or "stale claim recovery")
        try:
            if task.get("type") == "podcast_transcribe":
                _mark_podcast_failed_from_task(task, err)
            elif task.get("type") == "article_extract":
                _mark_article_failed_from_task(task, err)
        except Exception as exc:  # noqa: BLE001 - recovery must not stop queue work
            summary["errors"].append(str(exc))
    if not claimed:
        return summary
    summary["claimed"] = len(claimed)

    groups: dict[str, list[dict]] = {
        "article_extract": [],
        "podcast_transcribe": [],
    }
    unknown = []
    for task in claimed:
        task_type = str(task.get("type") or "")
        if task_type in groups:
            groups[task_type].append(task)
        else:
            unknown.append(task)

    for task in unknown:
        err = f"unknown task type: {task.get('type')}"
        storage.fail_task(task["id"], permanent=True, error=err)
        summary["processed"] += 1
        summary["failed"] += 1
        summary["permanent_failed"] += 1
        summary["errors"].append(err)

    article_tasks = groups["article_extract"]
    podcast_tasks = groups["podcast_transcribe"]
    executors = []
    future_map: dict = {}
    try:
        if article_tasks:
            ex_article = ThreadPoolExecutor(
                max_workers=max(
                    1, min(int(config.WORKER_EXTRACT_CONCURRENCY or 1), len(article_tasks))
                )
            )
            executors.append(ex_article)
            for task in article_tasks:
                future_map[ex_article.submit(_execute_claimed, task, now)] = task
        if podcast_tasks:
            ex_podcast = ThreadPoolExecutor(
                max_workers=max(
                    1, min(int(config.WORKER_ASR_CONCURRENCY or 1), len(podcast_tasks))
                )
            )
            executors.append(ex_podcast)
            for task in podcast_tasks:
                future_map[ex_podcast.submit(_execute_claimed, task, now)] = task
        for fut in as_completed(future_map):
            task = future_map[fut]
            try:
                result = fut.result()
            except Exception as exc:  # noqa: BLE001
                result = {
                    "outcome": "transient",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            _commit_task_result(task, result, summary)
    finally:
        for executor in executors:
            executor.shutdown(wait=True)
    return summary


def start_background(stop_event=None) -> threading.Thread:
    """Start the daemon polling loop and return its thread.

    Pass a ``threading.Event`` as ``stop_event`` to stop it cleanly (also
    exposed as ``thread.stop_event``).
    """
    stop = stop_event if stop_event is not None else threading.Event()
    _write_worker_status("daemon")
    heartbeat = threading.Thread(
        target=_heartbeat_loop,
        args=(stop, "daemon"),
        name="marrow-worker-heartbeat",
        daemon=True,
    )
    heartbeat.start()

    def loop():
        try:
            while not stop.is_set():
                try:
                    run_once()
                except Exception as exc:
                    try:
                        sys.stderr.write(f"backlog worker error: {exc}\n")
                    except Exception:
                        _ = exc
                try:
                    interval = max(0.01, float(config.WORKER_POLL_SECONDS))
                except (TypeError, ValueError):
                    interval = 15.0
                stop.wait(interval)
        finally:
            # Ensure the heartbeat writer has finished before the worker
            # thread is considered stopped (clean shutdown / temp-dir tests).
            heartbeat.join(timeout=1.0)
            _write_worker_status("stopped")

    thread = threading.Thread(target=loop, name="marrow-backlog-worker", daemon=True)
    thread.stop_event = stop  # type: ignore[attr-defined]
    thread.heartbeat_thread = heartbeat  # type: ignore[attr-defined]
    thread.start()
    return thread


def main(argv=None) -> int:
    argv = [] if argv is None else list(argv)
    parser = argparse.ArgumentParser(description="DailyMarrow+ backlog worker")
    parser.add_argument("--loop", action="store_true", help="poll continuously")
    args = parser.parse_args(argv)
    if args.loop:
        stop = threading.Event()
        _write_worker_status("cli")
        heartbeat = threading.Thread(
            target=_heartbeat_loop,
            args=(stop, "cli"),
            name="marrow-worker-heartbeat-cli",
            daemon=True,
        )
        heartbeat.start()
        try:
            while True:
                run_once()
                time.sleep(max(0.05, float(config.WORKER_POLL_SECONDS)))
        except KeyboardInterrupt:
            stop.set()
            heartbeat.join(timeout=1.0)
            return 0
    _write_worker_status("cli")
    result = run_once()
    _write_worker_status("cli")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
