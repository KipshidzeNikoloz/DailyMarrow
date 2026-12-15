#!/usr/bin/env python3
"""Audiobookshelf podcast discovery and local-audio podcast ingestion.

Episodes are discovered through each user's Audiobookshelf REST API, mapped to
the shared read-only audio mount (never downloaded), cached by audio
fingerprint/hash, and either transcribed synchronously (bounded budget) or
enqueued for ``backlog_worker.py``.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import math
import posixpath
import re
import time
import urllib.parse
from pathlib import Path

import asr_client
import config
import security
import storage
import text_utils

USER_AGENT = "DailyMarrow+/2.0 (podcast ingest)"


class AudiobookshelfError(RuntimeError):
    """Clean error raised by :class:`AudiobookshelfClient`."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class PodcastDiscoveryResult(list):
    """List of podcast cards that also carries structured ABS errors."""

    def __init__(self, *args, errors=None):
        super().__init__(*args)
        self.errors = list(errors or [])


# --------------------------------------------------------------------------
# Audiobookshelf REST client (pure stdlib urllib)
# --------------------------------------------------------------------------


class AudiobookshelfClient:
    def __init__(self, base_url: str, token: str, timeout: float = 20):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.token = str(token or "")
        self.timeout = float(timeout or 20)

    def _request(self, path: str, params: dict | None = None):
        if not self.base_url:
            raise AudiobookshelfError("Audiobookshelf base URL is not configured")
        url = self.base_url + path
        if params:
            query = urllib.parse.urlencode(
                {key: value for key, value in params.items() if value is not None}
            )
            if query:
                url = f"{url}?{query}"
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise AudiobookshelfError(f"unsupported URL scheme for {path}")
        allow_private = bool(getattr(config, "ABS_ALLOW_PRIVATE_NETWORK", True))
        try:
            result = security.safe_fetch_url(
                url,
                timeout=self.timeout,
                max_bytes=16 * 1024 * 1024,
                headers=headers,
                allow_private=allow_private,
                max_redirects=0,
            )
        except security.UnsafeURLError as exc:
            raise AudiobookshelfError(
                f"Audiobookshelf request blocked for {path}: {exc}"
            ) from exc
        except security.FetchError as exc:
            raise AudiobookshelfError(
                f"Audiobookshelf request failed for {path}: {exc}"
            ) from exc
        raw = result.body
        if result.status >= 400:
            body_preview = raw[:2048].decode("utf-8", errors="replace").strip()
            message = f"Audiobookshelf HTTP {result.status} for {path}"
            if body_preview:
                message = f"{message}: {body_preview[:300]}"
            raise AudiobookshelfError(message, status=result.status)
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise AudiobookshelfError(
                f"Audiobookshelf returned invalid JSON for {path}: {exc}"
            ) from exc

    def list_podcast_libraries(self) -> list[dict]:
        data = self._request("/api/libraries")
        if isinstance(data, dict):
            libraries = data.get("libraries")
            if not isinstance(libraries, list):
                raw_results = data.get("results")
                libraries = raw_results if isinstance(raw_results, list) else []
        elif isinstance(data, list):
            libraries = data
        else:
            libraries = []
        result = []
        for library in libraries:
            if not isinstance(library, dict):
                continue
            media_type = str(
                library.get("mediaType") or library.get("media_type") or ""
            ).strip().lower()
            if media_type == "podcast":
                result.append(library)
        return result

    def get_recent_episodes(self, library_id: str, limit: int | None = None) -> list[dict]:
        if limit is None:
            limit = int(config.ABS_RECENT_LIMIT)
        safe_id = urllib.parse.quote(str(library_id), safe="")
        data = self._request(
            f"/api/libraries/{safe_id}/recent-episodes",
            params={"limit": int(limit)},
        )
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in ("episodes", "items", "results", "libraryItems"):
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
        return []

    def get_item_expanded(self, item_id: str) -> dict:
        safe_id = urllib.parse.quote(str(item_id), safe="")
        data = self._request(f"/api/items/{safe_id}", params={"expanded": "1"})
        if isinstance(data, dict):
            return data
        return {}


# --------------------------------------------------------------------------
# Path mapping and canonical URLs
# --------------------------------------------------------------------------


def _normalize_remote_prefix(remote_prefix) -> str | None:
    prefix = str(
        config.ABS_REMOTE_MEDIA_PREFIX if remote_prefix is None else remote_prefix
    ).strip()
    if "\\" in prefix or "\x00" in prefix:
        return None
    if not prefix:
        prefix = "/"
    if not prefix.startswith("/"):
        prefix = f"/{prefix}"
    if any(part == ".." for part in prefix.split("/")):
        return None
    return posixpath.normpath(prefix)


def _remote_relative(remote_path, remote_prefix=None) -> str:
    remote = str(remote_path or "").strip()
    if not remote or "\x00" in remote or "\\" in remote:
        return ""
    if any(part == ".." for part in remote.split("/")):
        return ""
    if not remote.startswith("/"):
        return ""
    prefix = _normalize_remote_prefix(remote_prefix)
    if prefix is None:
        return ""
    normalized = posixpath.normpath(remote)
    if prefix == "/":
        relative = normalized.lstrip("/")
    else:
        if not normalized.startswith(prefix + "/"):
            return ""
        relative = normalized[len(prefix) + 1:]
    if not relative or relative == "." or ".." in relative.split("/"):
        return ""
    return relative


def resolve_local_audio_path(
    remote_path, remote_prefix=None, local_mount=None
) -> Path | None:
    """Map an ABS container path onto the read-only local podcast mount.

    Traversal components, paths outside ``remote_prefix``, and resolved paths
    that escape the local mount (including via symlinks) return ``None``.
    """
    relative = _remote_relative(remote_path, remote_prefix)
    if not relative:
        return None
    root = config.ABS_LOCAL_MEDIA_DIR if local_mount is None else local_mount
    if not root:
        return None
    return security.safe_join_under(root, relative)


def build_abs_episode_url(
    public_url: str,
    library_item_id: str,
    episode_id: str,
    start_sec: float | None = None,
) -> str:
    """Build the canonical Audiobookshelf web URL for an episode/time."""
    base = str(public_url or "").strip().rstrip("/")
    template = str(
        config.ABS_EPISODE_URL_TEMPLATE
        or "{base}/item/{library_item_id}?episode={episode_id}"
    )
    item_id = urllib.parse.quote(str(library_item_id), safe="")
    episode = urllib.parse.quote(str(episode_id), safe="")
    start_value = ""
    if start_sec is not None:
        try:
            start_value = str(max(0, int(float(start_sec))))
        except (TypeError, ValueError):
            start_value = "0"
    mapping = {
        "base": base,
        "library_item_id": item_id,
        "episode_id": episode,
        "start_sec": start_value,
        "t": start_value,
    }
    try:
        url = template.format_map(mapping)
    except (KeyError, ValueError, IndexError):
        url = f"{base}/item/{item_id}?episode={episode}"
    template_has_start = "{t}" in template or "{start_sec}" in template
    parts = urllib.parse.urlsplit(url)
    if start_sec is not None:
        query = [
            (key, value)
            for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if not (key == "t" and not value)
        ]
        if not template_has_start and not any(key == "t" for key, _value in query):
            query.append(("t", start_value))
        url = urllib.parse.urlunsplit(
            parts._replace(query=urllib.parse.urlencode(query))
        )
    elif template_has_start:
        # Drop empty timestamp parameters left by a template used without a time.
        query = [
            (key, value)
            for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if not (key in ("t", "start", "start_sec") and not value)
        ]
        url = urllib.parse.urlunsplit(
            parts._replace(query=urllib.parse.urlencode(query))
        )
    return url


# --------------------------------------------------------------------------
# Small normalisation helpers
# --------------------------------------------------------------------------


def _clean_text(value) -> str:
    return text_utils.clean_text(value)


def _strip_html(value) -> str:
    return text_utils.strip_html(value)


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[,;\n]", value)
        return [part.strip() for part in parts if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _coerce_number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    if abs(number - round(number)) < 1e-9:
        return round(number)
    return number


def _normalize_published(value) -> tuple[float | None, str]:
    if value is None or value == "":
        return None, ""
    if isinstance(value, datetime.datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=datetime.UTC)
        dt = dt.astimezone(datetime.UTC)
        return dt.timestamp(), dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, bool):
        return None, ""
    if isinstance(value, (int, float)):
        numeric = float(value)
        if numeric <= 0:
            return None, ""
        if numeric > 1e15:
            numeric /= 1_000_000.0
        elif numeric > 1e12:
            numeric /= 1000.0
        try:
            dt = datetime.datetime.fromtimestamp(numeric, datetime.UTC)
        except (OverflowError, OSError, ValueError):
            return None, ""
        return numeric, dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, ""
        if re.fullmatch(r"\d+(?:\.\d+)?", text):
            return _normalize_published(float(text))
        try:
            dt = datetime.datetime.fromisoformat(text)
        except ValueError:
            return None, text
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.UTC)
        dt = dt.astimezone(datetime.UTC)
        return dt.timestamp(), dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return None, ""


def _timestamp_label(seconds: float) -> str:
    total = max(0, int(float(seconds or 0)))
    hours = total // 3600
    minutes = (total % 3600) // 60
    secs = total % 60
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _filter_lists(settings: dict) -> tuple[list[str], list[str]]:
    allow: list[str] = []
    deny: list[str] = []
    filters = settings.get("podcast_filters")
    if isinstance(filters, dict):
        for key in ("allow_shows", "allowed_shows", "include_shows", "shows_allow", "allow", "include"):
            allow.extend(_as_list(filters.get(key)))
        for key in ("deny_shows", "denied_shows", "exclude_shows", "shows_deny", "deny", "exclude"):
            deny.extend(_as_list(filters.get(key)))
    elif isinstance(filters, list):
        allow.extend(_as_list(filters))
    for key in (
        "podcast_allow_shows",
        "allow_shows",
        "allowed_shows",
        "shows_allow",
    ):
        allow.extend(_as_list(settings.get(key)))
    for key in (
        "podcast_deny_shows",
        "deny_shows",
        "denied_shows",
        "shows_deny",
    ):
        deny.extend(_as_list(settings.get(key)))
    return allow, deny


def _matches_show(pattern: str, names: list[str]) -> bool:
    needle = pattern.strip().casefold()
    if not needle:
        return False
    for name in names:
        haystack = str(name or "").strip().casefold()
        if haystack and (needle == haystack or needle in haystack):
            return True
    return False


def _show_allowed(show_title: str, item_id: str, allow: list[str], deny: list[str]) -> bool:
    names = [show_title or "", item_id or ""]
    if any(_matches_show(pattern, names) for pattern in deny):
        return False
    return not (
        allow and not any(_matches_show(pattern, names) for pattern in allow)
    )


# --------------------------------------------------------------------------
# Episode extraction helpers
# --------------------------------------------------------------------------


def _find_expanded_episode(expanded: dict, episode_id: str) -> dict:
    raw_media = expanded.get("media")
    media = raw_media if isinstance(raw_media, dict) else {}
    episodes = media.get("episodes")
    if not isinstance(episodes, list):
        episodes = expanded.get("episodes")
    if isinstance(episodes, list):
        for candidate in episodes:
            if isinstance(candidate, dict) and str(candidate.get("id")) == str(episode_id):
                return candidate
    return {}


def _nested_get(mapping, *keys):
    current = mapping
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _extract_audio_info(recent: dict, expanded_episode: dict) -> dict:
    for source in (recent, expanded_episode):
        audio_file = source.get("audioFile")
        if isinstance(audio_file, dict):
            raw_metadata = audio_file.get("metadata")
            metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
            path = metadata.get("path") or audio_file.get("path")
            if path:
                return {
                    "path": str(path),
                    "filename": str(
                        metadata.get("filename")
                        or audio_file.get("filename")
                        or Path(str(path)).name
                    ),
                    "size": _coerce_number(metadata.get("size") or audio_file.get("size")) or 0,
                    "mtime": _coerce_number(metadata.get("mtime") or audio_file.get("mtime")),
                }
    for source in (recent, expanded_episode):
        path = source.get("audioPath") or source.get("path")
        if path:
            return {
                "path": str(path),
                "filename": Path(str(path)).name,
                "size": _coerce_number(source.get("size")) or 0,
                "mtime": _coerce_number(source.get("mtime")),
            }
    return {"path": "", "filename": "", "size": 0, "mtime": None}


def _first_value(*values):
    for value in values:
        if value is not None and value != "":
            return value
    return None


def _extract_episode_meta(
    recent: dict,
    expanded: dict,
    expanded_episode: dict,
    library_id: str,
) -> dict | None:
    episode_id = _first_value(
        recent.get("id"),
        recent.get("episodeId"),
        recent.get("episode_id"),
        expanded_episode.get("id"),
    )
    library_item_id = _first_value(
        recent.get("libraryItemId"),
        recent.get("libraryItemID"),
        recent.get("itemId"),
        expanded_episode.get("libraryItemId"),
        expanded_episode.get("libraryItemID"),
        expanded.get("id"),
        _nested_get(recent, "libraryItem", "id"),
    )
    if not episode_id:
        return None
    if not library_item_id:
        # The expanded item id may not be available for malformed responses.
        library_item_id = str(recent.get("libraryItemId") or "")
    if not library_item_id:
        return None

    show_title = _first_value(
        _nested_get(expanded, "media", "metadata", "title"),
        _nested_get(expanded, "media", "metadata", "podcastTitle"),
        _nested_get(expanded_episode, "showTitle"),
        recent.get("showTitle"),
        recent.get("podcastTitle"),
        _nested_get(recent, "libraryItem", "media", "metadata", "title"),
        _nested_get(recent, "media", "metadata", "title"),
    )
    episode_title = _first_value(
        recent.get("title"),
        expanded_episode.get("title"),
        recent.get("episodeTitle"),
        "Untitled episode",
    )
    audio = _extract_audio_info(recent, expanded_episode)
    duration = _coerce_number(
        _first_value(
            recent.get("duration"),
            expanded_episode.get("duration"),
            _nested_get(recent, "audioFile", "duration"),
            _nested_get(expanded_episode, "audioFile", "duration"),
        )
    )
    if not duration and audio.get("path"):
        duration = 0
    published_raw = _first_value(
        recent.get("publishedAt"),
        recent.get("published_at"),
        expanded_episode.get("publishedAt"),
        recent.get("addedAt"),
        expanded_episode.get("addedAt"),
    )
    published_epoch, published_iso = _normalize_published(published_raw)
    description = _first_value(
        recent.get("description"),
        expanded_episode.get("description"),
        recent.get("subtitle"),
        expanded_episode.get("subtitle"),
        _nested_get(expanded, "media", "metadata", "description"),
        "",
    )
    return {
        "library_id": str(library_id or recent.get("libraryId") or expanded.get("libraryId") or ""),
        "library_item_id": str(library_item_id),
        "episode_id": str(episode_id),
        "show_title": _clean_text(show_title),
        "episode_title": _clean_text(episode_title) or "Untitled episode",
        "published_at": published_iso,
        "published_epoch": published_epoch,
        "duration_seconds": duration if duration is not None else 0,
        "description": _strip_html(description) if description else "",
        "audio_path": audio["path"],
        "audio_filename": audio["filename"],
        "audio_size_reported": audio["size"],
        "audio_mtime_reported": audio["mtime"],
    }


# --------------------------------------------------------------------------
# Sidecar helpers and transcription worker entry point
# --------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError as exc:
        raise OSError(f"could not hash {path}: {exc}") from exc
    return digest.hexdigest()


def _ai_field(episode_meta: dict, key: str, default=None):
    meta = episode_meta if isinstance(episode_meta, dict) else {}
    value = meta.get(key)
    if value is not None:
        return value
    nested = meta.get("episode_meta")
    if isinstance(nested, dict) and nested.get(key) is not None:
        return nested.get(key)
    aliases = {
        "episode_title": ("title",),
        "title": ("episode_title",),
        "show_title": ("source",),
        "source": ("show_title",),
    }
    for alias in aliases.get(key, ()):
        if meta.get(alias) is not None:
            return meta.get(alias)
        if isinstance(nested, dict) and nested.get(alias) is not None:
            return nested.get(alias)
    return default


def _abs_info_from_meta(episode_meta: dict) -> dict:
    meta = episode_meta if isinstance(episode_meta, dict) else {}
    raw_abs = meta.get("abs")
    nested_abs = raw_abs if isinstance(raw_abs, dict) else {}
    published_epoch, published_iso = _normalize_published(
        _ai_field(meta, "published_at")
    )
    return {
        "library_id": str(
            _ai_field(meta, "library_id") or nested_abs.get("library_id") or ""
        ),
        "library_item_id": str(
            _ai_field(meta, "library_item_id")
            or nested_abs.get("library_item_id")
            or ""
        ),
        "episode_id": str(
            _ai_field(meta, "episode_id") or nested_abs.get("episode_id") or ""
        ),
        "show_title": _clean_text(_ai_field(meta, "show_title") or nested_abs.get("show_title")),
        "episode_title": _clean_text(
            _ai_field(meta, "episode_title")
            or _ai_field(meta, "title")
            or nested_abs.get("episode_title")
            or "Untitled episode"
        ),
        "published_at": published_iso,
        "duration_seconds": _coerce_number(
            _ai_field(meta, "duration_seconds")
            or nested_abs.get("duration_seconds")
        )
        or 0,
        "description": _strip_html(
            _ai_field(meta, "description") or nested_abs.get("description") or ""
        ),
        "_published_epoch": published_epoch,
    }


def _public_abs_info(abs_info: dict) -> dict:
    return {
        key: value
        for key, value in abs_info.items()
        if not str(key).startswith("_")
    }


def _make_sidecar(
    sidecar_id: str,
    abs_info: dict,
    *,
    relative_path: str,
    size_bytes: int,
    sha256: str | None,
    mtime: float | None,
    status: str = "pending",
    last_error: str | None = None,
) -> dict:
    digest = {
        "status": status,
        "model": "",
        "generated_at": None,
        "executive_summary": "",
        "takeaways": [],
        "highlights": [],
    }
    if status == "missing_audio":
        digest = {
            "status": "degraded",
            "model": "show_notes",
            "generated_at": storage.now_iso(),
            "executive_summary": abs_info.get("description") or "",
            "takeaways": [],
            "highlights": [],
        }
    audio = {
        "relative_path": relative_path,
        "size_bytes": int(size_bytes or 0),
        "sha256": sha256,
        "mtime": mtime,
        "fingerprint": (
            f"{int(size_bytes or 0)}:{mtime}" if mtime is not None else None
        ),
    }
    return {
        "schema_version": 1,
        "id": sidecar_id,
        "abs": _public_abs_info(abs_info),
        "audio": audio,
        "transcription": {
            "status": status,
            "endpoint": "",
            "api_mode": str(config.ASR_API_MODE or ""),
            "model": str(config.ASR_MODEL or ""),
            "language": "",
            "transcribed_at": None,
            "attempts": 0,
            "last_error": last_error,
            "full_text": "",
            "segments": [],
            "timestamps_estimated": False,
        },
        "digest": digest,
    }


def _update_sidecar_metadata(sidecar: dict, abs_info: dict, audio: dict) -> dict:
    raw_abs = sidecar.get("abs")
    current_abs = raw_abs if isinstance(raw_abs, dict) else {}
    merged_abs: dict = dict(current_abs)
    merged_abs.update(_public_abs_info(abs_info))
    if not merged_abs.get("duration_seconds"):
        merged_abs["duration_seconds"] = abs_info.get("duration_seconds") or 0
    sidecar["abs"] = merged_abs
    raw_audio = sidecar.get("audio")
    current_audio = raw_audio if isinstance(raw_audio, dict) else {}
    merged_audio: dict = dict(current_audio)
    merged_audio.update(audio)
    sidecar["audio"] = merged_audio
    sidecar.setdefault("schema_version", 1)
    return sidecar


def transcribe_episode(
    sidecar_id: str,
    audio_path,
    episode_meta: dict | None = None,
    user_id: str | None = None,
) -> dict:
    """Transcribe and summarize one episode, updating its podcast sidecar.

    This is the shared helper used both by the synchronous refresh budget in
    :func:`discover_user_podcasts` and by ``backlog_worker.py``.
    """
    if asr_client is None:
        raise RuntimeError("asr_client unavailable")
    meta = episode_meta if isinstance(episode_meta, dict) else {}
    sidecar = storage.read_podcast_sidecar(sidecar_id)
    if not isinstance(sidecar, dict):
        abs_info = _abs_info_from_meta(meta)
        audio_size = 0
        audio_mtime = None
        try:
            audio_stat = Path(str(audio_path)).stat()
            audio_size = int(audio_stat.st_size)
            audio_mtime = float(audio_stat.st_mtime)
        except OSError:
            pass
        sidecar = _make_sidecar(
            sidecar_id,
            abs_info,
            relative_path=str(
                _ai_field(meta, "relative_path")
                or _ai_field(meta, "audio_path")
                or Path(str(audio_path)).name
            ),
            size_bytes=audio_size,
            sha256=str(_ai_field(meta, "audio_sha256") or ""),
            mtime=audio_mtime,
            status="pending",
        )
        storage.write_podcast_sidecar(sidecar_id, sidecar, user_id=user_id)

    raw_abs = sidecar.get("abs")
    abs_info: dict = (
        raw_abs if isinstance(raw_abs, dict) else _abs_info_from_meta(meta)
    )
    duration = _coerce_number(abs_info.get("duration_seconds"))
    if not duration:
        duration = _coerce_number(_ai_field(meta, "duration_seconds"))
    if not duration:
        duration = 0

    raw_transcription = sidecar.get("transcription")
    transcription: dict = (
        raw_transcription if isinstance(raw_transcription, dict) else {}
    )
    # Reuse an already-complete transcription; only regenerate a missing digest.
    if transcription.get("status") == "ok" and transcription.get("segments"):
        raw_digest = sidecar.get("digest")
        digest = raw_digest if isinstance(raw_digest, dict) else {}
        if digest.get("status") in ("ok", "degraded") and digest.get("executive_summary"):
            return sidecar
        summary_meta = dict(meta)
        summary_meta.setdefault("duration_seconds", duration)
        summary_meta.setdefault("episode_title", abs_info.get("episode_title") or "")
        summary_meta.setdefault("show_title", abs_info.get("show_title") or "")
        try:
            sidecar["digest"] = asr_client.summarize_transcript(
                transcription.get("segments") or [], summary_meta
            )
        except Exception:
            fallback = getattr(asr_client, "_extractive_digest", None)
            if not callable(fallback):
                raise
            sidecar["digest"] = fallback(transcription.get("segments") or [], summary_meta)
        storage.write_podcast_sidecar(sidecar_id, sidecar, user_id=user_id)
        return sidecar

    previous_attempts = int(transcription.get("attempts") or 0)
    result = asr_client.transcribe_audio(str(audio_path), duration_seconds=duration)
    status = result.get("status") or "error"
    new_transcription = {
        "status": status,
        "endpoint": result.get("endpoint") or transcription.get("endpoint") or "",
        "api_mode": result.get("api_mode")
        or str(config.ASR_API_MODE or "")
        or transcription.get("api_mode", ""),
        "model": result.get("model") or str(config.ASR_MODEL or ""),
        "language": result.get("language") or "",
        "transcribed_at": storage.now_iso() if status == "ok" else None,
        "attempts": previous_attempts + int(result.get("attempts") or 0),
        "last_error": result.get("last_error"),
        "full_text": result.get("full_text") or "",
        "segments": result.get("segments") or [],
        "timestamps_estimated": bool(result.get("timestamps_estimated")),
    }
    sidecar["transcription"] = new_transcription

    if status == "ok":
        summary_meta = dict(meta)
        summary_meta.setdefault("duration_seconds", duration)
        summary_meta.setdefault(
            "episode_title", abs_info.get("episode_title") or meta.get("title") or ""
        )
        summary_meta.setdefault("show_title", abs_info.get("show_title") or "")
        try:
            sidecar["digest"] = asr_client.summarize_transcript(
                new_transcription["segments"], summary_meta
            )
        except Exception:
            fallback = getattr(asr_client, "_extractive_digest", None)
            if not callable(fallback):
                raise
            sidecar["digest"] = fallback(new_transcription["segments"], summary_meta)
    else:
        raw_existing_digest = sidecar.get("digest")
        existing_digest = raw_existing_digest if isinstance(raw_existing_digest, dict) else {}
        if not (
            existing_digest.get("status") in ("ok", "degraded")
            and existing_digest.get("executive_summary")
        ):
            digest_status = status if status in ("pending", "error", "too_large") else "error"
            if status == "missing_audio":
                digest_status = "degraded"
            sidecar["digest"] = {
                "status": digest_status,
                "model": "",
                "generated_at": None,
                "executive_summary": (
                    abs_info.get("description") or ""
                    if status == "missing_audio"
                    else ""
                ),
                "takeaways": [],
                "highlights": [],
            }
    storage.write_podcast_sidecar(sidecar_id, sidecar, user_id=user_id)
    return sidecar


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------


def _library_ids(settings: dict) -> list[str]:
    value = settings.get("abs_library_ids")
    if isinstance(value, str):
        return [
            part.strip()
            for part in re.split(r"[,;\s]+", value)
            if part.strip()
        ]
    return _as_list(value)


def _cache_lookup(
    *,
    library_item_id: str,
    episode_id: str,
    relative_path: str,
    size: int,
    mtime: float,
    user_id: str,
) -> dict | None:
    record = storage.lookup_podcast_index(
        relative_path=relative_path,
        library_item_id=library_item_id,
        episode_id=episode_id,
        user_id=user_id,
    )
    if not record:
        return None
    try:
        if int(record.get("size") or 0) != int(size):
            return None
        cached_mtime = record.get("mtime")
        if cached_mtime is None or abs(float(cached_mtime) - float(mtime)) > 1e-6:
            return None
    except (TypeError, ValueError):
        return None
    stored_sha = record.get("sha256")
    if not stored_sha:
        return None
    expected_id = storage.podcast_sidecar_id(str(stored_sha), user_id=user_id)
    sidecar_id = str(record.get("sidecar_id") or "").lower()
    if not sidecar_id or sidecar_id != expected_id.lower():
        return None
    sidecar = storage.read_podcast_sidecar(sidecar_id)
    return sidecar if isinstance(sidecar, dict) else None


def _enqueue_transcribe_task(
    *,
    user_id: str,
    sidecar_id: str,
    audio_path: Path,
    abs_info: dict,
    relative_path: str,
    audio_sha256: str,
) -> str | None:
    episode_meta = {
        "library_id": abs_info.get("library_id") or "",
        "library_item_id": abs_info.get("library_item_id") or "",
        "episode_id": abs_info.get("episode_id") or "",
        "show_title": abs_info.get("show_title") or "",
        "episode_title": abs_info.get("episode_title") or "",
        "title": abs_info.get("episode_title") or "",
        "published_at": abs_info.get("published_at") or "",
        "duration_seconds": abs_info.get("duration_seconds") or 0,
        "description": abs_info.get("description") or "",
        "relative_path": relative_path,
        "audio_sha256": audio_sha256,
    }
    payload = {
        "user_id": user_id,
        "audio_path": str(audio_path),
        "sidecar_id": sidecar_id,
        "relative_path": relative_path,
        "audio_sha256": audio_sha256,
        "episode_meta": dict(episode_meta),
        **episode_meta,
    }
    try:
        return storage.enqueue_task(
            {
                "type": "podcast_transcribe",
                "payload": payload,
                "user_ids": [user_id],
                "dedupe_key": f"podcast_transcribe:{sidecar_id}",
            }
        )
    except Exception:  # noqa: BLE001 - queue failure must not break the edition
        return None


def _read_time_minutes(summary: str, takeaways: list, highlights: list) -> int:
    pieces = [summary or ""]
    pieces.extend(str(item) for item in (takeaways or []))
    for highlight in highlights or []:
        if isinstance(highlight, dict):
            pieces.append(str(highlight.get("title") or ""))
            pieces.append(str(highlight.get("summary") or ""))
            pieces.append(str(highlight.get("quote") or ""))
    words = len(" ".join(pieces).split())
    if not words:
        return 0
    return max(1, (words + 199) // 200)


def _build_card(sidecar: dict, settings: dict) -> dict:
    raw_abs = sidecar.get("abs")
    abs_info: dict = raw_abs if isinstance(raw_abs, dict) else {}
    raw_transcription = sidecar.get("transcription")
    transcription: dict = (
        raw_transcription if isinstance(raw_transcription, dict) else {}
    )
    raw_digest = sidecar.get("digest")
    digest: dict = raw_digest if isinstance(raw_digest, dict) else {}
    public_url = settings.get("abs_public_url") or settings.get("abs_url") or ""
    library_id = str(abs_info.get("library_id") or "")
    library_item_id = str(abs_info.get("library_item_id") or "")
    episode_id = str(abs_info.get("episode_id") or "")

    summary = _clean_text(digest.get("executive_summary"))
    if not summary:
        summary = _clean_text(abs_info.get("description"))
    raw_takeaways = digest.get("takeaways")
    raw_takeaways = raw_takeaways if isinstance(raw_takeaways, list) else []
    takeaways = [
        _clean_text(item)
        for item in raw_takeaways
        if _clean_text(item)
    ]
    highlights: list[dict] = []
    raw_highlights = digest.get("highlights")
    raw_highlights = raw_highlights if isinstance(raw_highlights, list) else []
    for highlight in raw_highlights:
        if not isinstance(highlight, dict):
            continue
        start = _coerce_number(highlight.get("start_sec")) or 0
        end = _coerce_number(highlight.get("end_sec"))
        if end is None:
            end = start
        highlights.append(
            {
                "start_sec": start,
                "end_sec": end,
                "timestamp_label": _timestamp_label(float(start)),
                "title": _clean_text(highlight.get("title")),
                "summary": _clean_text(highlight.get("summary")),
                "quote": _clean_text(highlight.get("quote")),
                "abs_url": build_abs_episode_url(
                    public_url, library_item_id, episode_id, start_sec=start
                ),
            }
        )

    sidecar_id = str(sidecar.get("id") or "")
    status = transcription.get("status") or "pending"
    summary_status = digest.get("status") or status
    raw_segments = transcription.get("segments")
    segments = raw_segments if isinstance(raw_segments, list) else []
    asr_model = (
        transcription.get("model")
        or str(config.ASR_MODEL or "")
        or ""
    )
    return {
        "id": f"pod_{sidecar_id[:12]}",
        "kind": "podcast",
        "title": abs_info.get("episode_title") or "Untitled episode",
        "source": abs_info.get("show_title") or "",
        "published_at": abs_info.get("published_at") or "",
        "duration_seconds": abs_info.get("duration_seconds") or 0,
        "read_time_minutes": _read_time_minutes(summary, takeaways, highlights),
        "canonical_url": build_abs_episode_url(
            public_url, library_item_id, episode_id
        ),
        "abs": {
            "library_id": library_id,
            "library_item_id": library_item_id,
            "episode_id": episode_id,
        },
        "summary": summary,
        "takeaways": takeaways,
        "highlights": highlights,
        "sidecar": {
            "type": "podcast",
            "id": sidecar_id,
            "status": status,
            "asr_model": asr_model,
            "summary_status": summary_status,
            "transcribed_at": transcription.get("transcribed_at"),
            "segment_count": len(segments),
        },
    }


build_card = _build_card


def discover_user_podcasts(
    user_id: str,
    settings: dict,
    abs_token: str,
    budget: int | None = None,
) -> list[dict]:
    """Discover recent podcast episodes for a user and return edition cards.

    Never raises for individual episode/library/API failures; returns whatever
    cards could be assembled.  New episodes beyond the synchronous ASR budget
    are enqueued with ``type="podcast_transcribe"``.
    """
    settings = settings if isinstance(settings, dict) else {}
    result = PodcastDiscoveryResult()
    if not abs_token:
        return result
    abs_url = str(settings.get("abs_url") or settings.get("abs_base_url") or "").strip()
    if not abs_url:
        return result
    timeout = _coerce_number(settings.get("abs_timeout")) or 20
    client = AudiobookshelfClient(abs_url, abs_token, timeout=timeout)
    seen_error_messages: set[str] = set()

    def record_error(exc: Exception, context: str = "") -> None:
        text = str(exc) or type(exc).__name__
        if context:
            text = f"{context}: {text}"
        if text in seen_error_messages:
            return
        seen_error_messages.add(text)
        result.errors.append(
            {
                "feed_url": abs_url,
                "error": text,
                "source": "audiobookshelf",
                "at": storage.now_iso(),
            }
        )

    library_ids = _library_ids(settings)
    if not library_ids:
        try:
            libraries = client.list_podcast_libraries()
        except AudiobookshelfError as exc:
            record_error(exc, "libraries")
            return result
        library_ids = [
            str(library.get("id"))
            for library in libraries
            if library.get("id")
        ]
    if not library_ids:
        return result

    if budget is None:
        budget = int(config.FETCH_ASR_BUDGET_EPISODES or 0)
    else:
        budget = int(budget or 0)
    budget = max(0, budget)

    allow_filters, deny_filters = _filter_lists(settings)
    lookback_hours = float(config.PODCAST_LOOKBACK_HOURS or 0)
    now_epoch = time.time()
    cutoff = now_epoch - lookback_hours * 3600 if lookback_hours > 0 else None
    shared = bool(config.SHARED_TRANSCRIPT_CACHE)

    expanded_cache: dict[str, dict] = {}
    seen_episodes: set[tuple[str, str]] = set()
    candidates: list[tuple[dict, dict]] = []

    for library_id in library_ids:
        try:
            recent_episodes = client.get_recent_episodes(library_id)
        except AudiobookshelfError as exc:
            record_error(exc, f"library {library_id}")
            continue
        except Exception as exc:  # noqa: BLE001 - keep partial results per library
            record_error(exc, f"library {library_id}")
            continue
        for recent in recent_episodes:
            if not isinstance(recent, dict):
                continue
            try:
                # Determine the parent item up front so show filters can run.
                tentative_item_id = _first_value(
                    recent.get("libraryItemId"),
                    recent.get("libraryItemID"),
                    recent.get("itemId"),
                    _nested_get(recent, "libraryItem", "id"),
                )
                # Cheap prefilters: when the recent-episode payload already
                # carries publishedAt and show title, reject it before paying
                # for an expanded item request.
                recent_show_title = _first_value(
                    recent.get("showTitle"),
                    recent.get("podcastTitle"),
                    _nested_get(recent, "libraryItem", "media", "metadata", "title"),
                    _nested_get(recent, "media", "metadata", "title"),
                )
                recent_published_epoch, _recent_published_iso = _normalize_published(
                    _first_value(
                        recent.get("publishedAt"),
                        recent.get("published_at"),
                        recent.get("addedAt"),
                    )
                )
                if (
                    cutoff is not None
                    and recent_published_epoch is not None
                    and recent_published_epoch < cutoff
                ):
                    continue
                if recent_show_title is not None and _clean_text(recent_show_title):
                    if not _show_allowed(
                        _clean_text(recent_show_title),
                        str(tentative_item_id or ""),
                        allow_filters,
                        deny_filters,
                    ):
                        continue
                expanded = {}
                if tentative_item_id:
                    cache_key = str(tentative_item_id)
                    if cache_key not in expanded_cache:
                        try:
                            expanded_cache[cache_key] = client.get_item_expanded(cache_key)
                        except AudiobookshelfError as exc:
                            record_error(exc, f"item {cache_key}")
                            expanded_cache[cache_key] = {}
                        except Exception as exc:  # noqa: BLE001
                            record_error(exc, f"item {cache_key}")
                            expanded_cache[cache_key] = {}
                    expanded = expanded_cache[cache_key]
                raw_episode_id = _first_value(
                    recent.get("id"), recent.get("episodeId"), recent.get("episode_id")
                )
                expanded_episode = (
                    _find_expanded_episode(expanded, str(raw_episode_id))
                    if raw_episode_id
                    else {}
                )
                meta = _extract_episode_meta(
                    recent, expanded, expanded_episode, library_id
                )
                if not meta:
                    continue
                dedupe = (meta["library_item_id"], meta["episode_id"])
                if dedupe in seen_episodes:
                    continue
                seen_episodes.add(dedupe)
                if not _show_allowed(
                    meta["show_title"], meta["library_item_id"], allow_filters, deny_filters
                ):
                    continue
                published_epoch = meta.get("published_epoch")
                if (
                    cutoff is not None
                    and published_epoch is not None
                    and published_epoch < cutoff
                ):
                    continue
                candidates.append((meta, expanded_episode))
            except Exception:  # noqa: BLE001 - a bad episode must not abort refresh
                _ = None
                continue

    candidates.sort(
        key=lambda pair: (
            pair[0].get("published_epoch") is not None,
            float(pair[0].get("published_epoch") or 0.0),
        ),
        reverse=True,
    )

    cards: list[dict] = []
    remaining_budget = budget
    for meta, _expanded_episode in candidates:
        try:
            library_item_id = meta["library_item_id"]
            episode_id = meta["episode_id"]
            remote_path = meta.get("audio_path") or ""
            remote_prefix = config.ABS_REMOTE_MEDIA_PREFIX
            relative_path = _remote_relative(remote_path, remote_prefix)
            local_path = resolve_local_audio_path(remote_path)

            abs_info = {
                "library_id": meta["library_id"],
                "library_item_id": library_item_id,
                "episode_id": episode_id,
                "show_title": meta["show_title"],
                "episode_title": meta["episode_title"],
                "published_at": meta["published_at"],
                "duration_seconds": meta["duration_seconds"],
                "description": meta["description"],
            }

            audio_ok = False
            stat_result = None
            if local_path is not None:
                try:
                    if local_path.is_file():
                        stat_result = local_path.stat()
                        audio_ok = True
                except OSError:
                    audio_ok = False

            if not audio_ok:
                missing_key = hashlib.sha256(
                    (
                        f"missing-audio:{library_item_id}:{episode_id}:{remote_path}"
                    ).encode()
                ).hexdigest()
                sidecar_id = storage.podcast_sidecar_id(missing_key, user_id=user_id)
                sidecar = storage.read_podcast_sidecar(sidecar_id)
                had_existing = isinstance(sidecar, dict)
                before_sidecar = copy.deepcopy(sidecar) if had_existing else None
                abs_info_full = {**abs_info, "_published_epoch": meta.get("published_epoch")}
                if not had_existing:
                    sidecar = _make_sidecar(
                        sidecar_id,
                        abs_info_full,
                        relative_path=relative_path or str(remote_path or ""),
                        size_bytes=0,
                        sha256=None,
                        mtime=None,
                        status="missing_audio",
                        last_error=(
                            "audio file is not available under the local mount"
                            if remote_path
                            else "episode has no audio file path"
                        ),
                    )
                    storage.write_podcast_sidecar(sidecar_id, sidecar, user_id=user_id)
                else:
                    _update_sidecar_metadata(
                        sidecar,
                        abs_info_full,
                        {
                            "relative_path": relative_path or str(remote_path or ""),
                            "size_bytes": 0,
                            "sha256": None,
                            "mtime": None,
                            "fingerprint": None,
                        },
                    )
                    transcription = sidecar.setdefault("transcription", {})
                    transcription["status"] = "missing_audio"
                    transcription["last_error"] = (
                        "audio file is not available under the local mount"
                    )
                    digest = sidecar.setdefault("digest", {})
                    if not digest.get("executive_summary"):
                        digest.update(
                            {
                                "status": "degraded",
                                "model": "show_notes",
                                "generated_at": storage.now_iso(),
                                "executive_summary": meta["description"],
                                "takeaways": [],
                                "highlights": [],
                            }
                        )
                    if before_sidecar != sidecar:
                        storage.write_podcast_sidecar(sidecar_id, sidecar, user_id=user_id)
                cards.append(_build_card(sidecar, settings))
                continue

            if local_path is None or stat_result is None:
                continue
            file_size = int(stat_result.st_size)
            file_mtime = float(stat_result.st_mtime)
            abs_info_full = {**abs_info, "_published_epoch": meta.get("published_epoch")}

            cached_sidecar = _cache_lookup(
                library_item_id=library_item_id,
                episode_id=episode_id,
                relative_path=relative_path,
                size=file_size,
                mtime=file_mtime,
                user_id=user_id,
            )
            if cached_sidecar is not None:
                audio_sha = str(cached_sidecar.get("audio", {}).get("sha256") or "")
                sidecar_id = str(cached_sidecar.get("id") or "").lower()
                sidecar = cached_sidecar
                before_sidecar = copy.deepcopy(sidecar)
                _update_sidecar_metadata(
                    sidecar,
                    abs_info_full,
                    {
                        "relative_path": relative_path,
                        "size_bytes": file_size,
                        "sha256": audio_sha,
                        "mtime": file_mtime,
                        "fingerprint": f"{file_size}:{file_mtime}",
                    },
                )
            else:
                audio_sha = _sha256_file(local_path)
                sidecar_id = storage.podcast_sidecar_id(
                    audio_sha,
                    user_id=user_id,
                    shared=shared,
                )
                existing = storage.read_podcast_sidecar(sidecar_id)
                if isinstance(existing, dict):
                    sidecar = existing
                    before_sidecar = copy.deepcopy(sidecar)
                    _update_sidecar_metadata(
                        sidecar,
                        abs_info_full,
                        {
                            "relative_path": relative_path,
                            "size_bytes": file_size,
                            "sha256": audio_sha,
                            "mtime": file_mtime,
                            "fingerprint": f"{file_size}:{file_mtime}",
                        },
                    )
                else:
                    sidecar = _make_sidecar(
                        sidecar_id,
                        abs_info_full,
                        relative_path=relative_path,
                        size_bytes=file_size,
                        sha256=audio_sha,
                        mtime=file_mtime,
                        status="pending",
                    )
                    storage.write_podcast_sidecar(sidecar_id, sidecar, user_id=user_id)
                    before_sidecar = copy.deepcopy(sidecar)

            transcription = sidecar.get("transcription")
            if not isinstance(transcription, dict):
                transcription = {}
                sidecar["transcription"] = transcription
            status = transcription.get("status") or "pending"

            needs_work = not (
                status == "ok"
                and isinstance(sidecar.get("digest"), dict)
                and sidecar["digest"].get("executive_summary")
            )
            if status == "too_large":
                needs_work = False
            if status == "missing_audio":
                # The file now exists at this content id; allow transcription.
                needs_work = True

            episode_meta = {
                "library_id": meta["library_id"],
                "library_item_id": library_item_id,
                "episode_id": episode_id,
                "show_title": meta["show_title"],
                "episode_title": meta["episode_title"],
                "title": meta["episode_title"],
                "published_at": meta["published_at"],
                "duration_seconds": meta["duration_seconds"],
                "description": meta["description"],
                "relative_path": relative_path,
                "audio_sha256": audio_sha,
            }

            if needs_work:
                if remaining_budget > 0:
                    remaining_budget -= 1
                    try:
                        sidecar = transcribe_episode(
                            sidecar_id,
                            local_path,
                            episode_meta,
                            user_id=user_id,
                        )
                    except Exception as exc:  # noqa: BLE001 - degrade per episode
                        transcription = sidecar.setdefault("transcription", {})
                        transcription["status"] = "error"
                        transcription["last_error"] = f"{type(exc).__name__}: {exc}"
                        sidecar.setdefault("digest", {}).update(
                            {
                                "status": "error",
                                "model": "",
                                "generated_at": None,
                                "executive_summary": "",
                                "takeaways": [],
                                "highlights": [],
                            }
                        )
                        storage.write_podcast_sidecar(sidecar_id, sidecar, user_id=user_id)
                        before_sidecar = copy.deepcopy(sidecar)
                    status = (sidecar.get("transcription") or {}).get("status") or "error"
                    if status not in ("ok", "too_large", "missing_audio"):
                        _enqueue_transcribe_task(
                            user_id=user_id,
                            sidecar_id=sidecar_id,
                            audio_path=local_path,
                            abs_info=abs_info,
                            relative_path=relative_path,
                            audio_sha256=audio_sha,
                        )
                else:
                    # Ensure the sidecar records pending while queued.
                    if status != "error":
                        sidecar["transcription"]["status"] = "pending"
                    if before_sidecar != sidecar:
                        storage.write_podcast_sidecar(sidecar_id, sidecar, user_id=user_id)
                    _enqueue_transcribe_task(
                        user_id=user_id,
                        sidecar_id=sidecar_id,
                        audio_path=local_path,
                        abs_info=abs_info,
                        relative_path=relative_path,
                        audio_sha256=audio_sha,
                    )
            else:
                if before_sidecar != sidecar:
                    storage.write_podcast_sidecar(sidecar_id, sidecar, user_id=user_id)

            cards.append(_build_card(sidecar, settings))
        except Exception:  # noqa: BLE001 - never raise for a single bad episode
            _ = None
            continue
    result.extend(cards)
    return result
