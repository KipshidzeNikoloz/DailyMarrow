"""Offline tests for ``asr_client`` using local loopback mock servers."""

from __future__ import annotations

import base64
import contextlib
import http.server
import itertools
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from unittest import mock

import asr_client
import auth
import config
import storage

CONFIG_ATTRS = (
    "ASR_BASE_URL",
    "ASR_API_MODE",
    "ASR_MODEL",
    "ASR_API_KEY",
    "ASR_TIMEOUT_SECONDS",
    "ASR_MAX_FILE_MB",
    "ASR_CHUNK_SECONDS",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_TIMEOUT_SECONDS",
    "LLM_MAX_INPUT_CHARS",
)


def send_json(handler, data, status=200):
    raw = json.dumps(data).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
        handler.wfile.write(raw)


def send_raw(handler, raw: bytes | str, status=200, content_type="application/json"):
    if isinstance(raw, str):
        raw = raw.encode()
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
        handler.wfile.write(raw)


class MockServer:
    def __init__(self, responder):
        self.responder = responder
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                record = {
                    "method": "POST",
                    "path": self.path,
                    "headers": {key.lower(): value for key, value in self.headers.items()},
                    "body": body,
                }
                with outer.lock:
                    outer.requests.append(record)
                outer.responder(outer, self, record)

            def do_GET(self):
                record = {
                    "method": "GET",
                    "path": self.path,
                    "headers": {key.lower(): value for key, value in self.headers.items()},
                    "body": b"",
                }
                with outer.lock:
                    outer.requests.append(record)
                outer.responder(outer, self, record)

            def log_message(self, format, *args):
                return

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        return False

    def post_requests(self, path_contains: str = "") -> list[dict]:
        return [
            request
            for request in self.requests
            if request["method"] == "POST" and path_contains in request["path"]
        ]


def parse_multipart(content_type: str, body: bytes) -> tuple[dict, dict]:
    match = re.search(r"boundary=([^;]+)", content_type)
    if not match:
        raise AssertionError(f"no multipart boundary in {content_type!r}")
    boundary = match.group(1).strip().strip('"').encode()
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in body.split(b"--" + boundary):
        if not part or part in (b"--", b"--\r\n"):
            continue
        if part.startswith(b"--"):
            continue
        part = part.lstrip(b"\r\n")
        header_block, sep, payload = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        headers_text = header_block.decode("utf-8", errors="replace")
        name_match = re.search(r'name="([^"]+)"', headers_text)
        if not name_match:
            continue
        name = name_match.group(1)
        filename_match = re.search(r'filename="([^"]+)"', headers_text)
        if filename_match:
            files[name] = (filename_match.group(1), payload)
        else:
            fields[name] = payload.decode("utf-8", errors="replace")
    return fields, files


def chat_response(content: str, model: str = "qwen-test") -> dict:
    return {
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": content}}],
    }


class AsrClientTestCase(unittest.TestCase):
    def setUp(self):
        self._saved = {name: getattr(config, name) for name in CONFIG_ATTRS}
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        self.audio_path = self.tmpdir / "episode.mp3"
        self.audio_bytes = b"ID3FAKEAUDIO-CONTENT-" + b"x" * 1024
        self.audio_path.write_bytes(self.audio_bytes)

        config.ASR_BASE_URL = ""
        config.ASR_API_MODE = "openai"
        config.ASR_MODEL = ""
        config.ASR_API_KEY = ""
        config.ASR_TIMEOUT_SECONDS = 5
        config.ASR_MAX_FILE_MB = 200
        config.ASR_CHUNK_SECONDS = 0
        config.LLM_BASE_URL = ""
        config.LLM_MODEL = ""
        config.LLM_API_KEY = ""
        config.LLM_TIMEOUT_SECONDS = 5
        config.LLM_MAX_INPUT_CHARS = 48000

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(config, name, value)
        self._tmp.cleanup()

    # ---- transcription adapters -----------------------------------------

    def test_openai_mode_streams_multipart_and_normalizes(self):
        seen: dict = {}

        def responder(server, handler, request):
            fields, files = parse_multipart(
                request["headers"].get("content-type", ""), request["body"]
            )
            seen["path"] = request["path"]
            seen["auth"] = request["headers"].get("authorization")
            seen["fields"] = fields
            seen["files"] = files
            seen["content_length"] = request["headers"].get("content-length")
            send_json(
                handler,
                {
                    "text": "Hello world. More words.",
                    "language": "en",
                    "model": "whisper-large-v3-turbo",
                    "segments": [
                        {"start": 0.0, "end": 2.5, "text": " Hello world. "},
                        {"start": 2.5, "end": 4.0, "text": "More words."},
                    ],
                },
            )

        with MockServer(responder) as server:
            config.ASR_BASE_URL = server.base_url
            config.ASR_API_MODE = "openai"
            config.ASR_MODEL = "whisper-large-v3-turbo"
            config.ASR_API_KEY = "asr-secret"
            result = asr_client.transcribe_audio(self.audio_path, duration_seconds=10)
            requests = server.post_requests()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["model"], "whisper-large-v3-turbo")
        self.assertEqual(result["language"], "en")
        self.assertEqual(result["full_text"], "Hello world. More words.")
        self.assertFalse(result["timestamps_estimated"])
        self.assertEqual(result["attempts"], 1)
        self.assertIsNone(result["last_error"])
        self.assertEqual(
            [(seg["id"], seg["start"], seg["end"], seg["text"]) for seg in result["segments"]],
            [
                (0, 0.0, 2.5, "Hello world."),
                (1, 2.5, 4.0, "More words."),
            ],
        )
        self.assertTrue(result["endpoint"].endswith("/v1/audio/transcriptions"))
        self.assertEqual(seen["path"], "/v1/audio/transcriptions")
        self.assertEqual(seen["auth"], "Bearer asr-secret")
        self.assertEqual(seen["fields"]["model"], "whisper-large-v3-turbo")
        self.assertEqual(seen["fields"]["response_format"], "verbose_json")
        self.assertEqual(seen["fields"]["timestamp_granularities[]"], "segment")
        self.assertEqual(seen["files"]["file"][0], "episode.mp3")
        self.assertEqual(seen["files"]["file"][1], self.audio_bytes)
        self.assertEqual(len(requests), 1)
        self.assertEqual(int(seen["content_length"]), len(requests[0]["body"]))

    def test_openai_text_only_synthesizes_coarse_segments(self):
        def responder(server, handler, request):
            send_json(
                handler,
                {"text": "First sentence. Second sentence is longer. Third sentence."},
            )

        with MockServer(responder) as server:
            config.ASR_BASE_URL = server.base_url
            config.ASR_API_MODE = "openai"
            result = asr_client.transcribe_audio(self.audio_path, duration_seconds=30)

        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["timestamps_estimated"])
        segments = result["segments"]
        self.assertGreaterEqual(len(segments), 2)
        self.assertEqual(segments[0]["start"], 0.0)
        self.assertAlmostEqual(segments[-1]["end"], 30.0, places=3)
        for previous, current in itertools.pairwise(segments):
            self.assertLessEqual(previous["end"], current["start"] + 1e-6)
        self.assertEqual(
            " ".join(segment["text"] for segment in segments),
            "First sentence. Second sentence is longer. Third sentence.",
        )
        self.assertEqual([seg["id"] for seg in segments], list(range(len(segments))))

    def test_whisper_cpp_offsets_ms_normalization(self):
        seen: dict = {}

        def responder(server, handler, request):
            fields, files = parse_multipart(
                request["headers"].get("content-type", ""), request["body"]
            )
            seen["path"] = request["path"]
            seen["fields"] = fields
            seen["file"] = files.get("file", ("", b""))
            send_json(
                handler,
                {
                    "language": "en",
                    "transcription": [
                        {
                            "text": " One ",
                            "offsets": {"from": 0, "to": 1500},
                            "timestamps": {"from": "00:00:00,000", "to": "00:00:01,500"},
                        },
                        {
                            "text": "Two",
                            "offsets": {"from": 1500, "to": 3200},
                            "timestamps": {"from": "00:00:01,500", "to": "00:00:03,200"},
                        },
                    ],
                },
            )

        with MockServer(responder) as server:
            config.ASR_BASE_URL = server.base_url
            config.ASR_API_MODE = "whisper_cpp"
            config.ASR_MODEL = "ggml-whisper"
            result = asr_client.transcribe_audio(self.audio_path)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["model"], "ggml-whisper")
        self.assertEqual(result["language"], "en")
        self.assertEqual(result["full_text"], "One Two")
        self.assertEqual(
            [(seg["start"], seg["end"], seg["text"]) for seg in result["segments"]],
            [(0.0, 1.5, "One"), (1.5, 3.2, "Two")],
        )
        self.assertEqual(seen["path"], "/inference")
        self.assertEqual(seen["fields"]["response_format"], "verbose_json")
        self.assertEqual(seen["fields"]["temperature"], "0.0")
        self.assertEqual(seen["file"][1], self.audio_bytes)

    def test_llama_chat_mode_base64_input_audio(self):
        seen: dict = {}

        def responder(server, handler, request):
            payload = json.loads(request["body"].decode())
            seen["path"] = request["path"]
            seen["payload"] = payload
            seen["auth"] = request["headers"].get("authorization")
            content = json.dumps(
                {
                    "language": "en",
                    "full_text": "Chat transcript.",
                    "segments": [{"start": 0.0, "end": 3.0, "text": "Chat transcript."}],
                }
            )
            send_json(
                handler,
                {
                    "model": "audio-gguf",
                    "choices": [
                        {"message": {"role": "assistant", "content": f"```json\n{content}\n```"}}
                    ],
                },
            )

        with MockServer(responder) as server:
            config.ASR_BASE_URL = server.base_url
            config.ASR_API_MODE = "llama_chat"
            config.ASR_MODEL = "audio-gguf"
            config.ASR_API_KEY = "chat-secret"
            result = asr_client.transcribe_audio(self.audio_path, duration_seconds=10)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["model"], "audio-gguf")
        self.assertEqual(result["language"], "en")
        self.assertEqual(result["full_text"], "Chat transcript.")
        self.assertEqual(result["segments"][0]["start"], 0.0)
        self.assertEqual(result["segments"][0]["end"], 3.0)
        self.assertEqual(seen["path"], "/v1/chat/completions")
        self.assertEqual(seen["auth"], "Bearer chat-secret")
        content_blocks = seen["payload"]["messages"][0]["content"]
        audio_block = next(block for block in content_blocks if block["type"] == "input_audio")
        self.assertEqual(audio_block["input_audio"]["format"], "mp3")
        self.assertEqual(
            base64.b64decode(audio_block["input_audio"]["data"]), self.audio_bytes
        )

    def test_too_large_returns_without_request(self):
        big_file = self.tmpdir / "huge.mp3"
        big_file.write_bytes(b"z" * (1024 * 1024 + 10))
        requests: list = []

        def responder(server, handler, request):
            requests.append(request)
            send_json(handler, {"text": "should not happen"})

        with MockServer(responder) as server:
            config.ASR_BASE_URL = server.base_url
            config.ASR_API_MODE = "openai"
            config.ASR_MAX_FILE_MB = 1
            config.ASR_CHUNK_SECONDS = 0
            result = asr_client.transcribe_audio(big_file)

        self.assertEqual(result["status"], "too_large")
        self.assertEqual(result["segments"], [])
        self.assertEqual(result["attempts"], 0)
        self.assertIsNotNone(result["last_error"])
        self.assertIn("ASR_MAX_FILE_MB", result["last_error"])
        self.assertEqual(requests, [])

    def test_timeout_http_error_invalid_json_and_network_error(self):
        def timeout_responder(server, handler, request):
            time.sleep(0.8)
            send_json(handler, {"text": "late"})

        with MockServer(timeout_responder) as server:
            config.ASR_BASE_URL = server.base_url
            config.ASR_TIMEOUT_SECONDS = 0.25
            result = asr_client.transcribe_audio(self.audio_path)
        self.assertEqual(result["status"], "error")
        self.assertIn("timeout", result["last_error"].lower())
        self.assertEqual(result["attempts"], 1)

        def error_responder(server, handler, request):
            send_raw(handler, "server exploded", status=500, content_type="text/plain")

        with MockServer(error_responder) as server:
            config.ASR_BASE_URL = server.base_url
            config.ASR_TIMEOUT_SECONDS = 2
            result = asr_client.transcribe_audio(self.audio_path)
        self.assertEqual(result["status"], "error")
        self.assertIn("500", result["last_error"])

        def bad_json_responder(server, handler, request):
            send_raw(handler, "not-json", status=200, content_type="application/json")

        with MockServer(bad_json_responder) as server:
            config.ASR_BASE_URL = server.base_url
            result = asr_client.transcribe_audio(self.audio_path)
        self.assertEqual(result["status"], "error")
        self.assertIn("invalid JSON", result["last_error"])

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
        config.ASR_BASE_URL = f"http://127.0.0.1:{closed_port}"
        result = asr_client.transcribe_audio(self.audio_path)
        self.assertEqual(result["status"], "error")
        self.assertIn("network", result["last_error"].lower())

    def test_ffmpeg_chunking_offsets_segments(self):
        chunk_one = self.tmpdir / "chunk_00000.wav"
        chunk_two = self.tmpdir / "chunk_00001.wav"
        chunk_one.write_bytes(b"PART1")
        chunk_two.write_bytes(b"PART2")

        def responder(server, handler, request):
            _fields, files = parse_multipart(
                request["headers"].get("content-type", ""), request["body"]
            )
            data = files["file"][1]
            if data == b"PART1":
                send_json(
                    handler,
                    {
                        "text": "one",
                        "segments": [
                            {"start": 0.0, "end": 2.0, "text": "one"}
                        ],
                    },
                )
            else:
                send_json(
                    handler,
                    {
                        "text": "two",
                        "segments": [
                            {"start": 0.0, "end": 3.0, "text": "two"}
                        ],
                    },
                )

        def fake_chunker(path, chunk_seconds, ffmpeg_bin):
            return None, [(chunk_one, 5.0), (chunk_two, 4.0)]

        with MockServer(responder) as server:
            config.ASR_BASE_URL = server.base_url
            config.ASR_API_MODE = "openai"
            config.ASR_CHUNK_SECONDS = 60
            with (
                mock.patch.object(asr_client.shutil, "which", return_value="/usr/bin/ffmpeg"),
                mock.patch.object(asr_client, "_chunk_audio_with_ffmpeg", side_effect=fake_chunker),
            ):
                result = asr_client.transcribe_audio(self.audio_path, duration_seconds=9)
            requests = server.post_requests()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["full_text"], "one two")
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(
            [(seg["start"], seg["end"], seg["text"]) for seg in result["segments"]],
            [(0.0, 2.0, "one"), (5.0, 8.0, "two")],
        )
        self.assertEqual(len(requests), 2)

    # ---- transcript summarization ---------------------------------------

    def _sample_segments(self):
        return [
            {"id": 0, "start": 0.0, "end": 10.0, "text": "Welcome to the show. Today we discuss grid storage."},
            {"id": 1, "start": 300.0, "end": 320.0,
             "text": "Lithium packs hit a ceiling. Winter dunkelflaute economics matter."},
            {"id": 2, "start": 600.0, "end": 620.0, "text": "Interconnection queues are the bottleneck."},
            {"id": 3, "start": 900.0, "end": 920.0, "text": "Iron-air batteries target hundred hour storage."},
        ]

    def test_summarize_success_validates_json(self):
        seen: list[dict] = []
        digest_payload = {
            "executive_summary": "The episode explains grid storage limits and iron-air batteries.",
            "takeaways": [
                "Lithium-ion packs are cost-effective for short durations.",
                "Interconnection queues slow deployment.",
            ],
            "highlights": [
                {
                    "start_sec": 300.0,
                    "end_sec": 320.0,
                    "title": "Why 4-hour lithium hits a ceiling",
                    "summary": "Guest explains winter economics.",
                    "quote": "You cannot solve a long drought with four-hour packs.",
                }
            ],
        }

        def responder(server, handler, request):
            payload = json.loads(request["body"].decode())
            seen.append(
                {
                    "payload": payload,
                    "auth": request["headers"].get("authorization"),
                    "path": request["path"],
                }
            )
            send_json(
                handler,
                chat_response(json.dumps(digest_payload), model="qwen2.5-14b"),
            )

        with MockServer(responder) as server:
            config.LLM_BASE_URL = server.base_url
            config.LLM_MODEL = "qwen2.5-14b-instruct"
            config.LLM_API_KEY = "llm-secret"
            result = asr_client.summarize_transcript(
                self._sample_segments(),
                {
                    "show_title": "Catalyst",
                    "episode_title": "Grid storage",
                    "duration_seconds": 1800,
                },
            )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["model"], "qwen2.5-14b")
        self.assertEqual(result["executive_summary"], digest_payload["executive_summary"])
        self.assertEqual(result["takeaways"], digest_payload["takeaways"])
        self.assertEqual(len(result["highlights"]), 1)
        highlight = result["highlights"][0]
        self.assertEqual(highlight["start_sec"], 300.0)
        self.assertEqual(highlight["end_sec"], 320.0)
        self.assertEqual(highlight["title"], "Why 4-hour lithium hits a ceiling")
        self.assertEqual(highlight["quote"], digest_payload["highlights"][0]["quote"])
        self.assertTrue(result["generated_at"].endswith("Z"))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["path"], "/v1/chat/completions")
        self.assertEqual(seen[0]["auth"], "Bearer llm-secret")
        self.assertEqual(seen[0]["payload"]["model"], "qwen2.5-14b-instruct")
        prompt = seen[0]["payload"]["messages"][-1]["content"]
        self.assertIn("[00:00]", prompt)
        self.assertIn("[05:00]", prompt)
        self.assertIn("Catalyst", prompt)
        self.assertIn("Grid storage", prompt)

    def test_summarize_invalid_json_returns_degraded_extractive(self):
        def responder(server, handler, request):
            send_json(handler, chat_response("this is not JSON at all"))

        with MockServer(responder) as server:
            config.LLM_BASE_URL = server.base_url
            result = asr_client.summarize_transcript(
                self._sample_segments(),
                {"episode_title": "Episode", "duration_seconds": 1000},
            )

        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["model"], "extractive")
        self.assertTrue(result["executive_summary"].startswith("Welcome to the show."))
        self.assertTrue(result["takeaways"])
        self.assertTrue(result["highlights"])
        for highlight in result["highlights"]:
            self.assertGreaterEqual(highlight["start_sec"], 0.0)
            self.assertLessEqual(highlight["end_sec"], 1000.0)
            self.assertGreaterEqual(highlight["end_sec"], highlight["start_sec"])
            self.assertTrue(highlight["title"])
            self.assertTrue(highlight["quote"])

        # Determinism of fallback content (ignoring generated_at).
        config.LLM_BASE_URL = ""
        fallback_a = asr_client.summarize_transcript(
            self._sample_segments(), {"duration_seconds": 1000}
        )
        fallback_b = asr_client.summarize_transcript(
            self._sample_segments(), {"duration_seconds": 1000}
        )
        for key in ("status", "model", "executive_summary", "takeaways", "highlights"):
            self.assertEqual(fallback_a[key], fallback_b[key])

    def test_summarize_out_of_range_highlight_degrades(self):
        bad_digest = {
            "executive_summary": "Summary.",
            "takeaways": ["One takeaway."],
            "highlights": [
                {
                    "start_sec": 5000.0,
                    "end_sec": 5010.0,
                    "title": "Too late",
                    "summary": "Outside duration.",
                    "quote": "Nope.",
                }
            ],
        }

        def responder(server, handler, request):
            send_json(handler, chat_response(json.dumps(bad_digest)))

        with MockServer(responder) as server:
            config.LLM_BASE_URL = server.base_url
            result = asr_client.summarize_transcript(
                self._sample_segments(),
                {"episode_title": "Episode", "duration_seconds": 1200},
            )

        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["model"], "extractive")
        for highlight in result["highlights"]:
            self.assertLessEqual(highlight["end_sec"], 1200.0)

    def test_summarize_http_error_falls_back(self):
        def responder(server, handler, request):
            send_raw(handler, "down", status=503, content_type="text/plain")

        with MockServer(responder) as server:
            config.LLM_BASE_URL = server.base_url
            result = asr_client.summarize_transcript(
                self._sample_segments(), {"duration_seconds": 1200}
            )

        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["model"], "extractive")

    def test_summarize_map_reduce_when_over_input_limit(self):
        segments = [
            {
                "id": index,
                "start": float(index * 20),
                "end": float(index * 20 + 18),
                "text": (
                    f"Segment {index} discusses energy storage economics in detail, "
                    "including batteries, transmission queues, and seasonal reliability."
                ),
            }
            for index in range(30)
        ]
        seen: list[str] = []
        final_digest = {
            "executive_summary": "Reduced summary of the whole episode.",
            "takeaways": ["Batteries are cheap.", "Transmission is slow."],
            "highlights": [
                {
                    "start_sec": 100.0,
                    "end_sec": 118.0,
                    "title": "Storage economics",
                    "summary": "Cost curves keep falling.",
                    "quote": "Batteries are cheap now.",
                }
            ],
        }

        def responder(server, handler, request):
            payload = json.loads(request["body"].decode())
            prompt = payload["messages"][-1]["content"]
            seen.append(prompt)
            if "Summarizing part" in prompt or "Part " in prompt and "Return ONLY" not in prompt:
                send_json(handler, chat_response("Chunk note: storage economics matter."))
            else:
                send_json(handler, chat_response(json.dumps(final_digest)))

        with MockServer(responder) as server:
            config.LLM_BASE_URL = server.base_url
            config.LLM_MAX_INPUT_CHARS = 1200
            result = asr_client.summarize_transcript(
                segments, {"episode_title": "Long episode", "duration_seconds": 600}
            )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["executive_summary"], final_digest["executive_summary"])
        self.assertGreaterEqual(len(seen), 3)
        self.assertTrue(seen[-1].startswith("Create a structured digest"))
        self.assertIn("CHUNK SUMMARIES:", seen[-1])


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self._saved = {name: getattr(config, name) for name in CONFIG_ATTRS}

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(config, name, value)

    def test_probe_reports_unconfigured_without_network(self):
        config.ASR_BASE_URL = ""
        config.LLM_BASE_URL = ""
        asr = asr_client.probe_asr()
        llm = asr_client.probe_llm()
        self.assertFalse(asr["ok"])
        self.assertFalse(asr["configured"])
        self.assertFalse(llm["ok"])
        self.assertFalse(llm["configured"])

    def test_probe_checks_models_endpoint_and_reports_status(self):
        def responder(server, handler, request):
            if request["path"].endswith("/v1/models"):
                send_json(handler, {"data": [{"id": "probe-model"}]})
            elif request["path"].endswith("/health"):
                send_json(handler, {"status": "ok"})
            else:
                send_json(handler, {"error": "not found"}, status=404)

        with MockServer(responder) as server:
            config.ASR_BASE_URL = server.base_url
            config.ASR_API_KEY = "test-key"
            config.ASR_MODEL = "whisper-test"
            config.LLM_BASE_URL = server.base_url
            config.LLM_API_KEY = "test-key"
            config.LLM_MODEL = "llm-test"
            asr = asr_client.probe_asr()
            llm = asr_client.probe_llm()
            requests = list(server.requests)
        self.assertTrue(asr["ok"])
        self.assertTrue(asr["configured"])
        self.assertEqual(asr["status"], 200)
        self.assertTrue(asr["reachable"])
        self.assertEqual(asr["served_model"], "probe-model")
        self.assertEqual(asr["mode"], "openai")
        self.assertTrue(llm["ok"])
        self.assertEqual(llm["kind"], "llm")
        self.assertTrue(any(r["path"].endswith("/v1/models") for r in requests))

    def test_discover_models_shapes_fallback_and_ssrf(self):
        def responder(server, handler, request):
            if request["path"].endswith("/v1/models"):
                send_json(handler, {"data": [{"id": "m-one"}, {"id": "m-two"}]})
            else:
                send_json(handler, {"error": "missing"}, status=404)

        with MockServer(responder) as server:
            res = asr_client.discover_models(server.base_url, "key")
        self.assertTrue(res["ok"])
        self.assertTrue(res["reachable"])
        self.assertEqual(res["status"], 200)
        self.assertEqual(res["models"], ["m-one", "m-two"])
        self.assertEqual(res["served_model"], "m-one")
        self.assertTrue(res["endpoint"].endswith("/v1/models"))

        def fallback_responder(server, handler, request):
            if request["path"].endswith("/v1/models"):
                send_json(handler, {"error": "nope"}, status=404)
            elif request["path"].endswith("/health"):
                send_json(handler, {"status": "ok"})
            else:
                send_json(handler, {}, status=404)

        with MockServer(fallback_responder) as server:
            fallback = asr_client.discover_models(server.base_url)
        self.assertTrue(fallback["reachable"])
        self.assertTrue(fallback["ok"])
        self.assertEqual(fallback["models"], [])
        self.assertTrue(fallback["endpoint"].endswith("/health"))

        with MockServer(responder) as server:
            with mock.patch.object(config, "AI_ALLOW_PRIVATE_NETWORK", False):
                blocked = asr_client.discover_models(server.base_url)
            self.assertFalse(blocked["reachable"])
            self.assertEqual(server.requests, [])

    def test_probe_reports_models_list(self):
        def responder(server, handler, request):
            send_json(
                handler,
                {"models": [{"name": "m-a"}, {"name": "m-b"}]},
            )

        with MockServer(responder) as server:
            config.ASR_BASE_URL = server.base_url
            asr = asr_client.probe_asr()
        self.assertEqual(asr["models"], ["m-a", "m-b"])
        self.assertEqual(asr["served_model"], "m-a")

    def test_probe_falls_back_to_health_and_reports_http_error(self):
        def responder(server, handler, request):
            if request["path"].endswith("/v1/models"):
                send_json(handler, {"error": "nope"}, status=404)
            elif request["path"].endswith("/health"):
                send_json(handler, {"status": "ok"})
            else:
                send_json(handler, {}, status=404)

        with MockServer(responder) as server:
            config.ASR_BASE_URL = server.base_url
            config.LLM_BASE_URL = server.base_url
            asr = asr_client.probe_asr()
        self.assertTrue(asr["ok"])
        self.assertTrue(asr["endpoint"].endswith("/health"))

        config.LLM_BASE_URL = "http://127.0.0.1:1"
        config.LLM_TIMEOUT_SECONDS = 1
        llm = asr_client.probe_llm()
        self.assertFalse(llm["ok"])
        self.assertTrue(llm["configured"])


class RuntimeAiConfigTests(unittest.TestCase):
    ATTRS = (
        "NEWS_DIR",
        "MARROW_SECRET_KEY",
        "ASR_BASE_URL",
        "ASR_API_MODE",
        "ASR_MODEL",
        "ASR_API_KEY",
        "ASR_TIMEOUT_SECONDS",
        "ASR_MAX_FILE_MB",
        "ASR_CHUNK_SECONDS",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "LLM_API_KEY",
        "LLM_TIMEOUT_SECONDS",
        "LLM_MAX_INPUT_CHARS",
        "AI_ALLOW_PRIVATE_NETWORK",
        "AI_CONFIG_ENV_LOCK",
        "ABS_AUDIO_HTTP_FALLBACK",
    )

    def setUp(self):
        self._saved_env = dict(os.environ)
        self._saved = {name: getattr(config, name) for name in self.ATTRS}
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["NEWS_DIR"] = self._tmp.name
        os.environ.pop("LLM_BASE_URL", None)
        os.environ.pop("LLM_API_KEY", None)
        os.environ["ASR_BASE_URL"] = "http://asr-env.example"
        os.environ["ASR_API_KEY"] = "asr-env-key"
        os.environ["MARROW_SECRET_KEY"] = "unit-vault-key"
        config.reload()
        self.assertEqual(config.LLM_BASE_URL, "")
        self.assertEqual(config.LLM_API_KEY, "")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved_env)
        config.reload()
        for name, value in self._saved.items():
            setattr(config, name, value)
        self._tmp.cleanup()

    def test_sync_noop_without_files_and_overlays_when_present(self):
        config.ASR_BASE_URL = "http://keep-me.example"
        config.sync_ai_runtime()
        self.assertEqual(config.ASR_BASE_URL, "http://keep-me.example")
        old_vault = auth._VAULT_ITERATIONS
        auth._VAULT_ITERATIONS = 10_000
        try:
            auth.save_system_secret("asr_api_key", "vault-asr-key")
            storage.atomic_write_json(
                storage.ai_config_path(),
                {
                    "asr_base_url": "http://webui-asr.example/",
                    "llm_base_url": "http://webui-llm.example",
                    "asr_timeout_seconds": 33,
                    "llm_max_input_chars": 20000,
                    "ai_allow_private_network": False,
                    "abs_audio_http_fallback": True,
                },
            )
            config.sync_ai_runtime()
            self.assertEqual(config.ASR_BASE_URL, "http://webui-asr.example")
            self.assertEqual(config.LLM_BASE_URL, "http://webui-llm.example")
            self.assertEqual(config.ASR_TIMEOUT_SECONDS, 33)
            self.assertEqual(config.LLM_MAX_INPUT_CHARS, 20000)
            self.assertFalse(config.AI_ALLOW_PRIVATE_NETWORK)
            self.assertTrue(config.ABS_AUDIO_HTTP_FALLBACK)
            self.assertEqual(config.ASR_API_KEY, "vault-asr-key")
            self.assertEqual(config.LLM_API_KEY, "")
            # Unchanged mtimes must not clobber a runtime monkeypatch.
            config.ASR_BASE_URL = "http://runtime-patch.example"
            config.sync_ai_runtime()
            self.assertEqual(config.ASR_BASE_URL, "http://runtime-patch.example")
            # Env lock ignores the persisted file.
            config.AI_CONFIG_ENV_LOCK = True
            config.sync_ai_runtime(force=True)
            self.assertEqual(config.ASR_BASE_URL, "http://asr-env.example")
        finally:
            auth._VAULT_ITERATIONS = old_vault


if __name__ == "__main__":
    unittest.main()
