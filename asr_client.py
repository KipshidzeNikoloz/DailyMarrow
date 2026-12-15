#!/usr/bin/env python3
"""Local ``llama.cpp`` ASR and transcript-summarization client.

All configuration is read from :mod:`config` at call time so tests can
monkeypatch it.  Only the Python standard library is used.  Audio uploads are
streamed from disk (multipart forms are generated lazily with a known
Content-Length) so large episodes never have to be loaded into memory at once.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.parse
import wave
from pathlib import Path

import config
import security
import storage
import text_utils

_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
_COPY_CHUNK = 64 * 1024


# --------------------------------------------------------------------------
# Small utilities
# --------------------------------------------------------------------------


def _clean_text(value) -> str:
    return text_utils.clean_text(value)


def _to_float(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _first_number(mapping: dict, keys: tuple[str, ...]) -> float | None:
    for key in keys:
        if key in mapping:
            number = _to_float(mapping.get(key))
            if number is not None:
                return number
    return None


def _api_url(base_url: str, path: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("base URL is not configured")
    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"invalid base URL: {base!r}")
    base_path = parts.path.rstrip("/")
    if path.startswith("/v1/") and base_path.endswith("/v1"):
        path = path[3:]
    joined_path = base_path + path if path.startswith("/") else f"{base_path}/{path}"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, joined_path, "", ""))


def _empty_result(
    status: str,
    *,
    model: str = "",
    last_error: str | None = None,
    attempts: int = 0,
    endpoint: str = "",
    api_mode: str = "",
    elapsed_seconds: float = 0.0,
) -> dict:
    return {
        "status": status,
        "model": model or "",
        "language": "",
        "full_text": "",
        "segments": [],
        "timestamps_estimated": False,
        "attempts": attempts,
        "last_error": last_error,
        "endpoint": endpoint,
        "api_mode": api_mode,
        "elapsed_seconds": round(float(elapsed_seconds or 0.0), 3),
    }


def _with_elapsed(result: dict, started: float) -> dict:
    if isinstance(result, dict):
        stamped = dict(result)
        stamped["elapsed_seconds"] = round(max(0.0, time.monotonic() - started), 3)
        return stamped
    return result


def _notify_progress(progress_cb, stage: str, chunk_idx: int, chunk_total: int) -> None:
    if not callable(progress_cb):
        return
    try:
        progress_cb(stage, int(chunk_idx), max(1, int(chunk_total)))
    except Exception:  # noqa: BLE001 - progress callbacks must not abort ASR
        pass


# --------------------------------------------------------------------------
# Streaming HTTP helpers
# --------------------------------------------------------------------------


def _ai_allow_private() -> bool:
    return bool(getattr(config, "AI_ALLOW_PRIVATE_NETWORK", True))


def _validate_ai_url(url: str):
    allow_private = _ai_allow_private()
    return security.validate_public_url(
        url,
        allow_loopback=allow_private,
        allow_private=allow_private,
    )


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body=None,
    timeout: float = 60.0,
) -> tuple[int, str, dict[str, str], bytes]:
    """Perform a single HTTP(S) request without buffering the request body."""
    parts, resolved_ip = _validate_ai_url(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"unsupported URL: {url!r}")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    request_path = parts.path or "/"
    if parts.query:
        request_path = f"{request_path}?{parts.query}"
    allow_private = _ai_allow_private()
    resolved_infos = None
    if resolved_ip:
        family = socket.AF_INET6 if ":" in resolved_ip else socket.AF_INET
        if family == socket.AF_INET6:
            sockaddr = (resolved_ip, port, 0, 0)
        else:
            sockaddr = (resolved_ip, port)
        resolved_infos = [(family, socket.SOCK_STREAM, 0, "", sockaddr)]

    if parts.scheme == "https":
        conn: http.client.HTTPConnection = security._PinnedHTTPSConnection(
            parts.hostname,
            port,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
    else:
        conn = security._PinnedHTTPConnection(parts.hostname, port, timeout=timeout)
    conn.allow_loopback = allow_private  # type: ignore[attr-defined]
    conn.allow_private = allow_private  # type: ignore[attr-defined]
    conn.resolved_infos = resolved_infos  # type: ignore[attr-defined]
    try:
        conn.request(method, request_path, body=body, headers=dict(headers or {}))
        resp = conn.getresponse()
        raw = resp.read(_MAX_RESPONSE_BYTES)
        response_headers = {key.lower(): value for key, value in resp.getheaders()}
        return resp.status, resp.reason or "", response_headers, raw
    finally:
        with contextlib.suppress(Exception):
            conn.close()


class _MultipartStream:
    """Lazy file-backed ``multipart/form-data`` body with a stable length."""

    def __init__(
        self,
        file_field: str,
        file_path: Path,
        *,
        file_content_type: str,
        fields: list[tuple[str, str]],
        boundary: str,
    ):
        self._file_path = file_path
        self._boundary = boundary
        self._file_size = file_path.stat().st_size
        filename = file_path.name.replace('"', "_").replace("\r", "").replace("\n", "")
        field_name = file_field.replace('"', "_")
        file_header = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
            f"Content-Type: {file_content_type}\r\n\r\n"
        ).encode()
        self._prefix = file_header
        encoded_fields = []
        for name, value in fields:
            safe_name = str(name).replace('"', "_")
            safe_value = str(value).replace("\r\n", "\n")
            encoded_fields.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{safe_name}"\r\n\r\n'
                    f"{safe_value}\r\n"
                ).encode()
            )
        self._suffix = (
            b"\r\n"
            + b"".join(encoded_fields)
            + f"--{boundary}--\r\n".encode()
        )
        self.content_length = len(self._prefix) + self._file_size + len(self._suffix)
        self._fh = None
        self._stage = 0
        self._pos = 0
        self._file_remaining = self._file_size
        self._chunk = b""

    def __enter__(self):
        try:
            self._fh = open(self._file_path, "rb")
        except OSError as exc:
            raise OSError(f"could not open {self._file_path}: {exc}") from exc
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fh is not None:
            with contextlib.suppress(Exception):
                self._fh.close()
        self._fh = None
        return False

    def _read_stage(self, size: int) -> bytes:
        if self._stage == 0:
            part = self._prefix[self._pos:self._pos + size]
            self._pos += len(part)
            if self._pos >= len(self._prefix):
                self._stage = 1
                self._pos = 0
            return part
        if self._stage == 1:
            if self._fh is None:
                self._stage = 2
                return b""
            remaining = min(size, self._file_remaining)
            if remaining <= 0:
                self._stage = 2
                self._pos = 0
                return b""
            data = self._fh.read(remaining)
            if not data:
                self._file_remaining = 0
                self._stage = 2
                self._pos = 0
                return b""
            self._file_remaining -= len(data)
            if self._file_remaining <= 0:
                self._stage = 2
                self._pos = 0
            return data
        if self._stage == 2:
            part = self._suffix[self._pos:self._pos + size]
            self._pos += len(part)
            if self._pos >= len(self._suffix):
                self._stage = 3
            return part
        return b""

    def read(self, size: int = -1) -> bytes:
        if self._stage == 3:
            return b""
        if size is None or size < 0:
            size = _COPY_CHUNK
        max_size = max(1, int(size))
        parts: list[bytes] = []
        remaining = max_size
        while remaining > 0 and self._stage < 3:
            chunk = self._read_stage(remaining)
            if not chunk:
                if self._stage >= 3:
                    break
                continue
            parts.append(chunk)
            remaining -= len(chunk)
        return b"".join(parts)


# --------------------------------------------------------------------------
# Transcription result normalisation
# --------------------------------------------------------------------------


def _parse_clock_timestamp(value) -> float | None:
    if not isinstance(value, str):
        return None
    text = value.strip().replace(",", ".")
    match = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)", text)
    if not match:
        return None
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = float(match.group(3))
    return hours * 3600 + minutes * 60 + seconds


def _normalize_segments(raw_segments, *, default_text: str = "") -> list[dict]:
    segments: list[dict] = []
    for item in raw_segments or []:
        if isinstance(item, str):
            text = _clean_text(item)
            if not text:
                continue
            segments.append({"start": 0.0, "end": 0.0, "text": text})
            continue
        if not isinstance(item, dict):
            continue
        text = _clean_text(
            item.get("text")
            if item.get("text") is not None
            else item.get("transcription", item.get("content", ""))
        )
        start = _first_number(
            item, ("start", "start_sec", "start_time", "t0", "begin")
        )
        end = _first_number(item, ("end", "end_sec", "end_time", "t1", "stop"))
        offsets = item.get("offsets")
        if isinstance(offsets, dict) and (start is None or end is None):
            offset_start = _to_float(offsets.get("from"))
            offset_end = _to_float(offsets.get("to"))
            if offset_start is not None:
                start = offset_start / 1000.0
            if offset_end is not None:
                end = offset_end / 1000.0
        if start is None or end is None:
            timestamps = item.get("timestamps")
            if isinstance(timestamps, dict):
                if start is None:
                    start = _parse_clock_timestamp(timestamps.get("from"))
                if end is None:
                    end = _parse_clock_timestamp(timestamps.get("to"))
        if start is None:
            start = segments[-1]["end"] if segments else 0.0
        if end is None:
            end = start
        start = max(0.0, float(start))
        end = max(start, float(end))
        if not text and start == 0.0 and end == 0.0:
            continue
        segments.append({"start": start, "end": end, "text": text})

    normalized: list[dict] = []
    for index, segment in enumerate(segments):
        normalized.append(
            {
                "id": index,
                "start": round(float(segment["start"]), 3),
                "end": round(float(segment["end"]), 3),
                "text": segment["text"] or default_text,
            }
        )
    return normalized


def _split_text_chunks(text: str, max_chars: int = 220) -> list[str]:
    text = _clean_text(text)
    if not text:
        return []
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    chunks: list[str] = []
    current = ""
    for sentence in sentences or [text]:
        if len(sentence) > max_chars:
            words = sentence.split()
            if current:
                chunks.append(current)
                current = ""
            piece = ""
            for word in words:
                candidate = f"{piece} {word}".strip()
                if piece and len(candidate) > max_chars:
                    chunks.append(piece)
                    piece = word
                else:
                    piece = candidate
            if piece:
                current = piece
            continue
        candidate = f"{current} {sentence}".strip()
        if current and len(candidate) > max_chars:
            chunks.append(current)
            current = sentence
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _synthesize_segments(text: str, duration_seconds: float | None) -> list[dict]:
    chunks = _split_text_chunks(text)
    if len(chunks) == 1:
        sentences = [
            item.strip()
            for item in re.split(r"(?<=[.!?])\s+", _clean_text(text))
            if item.strip()
        ]
        if len(sentences) > 1:
            chunks = sentences
    if not chunks:
        return []
    duration = _to_float(duration_seconds)
    if duration is None or duration <= 0:
        word_count = len(text.split())
        duration = max(1.0, word_count / 2.5)
    total_chars = sum(max(1, len(chunk)) for chunk in chunks)
    cumulative = 0
    segments: list[dict] = []
    for index, chunk in enumerate(chunks):
        start = duration * (cumulative / total_chars)
        cumulative += max(1, len(chunk))
        end = duration * (cumulative / total_chars)
        if index == len(chunks) - 1:
            end = duration
        if end <= start:
            end = min(duration, start + 0.01)
        segments.append(
            {
                "id": index,
                "start": round(start, 3),
                "end": round(end, 3),
                "text": chunk,
            }
        )
    return segments


def _extract_llama_chat_content(data: dict) -> tuple[str, dict | list | None]:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return "", None
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        content = "\n".join(parts)
    if not isinstance(content, str):
        return "", None
    text = content.strip()
    return text, _parse_json_response(text, allow_list=True)


def _extract_transcript_from_json(
    mode: str, data: dict, duration_seconds: float | None
) -> tuple[str, str, list[dict], bool]:
    language = _clean_text(data.get("language"))
    raw_segments = None
    full_text = ""

    if mode == "llama_chat":
        content_text, parsed = _extract_llama_chat_content(data)
        if isinstance(parsed, dict):
            nested = parsed
            language = _clean_text(nested.get("language")) or language
            full_text = _clean_text(
                nested.get("full_text")
                if nested.get("full_text") is not None
                else nested.get("text", "")
            )
            raw_segments = nested.get("segments")
        elif isinstance(parsed, list):
            raw_segments = parsed
            full_text = _clean_text(data.get("text"))
        else:
            full_text = _clean_text(content_text)
    else:
        full_text = _clean_text(data.get("text"))
        if isinstance(data.get("segments"), list):
            raw_segments = data["segments"]
        elif isinstance(data.get("transcription"), list):
            raw_segments = data["transcription"]
        if not language:
            language = _clean_text(data.get("detected_language"))

    segments = _normalize_segments(raw_segments, default_text="")
    estimated = False
    if not segments and full_text:
        segments = _synthesize_segments(full_text, duration_seconds)
        estimated = bool(segments)
    if not full_text and segments:
        full_text = " ".join(
            segment["text"] for segment in segments if segment["text"]
        ).strip()
    if not full_text and not segments:
        raise ValueError("ASR response did not contain transcript text or segments")
    return language, full_text, segments, estimated


# --------------------------------------------------------------------------
# ffmpeg chunking
# --------------------------------------------------------------------------


def _wav_duration(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as wav:
            frame_rate = wav.getframerate() or 0
            if frame_rate <= 0:
                return 0.0
            return wav.getnframes() / float(frame_rate)
    except (OSError, wave.Error, EOFError):
        return 0.0


def _chunk_audio_with_ffmpeg(
    audio_path: Path, chunk_seconds: int, ffmpeg_bin: str
) -> tuple[str | None, list[tuple[Path, float]]]:
    tmpdir = tempfile.mkdtemp(prefix="marrow-asr-")
    pattern = os.path.join(tmpdir, "chunk_%05d.wav")
    command = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(audio_path),
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "segment",
        "-segment_time",
        str(max(1, int(chunk_seconds))),
        "-c:a",
        "pcm_s16le",
        pattern,
    ]
    try:
        completed = subprocess.run(
            command,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=3600,
        )
        if completed.returncode != 0:
            stderr = completed.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"ffmpeg exited {completed.returncode}: {stderr[:300]}")
        files = sorted(Path(tmpdir).glob("chunk_*.wav"))
        if not files:
            raise RuntimeError("ffmpeg produced no chunks")
        chunks: list[tuple[Path, float]] = []
        for file_path in files:
            duration = _wav_duration(file_path)
            if duration <= 0:
                duration = float(chunk_seconds)
            chunks.append((file_path, duration))
        return tmpdir, chunks
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


# --------------------------------------------------------------------------
# ASR request adapters
# --------------------------------------------------------------------------


def _transcribe_file(
    audio_path: Path,
    *,
    duration_seconds: float | None,
    mode: str,
    base_url: str,
    timeout: float,
    model: str,
    api_key: str,
) -> dict:
    started = time.monotonic()
    endpoint = ""
    try:
        if mode in ("openai", "whisper_cpp"):
            if mode == "openai":
                endpoint = _api_url(base_url, "/v1/audio/transcriptions")
                fields: list[tuple[str, str]] = [
                    ("response_format", "verbose_json"),
                    ("timestamp_granularities[]", "segment"),
                ]
            else:
                endpoint = _api_url(base_url, "/inference")
                fields = [
                    ("response_format", "verbose_json"),
                    ("temperature", "0.0"),
                ]
            if model:
                fields.append(("model", model))
            return _with_elapsed(
                _post_multipart_transcription(
                    audio_path,
                    endpoint=endpoint,
                    mode=mode,
                    fields=fields,
                    timeout=timeout,
                    api_key=api_key,
                    duration_seconds=duration_seconds,
                    model=model,
                ),
                started,
            )
        if mode == "llama_chat":
            endpoint = _api_url(base_url, "/v1/chat/completions")
            raw_audio = audio_path.read_bytes()
            encoded = base64.b64encode(raw_audio).decode("ascii")
            audio_format = audio_path.suffix.lower().lstrip(".") or "wav"
            prompt = (
                "Transcribe this audio accurately. Return ONLY a JSON object with "
                'keys "language", "full_text", and "segments" where segments is a '
                'list of {"start": seconds, "end": seconds, "text": "..."}.'
            )
            payload = {
                "model": model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {
                                "type": "input_audio",
                                "input_audio": {
                                    "data": encoded,
                                    "format": audio_format,
                                },
                            },
                        ],
                    }
                ],
                "temperature": 0.0,
                "stream": False,
            }
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            status, reason, _headers, body = _http_request(
                "POST",
                endpoint,
                headers=headers,
                body=json.dumps(payload).encode("utf-8"),
                timeout=timeout,
            )
            return _with_elapsed(
                _parse_asr_response(
                    status,
                    reason,
                    body,
                    mode=mode,
                    endpoint=endpoint,
                    duration_seconds=duration_seconds,
                    configured_model=model,
                ),
                started,
            )
        return _with_elapsed(
            _empty_result(
                "error",
                model=model,
                last_error=f"unsupported ASR_API_MODE: {mode!r}",
                attempts=0,
                endpoint=endpoint,
                api_mode=mode,
            ),
            started,
        )
    except ValueError as exc:
        return _with_elapsed(
            _empty_result(
                "error",
                model=model,
                last_error=f"configuration error: {exc}",
                attempts=0,
                endpoint=endpoint,
                api_mode=mode,
            ),
            started,
        )
    except TimeoutError as exc:
        return _with_elapsed(
            _empty_result(
                "error",
                model=model,
                last_error=f"timeout: {exc}",
                attempts=1,
                endpoint=endpoint,
                api_mode=mode,
            ),
            started,
        )
    except (OSError, http.client.HTTPException) as exc:
        return _with_elapsed(
            _empty_result(
                "error",
                model=model,
                last_error=f"network error: {type(exc).__name__}: {exc}",
                attempts=1,
                endpoint=endpoint,
                api_mode=mode,
            ),
            started,
        )


def _post_multipart_transcription(
    audio_path: Path,
    *,
    endpoint: str,
    mode: str,
    fields: list[tuple[str, str]],
    timeout: float,
    api_key: str,
    duration_seconds: float | None,
    model: str,
) -> dict:
    content_type = mimetypes.guess_type(audio_path.name)[0] or "application/octet-stream"
    boundary = f"----MarrowASR{secrets.token_hex(16)}"
    with _MultipartStream(
        "file",
        audio_path,
        file_content_type=content_type,
        fields=fields,
        boundary=boundary,
    ) as stream:
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(stream.content_length),
            "Accept": "application/json",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        status, reason, _resp_headers, body = _http_request(
            "POST", endpoint, headers=headers, body=stream, timeout=timeout
        )
    return _parse_asr_response(
        status,
        reason,
        body,
        mode=mode,
        endpoint=endpoint,
        duration_seconds=duration_seconds,
        configured_model=model,
    )


def _parse_asr_response(
    status: int,
    reason: str,
    body: bytes,
    *,
    mode: str,
    endpoint: str,
    duration_seconds: float | None,
    configured_model: str,
) -> dict:
    if status < 200 or status >= 300:
        preview = body[:300].decode("utf-8", errors="replace").strip()
        return _empty_result(
            "error",
            model=configured_model,
            last_error=f"HTTP {status} {reason}: {preview}",
            attempts=1,
            endpoint=endpoint,
            api_mode=mode,
        )
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError as exc:
        return _empty_result(
            "error",
            model=configured_model,
            last_error=f"invalid JSON response: {exc}",
            attempts=1,
            endpoint=endpoint,
            api_mode=mode,
        )
    if not isinstance(data, dict):
        return _empty_result(
            "error",
            model=configured_model,
            last_error="ASR response was not a JSON object",
            attempts=1,
            endpoint=endpoint,
            api_mode=mode,
        )
    if data.get("error") and not any(
        key in data for key in ("text", "segments", "transcription", "choices")
    ):
        return _empty_result(
            "error",
            model=configured_model,
            last_error=f"ASR server error: {data.get('error')}",
            attempts=1,
            endpoint=endpoint,
            api_mode=mode,
        )
    try:
        language, full_text, segments, estimated = _extract_transcript_from_json(
            mode, data, duration_seconds
        )
    except ValueError as exc:
        return _empty_result(
            "error",
            model=configured_model,
            last_error=str(exc),
            attempts=1,
            endpoint=endpoint,
            api_mode=mode,
        )
    result_model = _clean_text(data.get("model")) or configured_model
    return {
        "status": "ok",
        "model": result_model,
        "language": language,
        "full_text": full_text,
        "segments": segments,
        "timestamps_estimated": estimated,
        "attempts": 1,
        "last_error": None,
        "endpoint": endpoint,
        "api_mode": mode,
    }


def transcribe_audio(audio_path, duration_seconds=None, progress_cb=None) -> dict:
    """Transcribe ``audio_path`` using the configured llama.cpp adapter.

    Returns a normalized dictionary; transport/HTTP/config failures are
    reported as ``status="error"`` rather than raised.  Files larger than
    ``ASR_MAX_FILE_MB`` are marked ``status="too_large"`` without any request
    unless ffmpeg chunking is enabled and available.
    """
    started = time.monotonic()
    config.sync_ai_runtime()
    mode = _clean_text(config.ASR_API_MODE).lower() or "openai"
    model = _clean_text(config.ASR_MODEL)
    base_url = str(config.ASR_BASE_URL or "").strip().rstrip("/")
    api_key = str(config.ASR_API_KEY or "")
    timeout = float(config.ASR_TIMEOUT_SECONDS or 600)
    path = Path(audio_path)

    if mode not in ("openai", "whisper_cpp", "llama_chat"):
        return _empty_result(
            "error",
            model=model,
            last_error=f"unsupported ASR_API_MODE: {mode!r}",
            attempts=0,
            api_mode=mode,
        )
    try:
        if not path.is_file():
            return _empty_result(
                "error",
                model=model,
                last_error=f"audio file not found: {path}",
                attempts=0,
                api_mode=mode,
            )
        file_size = path.stat().st_size
    except OSError as exc:
        return _empty_result(
            "error",
            model=model,
            last_error=f"cannot read audio file: {exc}",
            attempts=0,
            api_mode=mode,
        )

    max_bytes = int(config.ASR_MAX_FILE_MB) * 1024 * 1024
    chunk_seconds = int(config.ASR_CHUNK_SECONDS or 0)
    ffmpeg_bin = shutil.which("ffmpeg") if chunk_seconds > 0 else None

    if chunk_seconds > 0 and ffmpeg_bin:
        tmpdir = None
        try:
            tmpdir, chunks = _chunk_audio_with_ffmpeg(path, chunk_seconds, ffmpeg_bin)
        except Exception as exc:  # noqa: BLE001 - ffmpeg errors are non-fatal
            if file_size > max_bytes:
                return _empty_result(
                    "error",
                    model=model,
                    last_error=f"ffmpeg chunking failed: {exc}",
                    attempts=0,
                    api_mode=mode,
                )
            chunks = []
        if chunks:
            chunk_total = len(chunks)
            _notify_progress(progress_cb, "transcribing", 0, chunk_total)
            try:
                all_segments: list[dict] = []
                texts: list[str] = []
                language = ""
                result_model = model
                estimated = False
                endpoint = ""
                attempts = 0
                offset = 0.0
                for chunk_idx, (chunk_path, chunk_duration) in enumerate(chunks, 1):
                    result = _transcribe_file(
                        chunk_path,
                        duration_seconds=chunk_duration,
                        mode=mode,
                        base_url=base_url,
                        timeout=timeout,
                        model=model,
                        api_key=api_key,
                    )
                    attempts += int(result.get("attempts") or 0)
                    endpoint = result.get("endpoint") or endpoint
                    if result.get("status") != "ok":
                        _notify_progress(
                            progress_cb, "transcribing", chunk_idx - 1, chunk_total
                        )
                        failed = {
                            **result,
                            "attempts": attempts,
                            "last_error": (
                                f"chunk transcription failed: {result.get('last_error')}"
                            ),
                        }
                        failed["elapsed_seconds"] = round(
                            max(0.0, time.monotonic() - started), 3
                        )
                        return failed
                    _notify_progress(
                        progress_cb, "transcribing", chunk_idx, chunk_total
                    )
                    result_model = result.get("model") or result_model
                    language = language or result.get("language") or ""
                    texts.append(result.get("full_text") or "")
                    estimated = estimated or bool(result.get("timestamps_estimated"))
                    for segment in result.get("segments") or []:
                        shifted = dict(segment)
                        shifted["start"] = round(float(segment.get("start", 0.0)) + offset, 3)
                        shifted["end"] = round(float(segment.get("end", 0.0)) + offset, 3)
                        all_segments.append(shifted)
                    chunk_end = 0.0
                    if result.get("segments"):
                        chunk_end = max(
                            float(seg.get("end", 0.0))
                            for seg in result["segments"]
                        )
                    offset += max(float(chunk_duration), chunk_end)
                for index, segment in enumerate(all_segments):
                    segment["id"] = index
                return {
                    "status": "ok",
                    "model": result_model,
                    "language": language,
                    "full_text": " ".join(t for t in texts if t).strip(),
                    "segments": all_segments,
                    "timestamps_estimated": estimated,
                    "attempts": attempts,
                    "last_error": None,
                    "endpoint": endpoint,
                    "api_mode": mode,
                    "elapsed_seconds": round(
                        max(0.0, time.monotonic() - started), 3
                    ),
                }
            finally:
                if tmpdir:
                    shutil.rmtree(tmpdir, ignore_errors=True)

    if file_size > max_bytes:
        limit_mb = int(config.ASR_MAX_FILE_MB)
        return _empty_result(
            "too_large",
            model=model,
            last_error=(
                f"audio file is {file_size} bytes, exceeding ASR_MAX_FILE_MB={limit_mb}"
            ),
            attempts=0,
            api_mode=mode,
        )

    _notify_progress(progress_cb, "transcribing", 0, 1)
    result = _transcribe_file(
        path,
        duration_seconds=duration_seconds,
        mode=mode,
        base_url=base_url,
        timeout=timeout,
        model=model,
        api_key=api_key,
    )
    _notify_progress(progress_cb, "transcribing", 1, 1)
    if isinstance(result, dict):
        result = dict(result)
        result["elapsed_seconds"] = round(max(0.0, time.monotonic() - started), 3)
    return result


# --------------------------------------------------------------------------
# Transcript summarization
# --------------------------------------------------------------------------


def _format_timestamp(seconds: float) -> str:
    total = max(0, int(float(seconds)))
    minutes = total // 60
    remainder = total % 60
    return f"{minutes:02d}:{remainder:02d}"


def _format_transcript_line(segment: dict) -> str:
    text = _clean_text(segment.get("text"))
    if not text:
        return ""
    start = _to_float(segment.get("start")) or 0.0
    return f"[{_format_timestamp(start)}] {text}"


def _format_transcript(segments: list[dict]) -> str:
    lines = []
    for segment in segments:
        line = _format_transcript_line(segment)
        if line:
            lines.append(line)
    return "\n".join(lines)


def _normalize_transcript_input(segments) -> list[dict]:
    normalized: list[dict] = []
    for index, item in enumerate(segments or []):
        if not isinstance(item, dict):
            continue
        text = _clean_text(item.get("text"))
        if not text:
            continue
        start = _to_float(item.get("start"))
        end = _to_float(item.get("end"))
        start = 0.0 if start is None else max(0.0, start)
        end = start if end is None else max(start, end)
        normalized.append(
            {"id": int(_to_float(item.get("id")) or index), "start": start, "end": end, "text": text}
        )
    normalized.sort(key=lambda seg: (seg["start"], seg["id"]))
    return normalized


def _episode_duration(segments: list[dict], episode_meta: dict | None) -> float:
    meta = episode_meta if isinstance(episode_meta, dict) else {}
    duration = _to_float(
        meta.get("duration_seconds")
        if meta.get("duration_seconds") is not None
        else meta.get("duration")
    )
    if duration is not None and duration > 0:
        return duration
    if segments:
        return max(float(segment.get("end") or 0.0) for segment in segments)
    return 0.0


def _split_transcript_chunks(segments: list[dict], max_chars: int) -> list[list[dict]]:
    if not segments:
        return []
    chunks: list[list[dict]] = []
    current: list[dict] = []
    current_chars = 0
    current_start: float | None = None
    char_budget = max(500, int(max_chars))
    for segment in segments:
        line = _format_transcript_line(segment)
        if not line:
            continue
        line_len = len(line) + 1
        if len(line) > char_budget:
            # Split an unusually long single segment into bounded pieces.
            text = segment["text"]
            pieces = [
                text[i:i + char_budget]
                for i in range(0, len(text), char_budget)
            ]
            for piece in pieces:
                piece_seg = dict(segment)
                piece_seg["text"] = piece
                piece_line = _format_transcript_line(piece_seg)
                if current and current_chars + len(piece_line) + 1 > char_budget:
                    chunks.append(current)
                    current = []
                    current_chars = 0
                current.append(piece_seg)
                current_chars += len(piece_line) + 1
                current_start = current_start if current_start is not None else segment["start"]
            continue
        start = float(segment.get("start") or 0.0)
        new_window = current_start is not None and (start - current_start) >= 1200.0
        if current and (current_chars + line_len > char_budget or new_window):
            chunks.append(current)
            current = []
            current_chars = 0
            current_start = None
        current.append(segment)
        current_chars += line_len
        if current_start is None:
            current_start = start
    if current:
        chunks.append(current)
    return chunks


def _parse_models_payload(data) -> tuple[list[str], str]:
    models: list[str] = []
    served_model = ""
    if not isinstance(data, dict):
        return models, served_model

    def _collect(raw) -> None:
        if not isinstance(raw, list):
            return
        for item in raw:
            candidate = ""
            if isinstance(item, str):
                candidate = item.strip()
            elif isinstance(item, dict):
                candidate = str(
                    item.get("id") or item.get("name") or item.get("model") or ""
                ).strip()
            if candidate and candidate not in models:
                models.append(candidate)

    _collect(data.get("data"))
    _collect(data.get("models"))
    top_model = data.get("model")
    if isinstance(top_model, str) and top_model.strip():
        served_model = top_model.strip()
    elif isinstance(top_model, dict):
        served_model = str(
            top_model.get("id") or top_model.get("name") or ""
        ).strip()
    if served_model and served_model not in models:
        models.append(served_model)
    if not served_model and models:
        served_model = models[0]
    return models, served_model


def _probe_service(base_url: str, api_key: str, timeout: float, model: str = "") -> dict:
    """Non-destructive reachability probe for an OpenAI-compatible service."""
    base = str(base_url or "").strip().rstrip("/")
    result = {
        "ok": False,
        "configured": bool(base),
        "url": base,
        "endpoint": "",
        "status": None,
        "reachable": False,
        "model": model or "",
        "served_model": "",
        "models": [],
        "api_key_configured": bool(api_key),
        "error": None,
    }
    if not base:
        result["error"] = "Base URL is not configured."
        return result
    try:
        _validate_ai_url(base)
    except Exception as exc:  # noqa: BLE001 - probe reports failures
        result["error"] = str(exc)
        return result
    errors = []
    for path in ("/v1/models", "/health"):
        try:
            endpoint = _api_url(base, path)
        except ValueError as exc:
            result["error"] = str(exc)
            return result
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            status, reason, _headers, body = _http_request(
                "GET", endpoint, headers=headers, timeout=timeout
            )
        except Exception as exc:  # noqa: BLE001 - probe reports failures
            errors.append(f"{path}: {type(exc).__name__}: {exc}")
            continue
        result["endpoint"] = endpoint
        result["status"] = status
        result["reachable"] = True
        if 200 <= status < 300:
            result["ok"] = True
            result["error"] = None
            try:
                data = json.loads(body.decode("utf-8", errors="replace"))
            except (ValueError, UnicodeDecodeError):
                data = None
            models, served_model = _parse_models_payload(data)
            result["models"] = models
            if served_model:
                result["served_model"] = served_model
            return result
        result["error"] = f"HTTP {status} {reason}".strip()
        if status in (401, 403):
            return result
    result["error"] = "; ".join(errors) if errors else (result["error"] or "Unreachable")
    return result


def discover_models(
    base_url: str, api_key: str = "", *, timeout: float = 5.0, kind: str = "llm"
) -> dict:
    """Discover served models via ``/v1/models`` with health fallbacks."""
    config.sync_ai_runtime()
    base = str(base_url or "").strip().rstrip("/")
    result = {
        "ok": False,
        "reachable": False,
        "status": None,
        "endpoint": "",
        "models": [],
        "served_model": "",
        "error": None,
    }
    if not base:
        result["error"] = "Base URL is not configured."
        return result
    try:
        endpoint = _api_url(base, "/v1/models")
    except ValueError as exc:
        result["error"] = str(exc)
        return result
    allow_private = _ai_allow_private()
    try:
        _validate_ai_url(endpoint)
    except Exception as exc:  # noqa: BLE001 - discovery reports failures
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def _fetch(target: str):
        return security.safe_fetch_url(
            target,
            timeout=float(timeout),
            max_bytes=2 * 1024 * 1024,
            headers=headers,
            allow_loopback=allow_private,
            allow_private=allow_private,
            max_redirects=0,
        )

    try:
        res = _fetch(endpoint)
    except Exception as exc:  # noqa: BLE001 - discovery reports failures
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    result["endpoint"] = endpoint
    result["status"] = res.status
    result["reachable"] = True
    if 200 <= res.status < 300:
        result["ok"] = True
        try:
            data = json.loads(res.body.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError):
            data = None
        models, served_model = _parse_models_payload(data)
        result["models"] = models
        result["served_model"] = served_model
        return result
    if res.status in (404, 405):
        first_status = res.status
        last_error = result["error"]
        for path in ("/health", "/props"):
            try:
                fallback_endpoint = _api_url(base, path)
                fb = _fetch(fallback_endpoint)
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                continue
            result["endpoint"] = fallback_endpoint
            result["status"] = fb.status
            result["reachable"] = True
            if 200 <= fb.status < 300:
                result["ok"] = True
                result["error"] = None
                try:
                    data = json.loads(fb.body.decode("utf-8", errors="replace"))
                except (ValueError, UnicodeDecodeError):
                    data = None
                models, served_model = _parse_models_payload(data)
                result["models"] = models
                result["served_model"] = served_model
                return result
            last_error = f"HTTP {fb.status}"
            if fb.status in (401, 403):
                break
        result["error"] = last_error or f"HTTP {first_status}"
        return result
    result["error"] = f"HTTP {res.status}"
    return result


def probe_asr() -> dict:
    """Lightweight non-destructive ASR service probe."""
    config.sync_ai_runtime()
    base = str(config.ASR_BASE_URL or "").strip().rstrip("/")
    try:
        timeout = max(0.5, min(float(config.ASR_TIMEOUT_SECONDS or 5), 5.0))
    except (TypeError, ValueError):
        timeout = 5.0
    out = _probe_service(
        base, str(config.ASR_API_KEY or ""), timeout, _clean_text(config.ASR_MODEL)
    )
    out["kind"] = "asr"
    out["mode"] = str(config.ASR_API_MODE or "openai")
    return out


def probe_llm() -> dict:
    """Lightweight non-destructive LLM service probe."""
    config.sync_ai_runtime()
    base = str(config.LLM_BASE_URL or "").strip().rstrip("/")
    try:
        timeout = max(0.5, min(float(config.LLM_TIMEOUT_SECONDS or 5), 5.0))
    except (TypeError, ValueError):
        timeout = 5.0
    out = _probe_service(
        base, str(config.LLM_API_KEY or ""), timeout, _clean_text(config.LLM_MODEL)
    )
    out["kind"] = "llm"
    return out


def _call_llm(messages: list[dict]) -> tuple[str, str]:
    base_url = str(config.LLM_BASE_URL or "").strip().rstrip("/")
    if not base_url:
        raise RuntimeError("LLM_BASE_URL is not configured")
    endpoint = _api_url(base_url, "/v1/chat/completions")
    model = _clean_text(config.LLM_MODEL)
    api_key = str(config.LLM_API_KEY or "")
    timeout = float(config.LLM_TIMEOUT_SECONDS or 120)
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "stream": False,
    }
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    status, reason, _headers, body = _http_request(
        "POST",
        endpoint,
        headers=headers,
        body=json.dumps(payload).encode("utf-8"),
        timeout=timeout,
    )
    if status < 200 or status >= 300:
        preview = body[:300].decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"LLM HTTP {status} {reason}: {preview}")
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RuntimeError(f"LLM invalid JSON envelope: {exc}") from exc
    if not isinstance(data, dict):
        raise TypeError("LLM response was not a JSON object")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("LLM response had no choices")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = "\n".join(
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in content
        )
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("LLM response message was empty")
    response_model = _clean_text(data.get("model")) or model
    return content.strip(), response_model


def _load_json_or_none(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _parse_json_response(text: str, *, allow_list: bool = False):
    stripped = text.strip()
    if not stripped:
        return None
    fenced = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.IGNORECASE)
    fenced = re.sub(r"\s*```$", "", fenced).strip()
    for candidate in (fenced, stripped):
        parsed = _load_json_or_none(candidate)
        if isinstance(parsed, dict) or (allow_list and isinstance(parsed, list)):
            return parsed
    starts = [i for i in (stripped.find("{"), stripped.find("[")) if i >= 0] if allow_list else [stripped.find("{")]
    starts = [i for i in starts if i >= 0]
    if starts:
        start = min(starts)
        ends = [stripped.rfind("}")]
        if allow_list:
            ends.append(stripped.rfind("]"))
        end = max(ends)
        if 0 <= start < end:
            parsed = _load_json_or_none(stripped[start : end + 1])
            if isinstance(parsed, dict) or (allow_list and isinstance(parsed, list)):
                return parsed
    return None


def _extract_json_object(text: str) -> dict:
    stripped = _clean_text(text)
    if not stripped:
        raise ValueError("empty LLM response")
    parsed = _parse_json_response(text, allow_list=False)
    if isinstance(parsed, dict):
        return parsed
    raise ValueError("LLM response did not contain a JSON object")


def _validate_digest(data: dict, duration_seconds: float) -> dict:
    if not isinstance(data, dict):
        raise TypeError("digest is not a JSON object")
    summary = data.get("executive_summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("executive_summary is missing or empty")
    raw_takeaways = data.get("takeaways")
    if not isinstance(raw_takeaways, list) or not raw_takeaways:
        raise ValueError("takeaways must be a non-empty list")
    takeaways: list[str] = []
    for item in raw_takeaways:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("takeaways must contain non-empty strings")
        takeaways.append(_clean_text(item))
    raw_highlights = data.get("highlights")
    if not isinstance(raw_highlights, list) or not raw_highlights:
        raise ValueError("highlights must be a non-empty list")
    highlights: list[dict] = []
    for item in raw_highlights:
        if not isinstance(item, dict):
            raise TypeError("highlight is not an object")
        start = _to_float(item.get("start_sec"))
        end = _to_float(item.get("end_sec"))
        if start is None or end is None:
            raise ValueError("highlight timestamps must be numeric")
        if start < 0 or end < 0 or end < start:
            raise ValueError("highlight timestamps are invalid")
        if duration_seconds > 0 and (
            start > duration_seconds + 1e-6 or end > duration_seconds + 1e-6
        ):
            raise ValueError("highlight timestamp is outside episode duration")
        title = item.get("title")
        highlight_summary = item.get("summary")
        quote = item.get("quote")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("highlight title is missing")
        if not isinstance(highlight_summary, str) or not highlight_summary.strip():
            raise ValueError("highlight summary is missing")
        if not isinstance(quote, str):
            raise TypeError("highlight quote must be a string")
        highlights.append(
            {
                "start_sec": float(start),
                "end_sec": float(end),
                "title": _clean_text(title),
                "summary": _clean_text(highlight_summary),
                "quote": _clean_text(quote),
            }
        )
    return {
        "executive_summary": _clean_text(summary),
        "takeaways": takeaways,
        "highlights": highlights,
    }


def _trim_text(text: str, limit: int) -> str:
    text = _clean_text(text)
    if len(text) <= limit:
        return text
    trimmed = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return trimmed or text[:limit]


def _extractive_digest(
    segments: list[dict], episode_meta: dict | None
) -> dict:
    duration = _episode_duration(segments, episode_meta)
    all_text = " ".join(segment["text"] for segment in segments if segment.get("text"))
    all_text = _clean_text(all_text)
    sentences = [
        sentence.strip()
        for sentence in re.split(r"(?<=[.!?])\s+", all_text)
        if sentence.strip()
    ]

    if sentences:
        summary_parts = sentences[:3]
        executive_summary = _clean_text(" ".join(summary_parts))
        if len(executive_summary) > 700:
            executive_summary = _trim_text(executive_summary, 700)
    elif all_text:
        executive_summary = _trim_text(all_text, 500)
    else:
        executive_summary = "Transcript unavailable for this episode."

    takeaway_pool = sentences or ([all_text] if all_text else [])
    takeaways: list[str] = []
    if takeaway_pool:
        if len(takeaway_pool) <= 4:
            selected = takeaway_pool
        else:
            selected = [
                takeaway_pool[0],
                takeaway_pool[len(takeaway_pool) // 3],
                takeaway_pool[(2 * len(takeaway_pool)) // 3],
                takeaway_pool[-1],
            ]
        for item in selected:
            trimmed = _trim_text(item, 180)
            if trimmed and trimmed not in takeaways:
                takeaways.append(trimmed)
            if len(takeaways) >= 5:
                break
    if not takeaways:
        takeaways = ["Show notes only; transcript unavailable."]

    highlights: list[dict] = []
    if segments:
        if len(segments) <= 4:
            indices = list(range(len(segments)))
        else:
            indices = sorted(
                {
                    round(i * (len(segments) - 1) / 3)
                    for i in range(4)
                }
            )
        for index in indices:
            segment = segments[index]
            text = _clean_text(segment.get("text"))
            if not text:
                continue
            start = max(0.0, float(segment.get("start") or 0.0))
            end = max(start, float(segment.get("end") or start))
            if duration > 0:
                start = min(start, duration)
                end = min(max(end, start), duration)
            quote = _trim_text(text, 280)
            title = _trim_text(text, 70)
            if not title:
                title = f"Excerpt at {_format_timestamp(start)}"
            highlights.append(
                {
                    "start_sec": start,
                    "end_sec": end,
                    "title": title,
                    "summary": _trim_text(text, 220),
                    "quote": quote,
                }
            )
    return {
        "status": "degraded",
        "model": "extractive",
        "generated_at": storage.now_iso(),
        "executive_summary": executive_summary,
        "takeaways": takeaways,
        "highlights": highlights,
    }


def _episode_prompt_context(episode_meta: dict | None) -> str:
    meta = episode_meta if isinstance(episode_meta, dict) else {}
    show = _clean_text(meta.get("show_title") or meta.get("source"))
    title = _clean_text(
        meta.get("episode_title") or meta.get("title") or meta.get("episodeTitle")
    )
    parts = []
    if show:
        parts.append(f"Show: {show}")
    if title:
        parts.append(f"Episode: {title}")
    return "; ".join(parts)


def summarize_transcript(segments, episode_meta, *, raise_on_error: bool = False) -> dict:
    """Produce a structured digest from timestamped segments.

    Uses ``LLM_BASE_URL`` when configured and falls back deterministically to a
    stdlib extractive summary (``status="degraded"``) on any error or invalid
    response unless ``raise_on_error`` is true.
    """
    config.sync_ai_runtime()
    normalized = _normalize_transcript_input(segments)
    meta = episode_meta if isinstance(episode_meta, dict) else {}
    duration = _episode_duration(normalized, meta)
    try:
        formatted = _format_transcript(normalized)
        if not formatted.strip():
            raise ValueError("transcript has no text")
        max_chars = max(500, int(config.LLM_MAX_INPUT_CHARS or 48000))
        context = _episode_prompt_context(meta)
        duration_hint = f"Episode duration: {int(duration)} seconds." if duration > 0 else ""

        if len(formatted) > max_chars:
            chunks = _split_transcript_chunks(normalized, max_chars)
            if len(chunks) <= 1:
                # Formatted text exceeded budget due to long lines already split;
                # if still one chunk, compress to fit.
                formatted = formatted[:max_chars]
            else:
                notes: list[str] = []
                for index, chunk in enumerate(chunks, start=1):
                    chunk_text = _format_transcript(chunk)
                    map_prompt = (
                        "You are summarizing part of a podcast transcript for a later "
                        "final digest. Keep key facts, arguments, and important "
                        f"timestamps. Part {index} of {len(chunks)}.\n"
                        f"{context}\n\nTRANSCRIPT:\n{chunk_text}"
                    )
                    note, _model = _call_llm(
                        [
                            {
                                "role": "system",
                                "content": (
                                    "Summarize podcast transcript chunks concisely, "
                                    "preserving the most important details and timestamps."
                                ),
                            },
                            {"role": "user", "content": map_prompt},
                        ]
                    )
                    notes.append(_trim_text(note, max(1000, max_chars // max(1, len(chunks)))))
                combined_notes = "\n\n".join(notes)
                if len(combined_notes) > max_chars:
                    combined_notes = combined_notes[:max_chars]
                formatted = (
                    "CHUNK SUMMARIES:\n"
                    + combined_notes
                )
                context = f"{context} (map-reduced from {len(chunks)} chunks)".strip()

        final_prompt = (
            "Create a structured digest of the podcast episode. Return ONLY a JSON "
            "object with exactly these fields:\n"
            '{"executive_summary": "3-5 sentence summary", '
            '"takeaways": ["3-5 concise takeaways"], '
            '"highlights": [{"start_sec": 0.0, "end_sec": 10.0, '
            '"title": "...", "summary": "...", "quote": "..."}]}\n'
            "All highlight timestamps must be within the episode duration."
            f"\n{context}\n{duration_hint}\n\nTRANSCRIPT:\n{formatted}"
        )
        if normalized:
            last_end = max(float(segment.get("end") or 0.0) for segment in normalized)
            if last_end > 0:
                final_prompt += f"\nLast transcript timestamp: {last_end:.2f} seconds."
        content, response_model = _call_llm(
            [
                {
                    "role": "system",
                    "content": (
                        "You are an editor producing a faithful podcast digest. "
                        "Reply with valid JSON only."
                    ),
                },
                {"role": "user", "content": final_prompt},
            ]
        )
        parsed = _extract_json_object(content)
        digest = _validate_digest(parsed, duration)
        return {
            "status": "ok",
            "model": response_model,
            "generated_at": storage.now_iso(),
            **digest,
        }
    except Exception:  # noqa: BLE001 - any failure degrades safely unless caller opted in
        if raise_on_error:
            raise
        return _extractive_digest(normalized, meta)
