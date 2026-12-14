#!/usr/bin/env python3
"""Background worker for deferred article extraction and podcast transcription.

Claims due tasks from ``queue/backlog.json`` (see ``storage.py``), processes
article extraction and podcast ASR with independent concurrency caps, writes
sidecars, and patches every referencing user's ``edition.json`` atomically.
Pure Python stdlib; ``extractor`` and ``asr_client`` are imported lazily at
call time so failures in either module degrade cleanly.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import config
import storage

_EDITION_PATCH_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def _module(name: str):
    try:
        return importlib.import_module(name)
    except Exception as exc:
        raise RuntimeError(f"{name} unavailable: {exc}") from exc


def _sidecar_prov(sidecar) -> dict:
    if not isinstance(sidecar, dict):
        return {}
    prov = sidecar.get("provenance")
    return prov if isinstance(prov, dict) else {}


def _article_status(sidecar) -> str:
    prov = _sidecar_prov(sidecar)
    if isinstance(sidecar, dict):
        return str(prov.get("status") or sidecar.get("status") or "pending")
    return "pending"


def _make_excerpt(text: str, summary: str = "", limit: int = 350) -> str:
    import re

    value = re.sub(r"\s+", " ", text or "").strip()
    if not value:
        value = re.sub(r"\s+", " ", summary or "").strip()
    if len(value) > limit:
        cut = value[:limit]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        value = cut.rstrip(" .,;:\u2013\u2014-") + "\u2026"
    return value


def _read_time(word_count, fallback_text: str = "") -> int:
    try:
        wc = int(word_count or 0)
    except (TypeError, ValueError):
        wc = 0
    if wc <= 0:
        wc = len(str(fallback_text or "").split())
    if wc <= 0:
        return 1
    return max(1, round(wc / 220.0))


def _task_user_ids(task: dict) -> list[str]:
    payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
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


def _patch_editions(
    sidecar_id: str,
    updater,
    candidate_users=None,
    canonical_url: str | None = None,
    kind: str | None = None,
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
        with _EDITION_PATCH_LOCK:
            edition = storage.load_user_edition(uid)
            if not isinstance(edition, dict):
                continue
            changed = False
            for section in edition.get("sections") or []:
                if not isinstance(section, dict):
                    continue
                for item in section.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    if _item_matches(item, sidecar_id, canonical_url, kind) and updater(item):
                        changed = True
            curated_raw = edition.get("curated")
            if isinstance(curated_raw, dict):
                for item in curated_raw.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    if _item_matches(item, sidecar_id, canonical_url, kind) and updater(item):
                        changed = True
            if changed:
                _recompute_stats(edition)
                storage.save_user_edition(uid, edition)
                patched.append(uid)
    return patched


def _recompute_stats(edition: dict) -> None:
    stats_raw = edition.get("stats")
    stats = dict(stats_raw) if isinstance(stats_raw, dict) else {}
    articles_total = articles_ok = articles_degraded = articles_pending = 0
    podcasts_total = podcasts_transcribed = podcasts_pending = 0
    have_podcast_section = False
    for section in edition.get("sections") or []:
        if not isinstance(section, dict):
            continue
        is_podcast = section.get("kind") == "podcasts" or section.get("id") == "podcasts"
        if is_podcast:
            have_podcast_section = True
        for item in section.get("items") or []:
            if not isinstance(item, dict):
                continue
            sc_raw = item.get("sidecar")
            sc = sc_raw if isinstance(sc_raw, dict) else {}
            status = str(sc.get("status") or item.get("status") or "pending")
            if is_podcast or item.get("kind") == "podcast":
                podcasts_total += 1
                if status == "ok":
                    podcasts_transcribed += 1
                elif status in ("pending", "error", "missing_audio", "too_large"):
                    podcasts_pending += 1
            else:
                articles_total += 1
                if status == "ok":
                    articles_ok += 1
                elif status in ("degraded", "paywalled", "blocked"):
                    articles_degraded += 1
                elif status in ("pending", "error"):
                    articles_pending += 1
    stats.update({
        "articles_total": articles_total,
        "articles_fulltext_ok": articles_ok,
        "articles_full_text_ok": articles_ok,
        "articles_degraded": articles_degraded,
        "articles_pending": articles_pending,
        "feeds_failed": int(
            stats.get("feeds_failed")
            if stats.get("feeds_failed") is not None
            else len(edition.get("feed_errors") or [])
        ),
    })
    if have_podcast_section or podcasts_total:
        stats.update({
            "podcasts_total": podcasts_total,
            "podcasts_transcribed": podcasts_transcribed,
            "podcasts_pending": podcasts_pending,
        })
    else:
        stats.setdefault("podcasts_total", 0)
        stats.setdefault("podcasts_transcribed", 0)
        stats.setdefault("podcasts_pending", 0)
    edition["stats"] = stats


# --------------------------------------------------------------------------
# Article extraction
# --------------------------------------------------------------------------


def _normalize_article_sidecar(sidecar_id: str, url: str, result: dict, feed_summary: str, title: str) -> dict:
    res = dict(result) if isinstance(result, dict) else {}
    prov_raw = res.get("provenance")
    prov = dict(prov_raw) if isinstance(prov_raw, dict) else {}
    status = str(prov.get("status") or res.get("status") or "error")
    body_text = str(res.get("body_text") or "")
    try:
        word_count = int(prov.get("word_count") or 0)
    except (TypeError, ValueError):
        word_count = 0
    if word_count <= 0:
        word_count = len(body_text.split())
    try:
        char_count = int(prov.get("char_count") or len(body_text))
    except (TypeError, ValueError):
        char_count = len(body_text)
    canonical = storage.canonicalize_url(url)
    prov.update({
        "status": status,
        "extractor": str(prov.get("extractor") or res.get("extractor") or "unknown"),
        "fallback_chain_tried": list(prov.get("fallback_chain_tried") or []),
        "http_status": prov.get("http_status"),
        "content_type": prov.get("content_type") or "",
        "fetched_at": prov.get("fetched_at") or res.get("extracted_at") or storage.now_iso(),
        "word_count": word_count,
        "char_count": char_count,
        "paywall_detected": bool(prov.get("paywall_detected", status == "paywalled")),
        "robots_allowed": bool(prov.get("robots_allowed", status != "blocked")),
        "attempts": int(prov.get("attempts") or 1),
        "next_retry_at": prov.get("next_retry_at"),
        "last_error": prov.get("last_error"),
    })
    res["schema_version"] = int(res.get("schema_version") or 1)
    res["id"] = sidecar_id
    res["canonical_url"] = res.get("canonical_url") or canonical
    res["final_url"] = res.get("final_url") or res.get("canonical_url") or canonical
    res["title"] = res.get("title") or title or ""
    res.setdefault("byline", "")
    res["feed_summary"] = res.get("feed_summary") or feed_summary or ""
    res["body_text"] = body_text
    res.setdefault("body_html", "")
    res["provenance"] = prov
    return res


def _pending_article_sidecar(
    sidecar_id: str,
    url: str,
    title: str,
    feed_summary: str,
    last_error: str | None = None,
    existing=None,
) -> dict:
    if isinstance(existing, dict):
        sidecar = dict(existing)
        prov_raw = sidecar.get("provenance")
        prov = dict(prov_raw) if isinstance(prov_raw, dict) else {}
    else:
        canonical = storage.canonicalize_url(url)
        sidecar = {
            "schema_version": 1,
            "id": sidecar_id,
            "canonical_url": canonical,
            "final_url": canonical,
            "title": title or "",
            "byline": "",
            "feed_summary": feed_summary or "",
            "body_text": "",
            "body_html": "",
        }
        prov = {}
    canonical = sidecar.get("canonical_url") or storage.canonicalize_url(url)
    sidecar.update({
        "schema_version": int(sidecar.get("schema_version") or 1),
        "id": sidecar_id,
        "canonical_url": canonical,
        "final_url": sidecar.get("final_url") or canonical,
        "title": sidecar.get("title") or title or "",
        "feed_summary": sidecar.get("feed_summary") or feed_summary or "",
        "body_text": sidecar.get("body_text") or "",
        "body_html": sidecar.get("body_html") or "",
    })
    prov.update({
        "status": "pending",
        "extractor": prov.get("extractor") or "pending",
        "fallback_chain_tried": list(prov.get("fallback_chain_tried") or []),
        "http_status": prov.get("http_status"),
        "content_type": prov.get("content_type") or "",
        "fetched_at": prov.get("fetched_at") or storage.now_iso(),
        "word_count": int(prov.get("word_count") or 0),
        "char_count": int(prov.get("char_count") or 0),
        "paywall_detected": bool(prov.get("paywall_detected", False)),
        "robots_allowed": bool(prov.get("robots_allowed", True)),
        "attempts": int(prov.get("attempts") or 0),
        "next_retry_at": None,
        "last_error": last_error if last_error is not None else prov.get("last_error"),
    })
    sidecar["provenance"] = prov
    return sidecar


def _patch_article_edition(sidecar_id: str, sidecar: dict, payload: dict, candidate_users) -> None:
    prov = _sidecar_prov(sidecar)
    status = _article_status(sidecar)
    extractor_name = str(prov.get("extractor") or "")
    extracted_at = prov.get("fetched_at") or prov.get("extracted_at") or storage.now_iso()
    try:
        word_count = int(prov.get("word_count") or 0)
    except (TypeError, ValueError):
        word_count = 0
    body_text = str(sidecar.get("body_text") or "")
    if word_count <= 0:
        word_count = len(body_text.split())

    def updater(item: dict) -> bool:
        item["sidecar"] = {
            "type": "article",
            "id": sidecar_id,
            "status": status,
            "extractor": extractor_name,
            "extracted_at": extracted_at,
            "word_count": word_count,
        }
        item["excerpt"] = _make_excerpt(
            body_text, item.get("summary") or sidecar.get("feed_summary") or ""
        )
        item["read_time_minutes"] = _read_time(
            word_count, body_text or item.get("summary") or ""
        )
        return True

    canonical_url = payload.get("canonical_url") or payload.get("url")
    _patch_editions(
        sidecar_id, updater, candidate_users=candidate_users,
        canonical_url=canonical_url, kind="article",
    )


def _process_article_task(task: dict) -> dict:
    payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
    url = str(payload.get("url") or payload.get("link") or "")
    sidecar_id = str(payload.get("sidecar_id") or "")
    if not sidecar_id and url:
        sidecar_id = storage.article_sidecar_id(url)
    if not url or not sidecar_id:
        return {"outcome": "permanent", "error": "invalid article_extract payload"}
    feed_summary = str(payload.get("feed_summary") or payload.get("summary") or "")
    title = str(payload.get("title") or "")
    users = _task_user_ids(task)

    try:
        extractor_mod = _module("extractor")
        extract_fn = extractor_mod.extract_article
    except Exception as exc:
        return {"outcome": "transient", "error": str(exc)}

    try:
        result = extract_fn(url, feed_summary)
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        existing = storage.read_article_sidecar(sidecar_id)
        sidecar = _pending_article_sidecar(
            sidecar_id, url, title, feed_summary, last_error=err, existing=existing
        )
        storage.write_article_sidecar(sidecar_id, sidecar)
        _patch_article_edition(sidecar_id, sidecar, payload, users)
        return {"outcome": "transient", "error": err}

    if not isinstance(result, dict):
        err = "extractor returned non-dict"
        existing = storage.read_article_sidecar(sidecar_id)
        sidecar = _pending_article_sidecar(
            sidecar_id, url, title, feed_summary, last_error=err, existing=existing
        )
        storage.write_article_sidecar(sidecar_id, sidecar)
        _patch_article_edition(sidecar_id, sidecar, payload, users)
        return {"outcome": "transient", "error": err}

    prov_raw = result.get("provenance")
    prov = prov_raw if isinstance(prov_raw, dict) else {}
    status = str(prov.get("status") or result.get("status") or "error")

    if status in ("ok", "degraded"):
        sidecar = _normalize_article_sidecar(sidecar_id, url, result, feed_summary, title)
        storage.write_article_sidecar(sidecar_id, sidecar)
        _patch_article_edition(sidecar_id, sidecar, payload, users)
        return {"outcome": "success"}

    if status in ("paywalled", "blocked"):
        sidecar = _normalize_article_sidecar(sidecar_id, url, result, feed_summary, title)
        storage.write_article_sidecar(sidecar_id, sidecar)
        _patch_article_edition(sidecar_id, sidecar, payload, users)
        return {"outcome": "permanent", "error": status}

    err = str(prov.get("last_error") or result.get("last_error") or f"extractor status {status}")
    existing = storage.read_article_sidecar(sidecar_id)
    sidecar = _pending_article_sidecar(
        sidecar_id, url, title, feed_summary, last_error=err, existing=existing
    )
    storage.write_article_sidecar(sidecar_id, sidecar)
    _patch_article_edition(sidecar_id, sidecar, payload, users)
    return {"outcome": "transient", "error": err}


# --------------------------------------------------------------------------
# Podcast transcription
# --------------------------------------------------------------------------


def _resolve_podcast_audio_path(payload: dict, existing=None) -> Path | None:
    audio_payload = payload.get("audio") if isinstance(payload.get("audio"), dict) else {}
    existing_audio = {}
    if isinstance(existing, dict) and isinstance(existing.get("audio"), dict):
        existing_audio = existing["audio"]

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
            joined = Path(config.ABS_LOCAL_MEDIA_DIR) / path
            if joined.is_file():
                return joined

    meta_payload = payload.get("episode_meta") if isinstance(payload.get("episode_meta"), dict) else {}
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
    relative_s = str(relative)

    with contextlib.suppress(Exception):
        import podcast_ingest
        resolver = getattr(podcast_ingest, "resolve_local_audio_path", None)
        if callable(resolver):
            try:
                resolved = resolver(
                    relative_s,
                    remote_prefix=config.ABS_REMOTE_MEDIA_PREFIX,
                    local_mount=config.ABS_LOCAL_MEDIA_DIR,
                )
            except TypeError:
                try:
                    resolved = resolver(relative_s)
                except Exception:
                    resolved = None
            except Exception:
                resolved = None
            if resolved:
                resolved_path = Path(resolved)
                if resolved_path.is_file():
                    return resolved_path

    rel = relative_s
    prefix = str(config.ABS_REMOTE_MEDIA_PREFIX).rstrip("/") + "/"
    if rel.startswith(prefix):
        rel = rel[len(prefix):]
    elif rel.startswith(str(config.ABS_REMOTE_MEDIA_PREFIX)):
        rel = rel[len(str(config.ABS_REMOTE_MEDIA_PREFIX)):].lstrip("/")
    root = Path(config.ABS_LOCAL_MEDIA_DIR)
    candidate = (root / rel.lstrip("/"))
    try:
        resolved_root = root.resolve()
        resolved_candidate = candidate.resolve()
        if resolved_candidate != resolved_root and resolved_root not in resolved_candidate.parents:
            return None
    except OSError:
        return None
    if candidate.is_file():
        return candidate
    return None


def _fallback_digest(segments, full_text: str, meta: dict) -> dict:
    text = str(full_text or "").strip()
    if not text and isinstance(segments, list):
        text = " ".join(
            str(seg.get("text") or "") for seg in segments if isinstance(seg, dict)
        ).strip()
    summary = _make_excerpt(text, "", limit=400)
    highlights = []
    segs = [s for s in (segments or []) if isinstance(s, dict) and s.get("text")]
    if segs:
        idxs = sorted({0, len(segs) // 2, len(segs) - 1})
        for idx in idxs[:3]:
            seg = segs[idx]
            try:
                start = float(seg.get("start", 0) or 0)
            except (TypeError, ValueError):
                start = 0.0
            try:
                end = float(seg.get("end", start) or start)
            except (TypeError, ValueError):
                end = start
            label = f"{int(start // 60):02d}:{int(start % 60):02d}"
            text_seg = str(seg.get("text") or "")
            highlights.append({
                "start_sec": start,
                "end_sec": end,
                "title": f"Excerpt at {label}",
                "summary": text_seg[:200],
                "quote": text_seg[:200],
            })
    return {
        "status": "degraded",
        "model": "extractive_fallback",
        "generated_at": storage.now_iso(),
        "executive_summary": summary,
        "takeaways": [],
        "highlights": highlights,
    }


def _normalize_podcast_sidecar(
    existing,
    sidecar_id: str,
    payload: dict,
    audio_path: Path | None,
    transcription: dict,
    digest: dict,
) -> dict:
    sidecar = dict(existing) if isinstance(existing, dict) else {}
    sidecar["schema_version"] = int(sidecar.get("schema_version") or 1)
    sidecar["id"] = sidecar_id

    abs_raw = sidecar.get("abs")
    abs_info = dict(abs_raw) if isinstance(abs_raw, dict) else {}
    payload_abs = payload.get("abs")
    if isinstance(payload_abs, dict):
        abs_info.update(payload_abs)
    for key in (
        "library_id", "library_item_id", "episode_id", "show_title",
        "episode_title", "published_at", "duration_seconds", "description",
    ):
        if payload.get(key) is not None:
            abs_info[key] = payload[key]
    if not abs_info.get("episode_title") and payload.get("title"):
        abs_info["episode_title"] = payload["title"]
    if not abs_info.get("show_title") and payload.get("source"):
        abs_info["show_title"] = payload["source"]
    if not abs_info.get("duration_seconds") and payload.get("duration") is not None:
        abs_info["duration_seconds"] = payload["duration"]
    sidecar["abs"] = abs_info

    audio_raw = sidecar.get("audio")
    audio_info = dict(audio_raw) if isinstance(audio_raw, dict) else {}
    payload_audio = payload.get("audio")
    if isinstance(payload_audio, dict):
        audio_info.update(payload_audio)
    relative = (
        payload.get("relative_path") or payload.get("remote_path")
        or audio_info.get("relative_path")
    )
    if relative:
        audio_info["relative_path"] = relative
    if audio_path is not None:
        with contextlib.suppress(OSError):
            audio_info["size_bytes"] = Path(audio_path).stat().st_size
    sha = payload.get("audio_sha256") or payload.get("sha256") or audio_info.get("sha256")
    if sha:
        audio_info["sha256"] = sha
    sidecar["audio"] = audio_info

    transcription_raw = sidecar.get("transcription")
    tr = dict(transcription_raw) if isinstance(transcription_raw, dict) else {}
    tr.update({
        "status": transcription.get("status") or "ok",
        "model": transcription.get("model") or config.ASR_MODEL or tr.get("model") or "",
        "language": transcription.get("language") or tr.get("language") or "",
        "transcribed_at": storage.now_iso(),
        "attempts": int(transcription.get("attempts") or 1),
        "last_error": transcription.get("last_error"),
        "full_text": str(transcription.get("full_text") or ""),
        "segments": list(transcription.get("segments") or []),
    })
    if transcription.get("timestamps_estimated") is not None:
        tr["timestamps_estimated"] = bool(transcription.get("timestamps_estimated"))
    sidecar["transcription"] = tr

    dg_raw = digest if isinstance(digest, dict) else {}
    sidecar["digest"] = {
        "status": dg_raw.get("status") or "ok",
        "model": dg_raw.get("model") or "",
        "generated_at": dg_raw.get("generated_at") or storage.now_iso(),
        "executive_summary": dg_raw.get("executive_summary") or "",
        "takeaways": list(dg_raw.get("takeaways") or []),
        "highlights": list(dg_raw.get("highlights") or []),
    }
    return sidecar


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
            tr_raw = sidecar.get("transcription")
            tr = tr_raw if isinstance(tr_raw, dict) else {}
            dg_raw = sidecar.get("digest")
            dg = dg_raw if isinstance(dg_raw, dict) else {}
            status = status_override or "ok"
            item["sidecar"] = {
                "type": "podcast",
                "id": sidecar_id,
                "status": status,
                "asr_model": tr.get("model") or "",
                "summary_status": dg.get("status") or "ok",
                "transcribed_at": tr.get("transcribed_at") or storage.now_iso(),
                "segment_count": len(tr.get("segments") or []),
            }
            item["summary"] = dg.get("executive_summary") or item.get("summary") or ""
            item["takeaways"] = list(dg.get("takeaways") or [])
            item["highlights"] = list(dg.get("highlights") or [])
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


def _process_podcast_task(task: dict) -> dict:
    raw_payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
    episode_meta = raw_payload.get("episode_meta")
    payload = dict(episode_meta) if isinstance(episode_meta, dict) else {}
    payload.update(raw_payload)
    users = _task_user_ids(task)
    sidecar_id = str(payload.get("sidecar_id") or payload.get("episode_key") or "")
    if not sidecar_id:
        audio_payload = payload.get("audio") if isinstance(payload.get("audio"), dict) else {}
        sha = payload.get("audio_sha256") or audio_payload.get("sha256")
        if sha:
            sidecar_id = storage.podcast_sidecar_id(
                str(sha), user_id=users[0] if users else None
            )
    if not sidecar_id:
        return {"outcome": "permanent", "error": "invalid podcast_transcribe payload"}

    existing = storage.read_podcast_sidecar(sidecar_id)
    audio_path = _resolve_podcast_audio_path(payload, existing)
    if audio_path is None or not Path(audio_path).is_file():
        _patch_podcast_edition(
            sidecar_id, payload, missing=True, candidate_users=users
        )
        return {"outcome": "permanent", "error": "missing_file"}

    try:
        asr_mod = _module("asr_client")
        transcribe = asr_mod.transcribe_audio
        summarize = asr_mod.summarize_transcript
    except Exception as exc:
        return {"outcome": "transient", "error": str(exc)}

    duration = (
        payload.get("duration_seconds")
        or (payload.get("abs") or {}).get("duration_seconds")
        if isinstance(payload.get("abs"), dict)
        else payload.get("duration_seconds")
    )
    if duration is None and isinstance(existing, dict):
        abs_raw = existing.get("abs")
        if isinstance(abs_raw, dict):
            duration = abs_raw.get("duration_seconds")

    try:
        if duration is not None:
            try:
                transcription = transcribe(str(audio_path), duration_seconds=duration)
            except TypeError:
                transcription = transcribe(str(audio_path))
        else:
            transcription = transcribe(str(audio_path))
    except Exception as exc:
        return {"outcome": "transient", "error": f"{type(exc).__name__}: {exc}"}

    if not isinstance(transcription, dict):
        return {"outcome": "transient", "error": "transcribe_audio returned non-dict"}
    tstatus = str(transcription.get("status") or "ok")
    if tstatus == "too_large":
        digest = {
            "status": "degraded",
            "model": "extractive_fallback",
            "generated_at": storage.now_iso(),
            "executive_summary": str(payload.get("description") or ""),
            "takeaways": [],
            "highlights": [],
        }
        sidecar = _normalize_podcast_sidecar(
            existing, sidecar_id, payload, audio_path, transcription, digest
        )
        storage.write_podcast_sidecar(sidecar_id, sidecar)
        _patch_podcast_edition(
            sidecar_id, payload, sidecar=sidecar, status_override="too_large",
            candidate_users=users,
        )
        return {"outcome": "permanent", "error": "too_large"}
    if tstatus != "ok":
        err = str(transcription.get("last_error") or f"transcription status {tstatus}")
        return {"outcome": "transient", "error": err}

    segments = transcription.get("segments") or []
    full_text = str(transcription.get("full_text") or "")
    meta = {
        "duration_seconds": duration,
        "title": payload.get("title") or payload.get("episode_title") or "",
        "episode_title": payload.get("episode_title") or payload.get("title") or "",
        "show_title": payload.get("show_title") or payload.get("source") or "",
        "description": payload.get("description") or "",
        "abs": payload.get("abs") if isinstance(payload.get("abs"), dict) else {},
    }
    try:
        digest = summarize(segments, meta)
        if not isinstance(digest, dict):
            digest = _fallback_digest(segments, full_text, meta)
    except Exception:
        digest = _fallback_digest(segments, full_text, meta)

    sidecar = _normalize_podcast_sidecar(
        existing, sidecar_id, payload, audio_path, transcription, digest
    )
    storage.write_podcast_sidecar(sidecar_id, sidecar)
    _patch_podcast_edition(sidecar_id, payload, sidecar=sidecar, candidate_users=users)
    return {"outcome": "success"}


# --------------------------------------------------------------------------
# Queue pass and background loop
# --------------------------------------------------------------------------


def _execute_claimed(task: dict, now=None) -> dict:
    try:
        task_type = task.get("type")
        if task_type == "article_extract":
            return _process_article_task(task)
        if task_type == "podcast_transcribe":
            return _process_podcast_task(task)
        return {"outcome": "permanent", "error": f"unknown task type: {task_type}"}
    except Exception as exc:
        return {"outcome": "transient", "error": f"{type(exc).__name__}: {exc}"}


def _run_group(task_type: str, tasks: list[dict], concurrency: int, now=None):
    if not tasks:
        return []
    max_workers = max(1, min(int(concurrency or 1), len(tasks)))
    outcomes = []
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(_execute_claimed, task, now): task for task in tasks}
        for fut in as_completed(futs):
            task = futs[fut]
            try:
                result = fut.result()
            except Exception as exc:
                result = {"outcome": "transient", "error": f"{type(exc).__name__}: {exc}"}
            outcomes.append((task, result))
    return outcomes


def run_once(now=None) -> dict:
    """Claim and process all currently-due tasks once."""
    summary = {
        "claimed": 0,
        "processed": 0,
        "completed": 0,
        "failed": 0,
        "retried": 0,
        "permanent_failed": 0,
        "article_extract": {"claimed": 0, "completed": 0, "failed": 0},
        "podcast_transcribe": {"claimed": 0, "completed": 0, "failed": 0},
        "errors": [],
    }
    try:
        try:
            size = int(storage.queue_size())
        except Exception:
            size = 1
        limit = max(1, size)
        claimed = storage.claim_due_tasks(limit=limit, now=now)
    except Exception as exc:
        summary["errors"].append(str(exc))
        return summary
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

    article_outcomes = _run_group(
        "article_extract", groups["article_extract"],
        int(config.WORKER_EXTRACT_CONCURRENCY), now=now,
    )
    podcast_outcomes = _run_group(
        "podcast_transcribe", groups["podcast_transcribe"],
        int(config.WORKER_ASR_CONCURRENCY), now=now,
    )

    for task_type, outcomes in (
        ("article_extract", article_outcomes),
        ("podcast_transcribe", podcast_outcomes),
    ):
        for task, result in outcomes:
            outcome = result.get("outcome")
            summary["processed"] += 1
            summary[task_type]["claimed"] = summary[task_type].get("claimed", 0) + 1
            if outcome == "success":
                storage.complete_task(task["id"])
                summary["completed"] += 1
                summary[task_type]["completed"] += 1
            elif outcome == "permanent":
                err = str(result.get("error") or "permanent failure")
                storage.fail_task(task["id"], permanent=True, error=err)
                summary["failed"] += 1
                summary["permanent_failed"] += 1
                summary[task_type]["failed"] += 1
                summary["errors"].append(err)
            else:
                err = str(result.get("error") or "transient failure")
                storage.fail_task(task["id"], error=err)
                summary["failed"] += 1
                summary["retried"] += 1
                summary[task_type]["failed"] += 1
                summary["errors"].append(err)
    return summary


def start_background(stop_event=None) -> threading.Thread:
    """Start the daemon polling loop and return its thread.

    Pass a ``threading.Event`` as ``stop_event`` to stop it cleanly (also
    exposed as ``thread.stop_event``).
    """
    stop = stop_event if stop_event is not None else threading.Event()

    def loop():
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

    thread = threading.Thread(target=loop, name="marrow-backlog-worker", daemon=True)
    thread.stop_event = stop  # type: ignore[attr-defined]
    thread.start()
    return thread


def main(argv=None) -> int:
    argv = [] if argv is None else list(argv)
    parser = argparse.ArgumentParser(description="DailyMarrow+ backlog worker")
    parser.add_argument("--loop", action="store_true", help="poll continuously")
    args = parser.parse_args(argv)
    if args.loop:
        try:
            while True:
                run_once()
                time.sleep(max(0.05, float(config.WORKER_POLL_SECONDS)))
        except KeyboardInterrupt:
            return 0
    result = run_once()
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
