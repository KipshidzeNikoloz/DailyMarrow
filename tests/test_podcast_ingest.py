"""Offline tests for ``podcast_ingest`` using local loopback mock servers."""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from unittest import mock

import config
import podcast_ingest
import storage

CONFIG_ATTRS = (
    "NEWS_DIR",
    "ABS_LOCAL_MEDIA_DIR",
    "ABS_REMOTE_MEDIA_PREFIX",
    "ABS_RECENT_LIMIT",
    "ABS_EPISODE_URL_TEMPLATE",
    "PODCAST_LOOKBACK_HOURS",
    "SHARED_TRANSCRIPT_CACHE",
    "FETCH_ASR_BUDGET_EPISODES",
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
    "EXTRACT_MAX_RETRIES",
)


DIGEST_PAYLOAD = {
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


def send_json(handler, data, status=200):
    raw = json.dumps(data).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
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

            def _handle(self, method: str):
                parsed = urllib.parse.urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                record = {
                    "method": method,
                    "path": self.path,
                    "url_path": parsed.path,
                    "query": urllib.parse.parse_qs(parsed.query),
                    "headers": {
                        key.lower(): value for key, value in self.headers.items()
                    },
                    "body": body,
                }
                with outer.lock:
                    outer.requests.append(record)
                outer.responder(outer, self, record)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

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

    def requests_for(self, url_path: str) -> list[dict]:
        return [request for request in self.requests if request["url_path"] == url_path]


class PodcastIngestTestCase(unittest.TestCase):
    def setUp(self):
        self._saved = {name: getattr(config, name) for name in CONFIG_ATTRS}
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.news_dir = self.root / "news"
        self.media_dir = self.root / "media"
        self.news_dir.mkdir()
        self.media_dir.mkdir()

        config.NEWS_DIR = self.news_dir.resolve()
        config.ABS_LOCAL_MEDIA_DIR = self.media_dir.resolve()
        config.ABS_REMOTE_MEDIA_PREFIX = "/podcasts"
        config.ABS_RECENT_LIMIT = 25
        config.ABS_EPISODE_URL_TEMPLATE = "{base}/item/{library_item_id}?episode={episode_id}"
        config.PODCAST_LOOKBACK_HOURS = 72
        config.SHARED_TRANSCRIPT_CACHE = True
        config.FETCH_ASR_BUDGET_EPISODES = 0
        config.ASR_BASE_URL = ""
        config.ASR_API_MODE = "openai"
        config.ASR_MODEL = "whisper-large-v3-turbo"
        config.ASR_API_KEY = ""
        config.ASR_TIMEOUT_SECONDS = 5
        config.ASR_MAX_FILE_MB = 200
        config.ASR_CHUNK_SECONDS = 0
        config.LLM_BASE_URL = ""
        config.LLM_MODEL = "qwen-test"
        config.LLM_API_KEY = ""
        config.LLM_TIMEOUT_SECONDS = 5
        config.LLM_MAX_INPUT_CHARS = 48000
        config.EXTRACT_MAX_RETRIES = 3

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(config, name, value)
        self._tmp.cleanup()

    # ---- helpers --------------------------------------------------------

    def read_sidecar(self, sidecar_id: str) -> dict:
        sidecar = storage.read_podcast_sidecar(sidecar_id)
        if not isinstance(sidecar, dict):
            self.fail(f"sidecar {sidecar_id} was not a dict")
        return sidecar

    def add_audio(self, relative: str, content: bytes) -> Path:
        path = self.media_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def configure_ai(self, server, *, digest: dict | None = None):
        config.ASR_BASE_URL = server.base_url
        config.LLM_BASE_URL = server.base_url
        config.LLM_MODEL = "qwen-test"
        self._ai_digest = digest or DIGEST_PAYLOAD

    def ai_responder(self, server, handler, request):
        if request["url_path"] == "/v1/audio/transcriptions":
            send_json(
                handler,
                {
                    "text": "Intro. Batteries matter.",
                    "language": "en",
                    "model": "whisper-mock",
                    "segments": [
                        {"start": 0.0, "end": 5.0, "text": "Intro."},
                        {"start": 300.0, "end": 320.0, "text": "Batteries matter."},
                    ],
                },
            )
            return
        if request["url_path"] == "/v1/chat/completions":
            send_json(
                handler,
                {
                    "model": "qwen-mock",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(self._ai_digest),
                            }
                        }
                    ],
                },
            )
            return
        send_json(handler, {"error": "not found"}, status=404)

    def make_episode(
        self,
        episode_id: str,
        item_id: str,
        title: str,
        path: str,
        *,
        published: float,
        duration: int = 600,
        description: str = "",
        ino: str = "",
        mime_type: str = "audio/mpeg",
        size: int = 1024,
        mtime: float = 1700000000,
    ) -> dict:
        audio_file = {
            "metadata": {
                "path": path,
                "size": size,
                "mtime": mtime,
            },
            "ino": ino,
            "mimeType": mime_type,
        }
        return {
            "id": episode_id,
            "libraryItemId": item_id,
            "title": title,
            "publishedAt": int(published * 1000),
            "duration": duration,
            "description": description,
            "audioFile": audio_file,
        }

    def make_abs_server(self, episodes_by_library: dict, expanded_by_item: dict,
                        libraries: list | None = None, failing_libraries=None,
                        audio_files: dict | None = None):
        failing = set(failing_libraries or [])
        audio_files = dict(audio_files or {})

        def responder(server, handler, request):
            path = request["url_path"]
            if path == "/api/libraries":
                send_json(handler, {"libraries": libraries or []})
                return
            match = re.fullmatch(r"/api/libraries/([^/]+)/recent-episodes", path)
            if match:
                library_id = urllib.parse.unquote(match.group(1))
                if library_id in failing:
                    send_json(handler, {"error": "boom"}, status=500)
                    return
                send_json(handler, episodes_by_library.get(library_id, []))
                return
            match = re.fullmatch(
                r"/api/items/([^/]+)/file/([^/]+)(?:/download)?", path
            )
            if match:
                item_id = urllib.parse.unquote(match.group(1))
                ino = urllib.parse.unquote(match.group(2))
                key = f"{item_id}:{ino}"
                if key not in audio_files:
                    send_json(handler, {"error": "missing"}, status=404)
                    return
                raw = audio_files[key]
                handler.send_response(200)
                handler.send_header("Content-Type", "audio/mpeg")
                handler.send_header("Content-Length", str(len(raw)))
                handler.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    handler.wfile.write(raw)
                return
            match = re.fullmatch(r"/api/items/([^/]+)", path)
            if match:
                item_id = urllib.parse.unquote(match.group(1))
                if item_id not in expanded_by_item:
                    send_json(handler, {"error": "missing"}, status=404)
                    return
                send_json(handler, expanded_by_item[item_id])
                return
            send_json(handler, {"error": "not found"}, status=404)

        return MockServer(responder)

    # ---- path mapping and URLs -----------------------------------------

    def test_resolve_local_audio_path_maps_and_rejects_escapes(self):
        audio = self.add_audio("Show/ep1.mp3", b"audio")
        self.assertEqual(
            podcast_ingest.resolve_local_audio_path("/podcasts/Show/ep1.mp3"),
            audio.resolve(),
        )
        self.assertIsNone(
            podcast_ingest.resolve_local_audio_path("/podcasts-other/Show/ep1.mp3")
        )
        self.assertIsNone(
            podcast_ingest.resolve_local_audio_path("/other/Show/ep1.mp3")
        )
        self.assertIsNone(
            podcast_ingest.resolve_local_audio_path("/podcasts/../secret.mp3")
        )
        self.assertIsNone(
            podcast_ingest.resolve_local_audio_path("/podcasts/Show/../../etc/passwd")
        )
        self.assertIsNone(
            podcast_ingest.resolve_local_audio_path("Show/ep1.mp3")
        )
        self.assertIsNone(
            podcast_ingest.resolve_local_audio_path("")
        )

        outside = self.root / "outside.mp3"
        outside.write_bytes(b"secret")
        link = self.media_dir / "Show" / "escape.mp3"
        os.symlink(outside, link)
        self.assertIsNone(
            podcast_ingest.resolve_local_audio_path("/podcasts/Show/escape.mp3")
        )

        self.assertEqual(
            podcast_ingest.resolve_local_audio_path(
                "/audio/pods/Show/ep1.mp3",
                remote_prefix="/audio/pods",
                local_mount=self.media_dir,
            ),
            audio.resolve(),
        )
        self.assertIsNone(
            podcast_ingest.resolve_local_audio_path(
                "/podcasts/Show/ep1.mp3",
                remote_prefix="/audio/pods",
                local_mount=self.media_dir,
            )
        )

    def test_build_abs_episode_url_templates_and_timestamp(self):
        base_url = podcast_ingest.build_abs_episode_url(
            "https://abs.example.com/", "li_abc", "ep_xyz"
        )
        self.assertEqual(
            base_url, "https://abs.example.com/item/li_abc?episode=ep_xyz"
        )
        stamped = podcast_ingest.build_abs_episode_url(
            "https://abs.example.com", "li_abc", "ep_xyz", start_sec=312.9
        )
        self.assertEqual(
            stamped, "https://abs.example.com/item/li_abc?episode=ep_xyz&t=312"
        )

        config.ABS_EPISODE_URL_TEMPLATE = (
            "{base}/podcast/{library_item_id}/{episode_id}?start={t}"
        )
        templated = podcast_ingest.build_abs_episode_url(
            "https://abs.example.com", "li_abc", "ep_xyz", start_sec=42
        )
        self.assertEqual(
            templated,
            "https://abs.example.com/podcast/li_abc/ep_xyz?start=42",
        )
        no_stamp = podcast_ingest.build_abs_episode_url(
            "https://abs.example.com", "li_abc", "ep_xyz"
        )
        self.assertEqual(
            no_stamp, "https://abs.example.com/podcast/li_abc/ep_xyz"
        )

        config.ABS_EPISODE_URL_TEMPLATE = "{base}/e/{episode_id}"
        short = podcast_ingest.build_abs_episode_url(
            "https://abs.example.com", "li_abc", "ep_xyz", start_sec=7
        )
        self.assertEqual(short, "https://abs.example.com/e/ep_xyz?t=7")

    # ---- Audiobookshelf client -----------------------------------------

    def test_audiobookshelf_client_requests_bearer_auth_and_clean_errors(self):
        now = time.time()
        episode = self.make_episode(
            "ep1", "li_abc", "Episode 1", "/podcasts/Show/ep1.mp3", published=now
        )

        def responder(server, handler, request):
            if request["url_path"] == "/api/libraries":
                send_json(
                    handler,
                    {
                        "libraries": [
                            {"id": "lib_pod", "mediaType": "podcast"},
                            {"id": "lib_book", "mediaType": "book"},
                        ]
                    },
                )
            elif request["url_path"] == "/api/libraries/lib_pod/recent-episodes":
                send_json(handler, [episode])
            elif request["url_path"] == "/api/items/li_abc":
                send_json(
                    handler,
                    {"id": "li_abc", "media": {"metadata": {"title": "Show"}}},
                )
            else:
                send_json(handler, {"error": "nope"}, status=404)

        with MockServer(responder) as server:
            client = podcast_ingest.AudiobookshelfClient(
                server.base_url + "/", "tok-123", timeout=5
            )
            libraries = client.list_podcast_libraries()
            episodes = client.get_recent_episodes("lib_pod", limit=7)
            item = client.get_item_expanded("li_abc")

            requests = list(server.requests)
            for request in requests:
                self.assertEqual(
                    request["headers"].get("authorization"), "Bearer tok-123"
                )
            recent_req = server.requests_for(
                "/api/libraries/lib_pod/recent-episodes"
            )[0]
            self.assertEqual(recent_req["query"].get("limit"), ["7"])
            item_req = server.requests_for("/api/items/li_abc")[0]
            self.assertEqual(item_req["query"].get("expanded"), ["1"])

        self.assertEqual([lib["id"] for lib in libraries], ["lib_pod"])
        self.assertEqual(episodes, [episode])
        self.assertEqual(item["media"]["metadata"]["title"], "Show")

        def unauthorized(server, handler, request):
            send_json(handler, {"error": "unauthorized"}, status=401)

        with MockServer(unauthorized) as server:
            client = podcast_ingest.AudiobookshelfClient(server.base_url, "bad")
            with self.assertRaises(podcast_ingest.AudiobookshelfError) as ctx:
                client.list_podcast_libraries()
            self.assertEqual(ctx.exception.status, 401)
            self.assertNotIn("unauthorized", str(ctx.exception))

        # A client explicitly created with allow_private=False rejects loopback.
        strict_client = podcast_ingest.AudiobookshelfClient(
            "http://127.0.0.1:1", "tok", timeout=1, allow_private=False
        )
        with self.assertRaises(podcast_ingest.AudiobookshelfError) as ctx:
            strict_client.list_podcast_libraries()
        self.assertIn("blocked", str(ctx.exception))

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
        client = podcast_ingest.AudiobookshelfClient(
            f"http://127.0.0.1:{closed_port}", "tok", timeout=1
        )
        with self.assertRaises(podcast_ingest.AudiobookshelfError):
            client.list_podcast_libraries()

    # ---- discovery ------------------------------------------------------

    def test_discover_pending_enqueues_all_and_cache_fingerprint_reuses(self):
        now = time.time()
        content = b"audio-one"
        self.add_audio("Show/ep1.mp3", content)
        episode = self.make_episode(
            "ep1",
            "li_abc",
            "Episode 1",
            "/podcasts/Show/ep1.mp3",
            published=now - 3600,
            duration=600,
            description="Show notes one.",
        )
        old_episode = self.make_episode(
            "ep_old",
            "li_abc",
            "Old episode",
            "/podcasts/Show/old.mp3",
            published=now - 100 * 3600,
            description="Old notes.",
        )
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }
        settings = {
            "abs_url": "",
            "abs_public_url": "https://abs.example.com",
            "abs_library_ids": ["lib_pod"],
            "podcast_filters": {},
        }
        with (
            self.make_abs_server(
                {"lib_pod": [episode, old_episode]},
                {"li_abc": expanded},
            ) as abs_server,
            MockServer(self.ai_responder) as ai_server,
        ):
            settings["abs_url"] = abs_server.base_url
            self.configure_ai(ai_server)
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "alice-token", budget=0
            )

            abs_requests = list(abs_server.requests)
            self.assertTrue(abs_requests)
            for request in abs_requests:
                self.assertEqual(
                    request["headers"].get("authorization"), "Bearer alice-token"
                )
            self.assertFalse(abs_server.requests_for("/api/libraries"))
            recent_req = abs_server.requests_for(
                "/api/libraries/lib_pod/recent-episodes"
            )[0]
            self.assertEqual(recent_req["query"].get("limit"), ["25"])
            expanded_req = abs_server.requests_for("/api/items/li_abc")
            self.assertEqual(len(expanded_req), 1)
            self.assertEqual(expanded_req[0]["query"].get("expanded"), ["1"])

            self.assertEqual(len(cards), 1)
            card = cards[0]
            sha = hashlib.sha256(content).hexdigest()
            expected_id = storage.podcast_sidecar_id(sha, shared=True)
            self.assertTrue(card["id"].startswith("pod_"))
            self.assertEqual(card["id"], f"pod_{expected_id[:12]}")
            self.assertEqual(card["kind"], "podcast")
            self.assertEqual(card["title"], "Episode 1")
            self.assertEqual(card["source"], "Catalyst")
            self.assertTrue(card["published_at"].endswith("Z"))
            self.assertEqual(card["duration_seconds"], 600)
            self.assertGreaterEqual(card["read_time_minutes"], 1)
            self.assertEqual(
                card["canonical_url"],
                "https://abs.example.com/item/li_abc?episode=ep1",
            )
            self.assertEqual(
                card["abs"],
                {"library_id": "lib_pod", "library_item_id": "li_abc", "episode_id": "ep1"},
            )
            self.assertEqual(card["summary"], "Show notes one.")
            self.assertEqual(card["takeaways"], [])
            self.assertEqual(card["highlights"], [])
            self.assertEqual(card["sidecar"]["type"], "podcast")
            self.assertEqual(card["sidecar"]["id"], expected_id)
            self.assertEqual(card["sidecar"]["status"], "pending")
            self.assertEqual(card["sidecar"]["summary_status"], "pending")
            self.assertEqual(card["sidecar"]["segment_count"], 0)
            self.assertIsNone(card["sidecar"]["transcribed_at"])

            self.assertTrue(storage.podcast_index_path().is_file())
            self.assertIn(
                "path:Show/ep1.mp3",
                storage.read_podcast_index()["entries"],
            )
            sidecar = self.read_sidecar(expected_id)
            self.assertEqual(sidecar["schema_version"], 1)
            self.assertEqual(sidecar["id"], expected_id)
            self.assertEqual(sidecar["abs"]["episode_id"], "ep1")
            self.assertEqual(sidecar["audio"]["relative_path"], "Show/ep1.mp3")
            self.assertEqual(sidecar["audio"]["sha256"], sha)
            self.assertEqual(sidecar["audio"]["size_bytes"], len(content))
            self.assertIsNotNone(sidecar["audio"]["mtime"])
            self.assertIn("fingerprint", sidecar["audio"])
            self.assertEqual(sidecar["transcription"]["status"], "pending")
            self.assertEqual(sidecar["digest"]["status"], "pending")

            tasks = storage.list_tasks()
            self.assertEqual(len(tasks), 1)
            task = tasks[0]
            self.assertEqual(task["type"], "podcast_transcribe")
            payload = task["payload"]
            self.assertEqual(payload["user_id"], "alice")
            self.assertEqual(payload["sidecar_id"], expected_id)
            self.assertTrue(Path(payload["audio_path"]).is_file())
            self.assertEqual(payload["library_item_id"], "li_abc")
            self.assertEqual(payload["episode_id"], "ep1")
            self.assertEqual(payload["show_title"], "Catalyst")
            self.assertEqual(payload["episode_title"], "Episode 1")
            self.assertEqual(payload["episode_meta"]["episode_id"], "ep1")
            self.assertEqual(
                ai_server.requests_for("/v1/audio/transcriptions"), []
            )
            self.assertEqual(
                ai_server.requests_for("/v1/chat/completions"), []
            )

            # Second pass reuses the fingerprint cache without hashing or re-enqueueing.
            with mock.patch.object(
                podcast_ingest,
                "_sha256_file",
                side_effect=AssertionError("sha256 should not be recomputed"),
            ):
                cards_again = podcast_ingest.discover_user_podcasts(
                    "alice", settings, "alice-token", budget=0
                )
            self.assertEqual(len(cards_again), 1)
            self.assertEqual(cards_again[0]["sidecar"]["id"], expected_id)
            self.assertEqual(len(storage.list_tasks()), 1)
            self.assertEqual(
                ai_server.requests_for("/v1/audio/transcriptions"), []
            )

    def test_discover_sync_budget_transcribes_summarizes_and_enqueues_rest(self):
        now = time.time()
        self.add_audio("Show/ep1.mp3", b"audio-one")
        self.add_audio("Show/ep2.mp3", b"audio-two")
        episodes = [
            self.make_episode(
                "ep1",
                "li_abc",
                "Episode 1",
                "/podcasts/Show/ep1.mp3",
                published=now - 3600,
                duration=600,
                description="Show notes one.",
            ),
            self.make_episode(
                "ep2",
                "li_abc",
                "Episode 2",
                "/podcasts/Show/ep2.mp3",
                published=now - 7200,
                duration=600,
                description="Show notes two.",
            ),
        ]
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }
        with (
            self.make_abs_server({"lib_pod": episodes}, {"li_abc": expanded}) as abs_server,
            MockServer(self.ai_responder) as ai_server,
        ):
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_pod"],
            }
            self.configure_ai(ai_server)
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "alice-token", budget=1
            )
            asr_requests = ai_server.requests_for("/v1/audio/transcriptions")
            llm_requests = ai_server.requests_for("/v1/chat/completions")

        self.assertEqual(len(asr_requests), 1)
        self.assertEqual(len(llm_requests), 1)
        self.assertEqual(len(cards), 2)
        first, second = cards
        self.assertEqual(first["title"], "Episode 1")
        self.assertEqual(first["sidecar"]["status"], "ok")
        self.assertEqual(first["sidecar"]["summary_status"], "ok")
        self.assertEqual(first["sidecar"]["segment_count"], 2)
        self.assertEqual(first["sidecar"]["asr_model"], "whisper-mock")
        self.assertTrue(first["sidecar"]["transcribed_at"].endswith("Z"))
        self.assertEqual(
            first["summary"], DIGEST_PAYLOAD["executive_summary"]
        )
        self.assertEqual(first["takeaways"], DIGEST_PAYLOAD["takeaways"])
        self.assertEqual(len(first["highlights"]), 1)
        highlight = first["highlights"][0]
        self.assertEqual(highlight["start_sec"], 300.0)
        self.assertEqual(highlight["end_sec"], 320.0)
        self.assertEqual(highlight["timestamp_label"], "05:00")
        self.assertEqual(
            highlight["abs_url"],
            "https://abs.example.com/item/li_abc?episode=ep1&t=300",
        )
        self.assertEqual(highlight["title"], "Why 4-hour lithium hits a ceiling")

        sidecar = self.read_sidecar(first["sidecar"]["id"])
        self.assertEqual(sidecar["transcription"]["status"], "ok")
        self.assertEqual(sidecar["transcription"]["model"], "whisper-mock")
        self.assertEqual(sidecar["transcription"]["language"], "en")
        self.assertEqual(
            sidecar["transcription"]["full_text"], "Intro. Batteries matter."
        )
        self.assertEqual(len(sidecar["transcription"]["segments"]), 2)
        self.assertTrue(
            sidecar["transcription"]["endpoint"].endswith("/v1/audio/transcriptions")
        )
        self.assertEqual(sidecar["transcription"]["api_mode"], "openai")
        self.assertEqual(sidecar["transcription"]["attempts"], 1)
        self.assertEqual(sidecar["digest"]["status"], "ok")
        self.assertEqual(sidecar["digest"]["model"], "qwen-mock")

        self.assertEqual(second["title"], "Episode 2")
        self.assertEqual(second["sidecar"]["status"], "pending")
        self.assertEqual(second["sidecar"]["summary_status"], "pending")
        self.assertEqual(second["summary"], "Show notes two.")
        tasks = storage.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["payload"]["sidecar_id"], second["sidecar"]["id"])
        self.assertEqual(tasks[0]["payload"]["episode_id"], "ep2")

    def test_transcribe_episode_helper_accepts_queue_payload(self):
        now = time.time()
        audio = self.add_audio("Show/ep1.mp3", b"audio-one")
        episode = self.make_episode(
            "ep1",
            "li_abc",
            "Episode 1",
            "/podcasts/Show/ep1.mp3",
            published=now - 60,
            duration=600,
            description="Show notes one.",
        )
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }
        with (
            self.make_abs_server({"lib_pod": [episode]}, {"li_abc": expanded}) as abs_server,
            MockServer(self.ai_responder) as ai_server,
        ):
            self.configure_ai(ai_server)
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_pod"],
            }
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "alice-token", budget=0
            )
            self.assertEqual(cards[0]["sidecar"]["status"], "pending")
            payload = storage.list_tasks()[0]["payload"]
            sidecar = podcast_ingest.transcribe_episode(
                payload["sidecar_id"],
                payload["audio_path"],
                payload["episode_meta"],
                user_id=payload["user_id"],
            )
            self.assertEqual(sidecar["transcription"]["status"], "ok")
            self.assertEqual(sidecar["digest"]["status"], "ok")
            self.assertEqual(
                sidecar["digest"]["executive_summary"],
                DIGEST_PAYLOAD["executive_summary"],
            )
            self.assertEqual(
                self.read_sidecar(payload["sidecar_id"])["transcription"]["status"],
                "ok",
            )
            self.assertEqual(audio.resolve(), Path(payload["audio_path"]))

    def test_missing_audio_and_traversal_degrade_without_enqueue(self):
        now = time.time()
        episodes = [
            self.make_episode(
                "ep_missing",
                "li_abc",
                "Missing",
                "/podcasts/Show/missing.mp3",
                published=now - 100,
                description="Missing notes.",
            ),
            self.make_episode(
                "ep_traversal",
                "li_abc",
                "Traversal",
                "/podcasts/../../etc/passwd",
                published=now - 200,
                description="Traversal notes.",
            ),
            self.make_episode(
                "ep_outside",
                "li_abc",
                "Outside",
                "/other/Show/ep.mp3",
                published=now - 300,
                description="Outside notes.",
            ),
        ]
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }
        with (
            self.make_abs_server({"lib_pod": episodes}, {"li_abc": expanded}) as abs_server,
            MockServer(self.ai_responder) as ai_server,
        ):
            self.configure_ai(ai_server)
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_pod"],
            }
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "alice-token", budget=1
            )
            self.assertEqual(ai_server.requests, [])

        self.assertEqual(len(cards), 3)
        for card in cards:
            self.assertEqual(card["sidecar"]["status"], "missing_audio")
            self.assertEqual(card["takeaways"], [])
            self.assertEqual(card["highlights"], [])
            self.assertTrue(card["summary"].endswith("notes."))
            self.assertTrue(card["canonical_url"].startswith("https://abs.example.com/item/li_abc"))
            sidecar = self.read_sidecar(card["sidecar"]["id"])
            self.assertEqual(sidecar["transcription"]["status"], "missing_audio")
            self.assertEqual(sidecar["digest"]["status"], "degraded")
            self.assertEqual(sidecar["digest"]["executive_summary"], card["summary"])
        self.assertEqual(storage.list_tasks(), [])

    def test_diagnostic_reasons_and_sidecar_metadata(self):
        audio = self.add_audio("Show/ep1.mp3", b"audio")
        resolved, relative, reason = podcast_ingest.resolve_local_audio_path_diagnostic(
            "/podcasts/Show/ep1.mp3"
        )
        self.assertEqual(resolved, audio.resolve())
        self.assertEqual(relative, "Show/ep1.mp3")
        self.assertEqual(reason, "ok")
        self.assertEqual(
            podcast_ingest.resolve_local_audio_path_diagnostic("")[2],
            "no_audio_path",
        )
        self.assertEqual(
            podcast_ingest.resolve_local_audio_path_diagnostic("/other/x.mp3")[2],
            "prefix_mismatch",
        )
        self.assertEqual(
            podcast_ingest.resolve_local_audio_path_diagnostic(
                "/podcasts/Show/missing.mp3"
            )[2],
            "file_not_on_mount",
        )
        self.assertEqual(
            podcast_ingest.resolve_local_audio_path_diagnostic(
                "/podcasts/Show/ep1.mp3", local_mount=self.root / "nope"
            )[2],
            "mount_unavailable",
        )
        outside = self.root / "outside.mp3"
        outside.write_bytes(b"secret")
        link = self.media_dir / "Show" / "escape.mp3"
        os.symlink(outside, link)
        self.assertEqual(
            podcast_ingest.resolve_local_audio_path_diagnostic(
                "/podcasts/Show/escape.mp3"
            )[2],
            "symlink_escape",
        )
        # Backwards-compatible wrapper still returns safe paths for missing files.
        self.assertIsNotNone(
            podcast_ingest.resolve_local_audio_path("/podcasts/Show/missing.mp3")
        )
        # Local discovery stores remote path/ino metadata and sidecar diagnostics.
        now = time.time()
        episode = self.make_episode(
            "ep_meta",
            "li_abc",
            "Metadata episode",
            "/podcasts/Show/ep1.mp3",
            published=now - 60,
            description="Notes.",
            ino="ino-123",
            mime_type="audio/mpeg",
        )
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }
        with self.make_abs_server(
            {"lib_pod": [episode]}, {"li_abc": expanded}
        ) as abs_server:
            config.ASR_BASE_URL = "http://127.0.0.1:9"
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_pod"],
            }
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "tok", budget=0
            )
            sidecar = self.read_sidecar(cards[0]["sidecar"]["id"])
            self.assertEqual(sidecar["audio"]["remote_path"], "/podcasts/Show/ep1.mp3")
            self.assertEqual(sidecar["audio"]["ino"], "ino-123")
            self.assertTrue(cards[0]["sidecar"]["asr_configured"])
            self.assertEqual(cards[0]["sidecar"]["summary_source"], "show_notes")

    def test_unconfigured_asr_marks_show_notes_without_enqueue_and_transcribes_later(self):
        now = time.time()
        self.add_audio("Show/ep1.mp3", b"audio-one")
        episode = self.make_episode(
            "ep1",
            "li_abc",
            "Episode 1",
            "/podcasts/Show/ep1.mp3",
            published=now - 60,
            description="Show notes.",
            ino="ino-1",
        )
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }
        with (
            self.make_abs_server({"lib_pod": [episode]}, {"li_abc": expanded}) as abs_server,
            MockServer(self.ai_responder) as ai_server,
        ):
            config.ASR_BASE_URL = ""
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_pod"],
            }
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "tok", budget=1
            )
            self.assertEqual(cards[0]["sidecar"]["status"], "unconfigured")
            self.assertFalse(cards[0]["sidecar"]["asr_configured"])
            self.assertEqual(cards[0]["sidecar"]["summary_source"], "show_notes")
            self.assertEqual(storage.list_tasks(), [])
            sidecar = self.read_sidecar(cards[0]["sidecar"]["id"])
            self.assertEqual(sidecar["transcription"]["status"], "unconfigured")
            self.assertEqual(sidecar["digest"]["status"], "degraded")
            self.assertEqual(sidecar["digest"]["model"], "show_notes")
            self.assertEqual(ai_server.requests, [])

            self.configure_ai(ai_server)
            cards2 = podcast_ingest.discover_user_podcasts(
                "alice", settings, "tok", budget=1
            )
            self.assertEqual(cards2[0]["sidecar"]["status"], "ok")
            self.assertEqual(cards2[0]["sidecar"]["summary_source"], "digest")
            self.assertTrue(cards2[0]["sidecar"]["asr_configured"])

    def test_opt_in_abs_http_fallback_enqueues_without_token_and_caches_download(self):
        now = time.time()
        audio_bytes = b"remote-http-audio-content"
        episode = self.make_episode(
            "ep_http",
            "li_abc",
            "HTTP episode",
            "/podcasts/Show/missing.mp3",
            published=now - 60,
            description="Show notes.",
            ino="ino-http-1",
            size=len(audio_bytes),
            mtime=1700000123,
        )
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }
        config.ABS_AUDIO_HTTP_FALLBACK = True
        try:
            with (
                self.make_abs_server(
                    {"lib_pod": [episode]},
                    {"li_abc": expanded},
                    audio_files={"li_abc:ino-http-1": audio_bytes},
                ) as abs_server,
                MockServer(self.ai_responder) as ai_server,
            ):
                self.configure_ai(ai_server)
                settings = {
                    "abs_url": abs_server.base_url,
                    "abs_public_url": "https://abs.example.com",
                    "abs_library_ids": ["lib_pod"],
                }
                cards = podcast_ingest.discover_user_podcasts(
                    "alice", settings, "alice-secret-token", budget=0
                )
                self.assertEqual(cards[0]["sidecar"]["status"], "pending")
                tasks = storage.list_tasks()
                self.assertEqual(len(tasks), 1)
                payload = tasks[0]["payload"]
                self.assertEqual(payload["abs_url"], abs_server.base_url)
                self.assertEqual(payload["library_item_id"], "li_abc")
                self.assertEqual(payload["episode_id"], "ep_http")
                self.assertEqual(payload["audio_ino"], "ino-http-1")
                self.assertEqual(payload["user_id"], "alice")
                self.assertNotIn("abs_token", json.dumps(tasks[0]))
                self.assertNotIn("alice-secret-token", json.dumps(tasks[0]))

                # Budget 1 downloads, transcribes, and saves ABS metadata for caching.
                cards2 = podcast_ingest.discover_user_podcasts(
                    "alice", settings, "alice-secret-token", budget=1
                )
                self.assertEqual(cards2[0]["sidecar"]["status"], "ok")
                self.assertEqual(len(ai_server.requests_for("/v1/audio/transcriptions")), 1)
                sidecar = self.read_sidecar(cards2[0]["sidecar"]["id"])
                self.assertEqual(sidecar["audio"]["size_bytes"], len(audio_bytes))
                self.assertEqual(sidecar["audio"]["mtime"], 1700000123)
                self.assertEqual(
                    sidecar["audio"]["sha256"],
                    hashlib.sha256(audio_bytes).hexdigest(),
                )
                download_requests = abs_server.requests_for(
                    "/api/items/li_abc/file/ino-http-1/download"
                )
                self.assertEqual(len(download_requests), 1)
                self.assertEqual(
                    download_requests[0]["headers"].get("authorization"),
                    "Bearer alice-secret-token",
                )
                # Second run hits the fingerprint cache without downloading again.
                with mock.patch.object(
                    podcast_ingest.security,
                    "safe_download_to_file",
                    side_effect=AssertionError("should not download cached audio"),
                ):
                    cards3 = podcast_ingest.discover_user_podcasts(
                        "alice", settings, "alice-secret-token", budget=1
                    )
                self.assertEqual(cards3[0]["sidecar"]["status"], "ok")
                self.assertEqual(len(ai_server.requests_for("/v1/audio/transcriptions")), 1)
        finally:
            config.ABS_AUDIO_HTTP_FALLBACK = False

    def test_library_autodiscovery_and_show_allow_deny_filters(self):
        now = time.time()
        self.add_audio("ShowA/a.mp3", b"audio-a")
        self.add_audio("ShowB/b.mp3", b"audio-b")
        episodes = [
            self.make_episode(
                "ep_a",
                "li_a",
                "Episode A",
                "/podcasts/ShowA/a.mp3",
                published=now - 100,
                description="A notes.",
            ),
            self.make_episode(
                "ep_b",
                "li_b",
                "Episode B",
                "/podcasts/ShowB/b.mp3",
                published=now - 200,
                description="B notes.",
            ),
        ]
        expanded = {
            "li_a": {"id": "li_a", "media": {"metadata": {"title": "Show A"}, "episodes": []}},
            "li_b": {"id": "li_b", "media": {"metadata": {"title": "Show B"}, "episodes": []}},
        }
        libraries = [
            {"id": "lib_news", "mediaType": "news"},
            {"id": "lib_pod", "mediaType": "podcast"},
            {"id": "lib_book", "mediaType": "book"},
        ]
        with self.make_abs_server(
            {"lib_pod": episodes}, expanded, libraries=libraries
        ) as abs_server:
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": [],
                "podcast_filters": {"allow_shows": ["Show A"]},
            }
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "alice-token", budget=0
            )
            self.assertEqual([card["source"] for card in cards], ["Show A"])
            recent_paths = [
                request["url_path"]
                for request in abs_server.requests
                if request["url_path"].endswith("/recent-episodes")
            ]
            self.assertEqual(recent_paths, ["/api/libraries/lib_pod/recent-episodes"])
            self.assertTrue(abs_server.requests_for("/api/libraries"))

            settings["podcast_filters"] = {"deny_shows": ["Show A"]}
            cards_denied = podcast_ingest.discover_user_podcasts(
                "alice", settings, "alice-token", budget=0
            )
            self.assertEqual([card["source"] for card in cards_denied], ["Show B"])

    def test_per_user_token_isolation_and_nonshared_cache_ids(self):
        now = time.time()
        content = b"audio-one"
        self.add_audio("Show/ep1.mp3", content)
        episode = self.make_episode(
            "ep1",
            "li_abc",
            "Episode 1",
            "/podcasts/Show/ep1.mp3",
            published=now - 60,
            description="Notes.",
        )
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }

        def responder(server, handler, request):
            auth = request["headers"].get("authorization")
            if auth not in ("Bearer tok-alice", "Bearer tok-bob"):
                send_json(handler, {"error": "unauthorized"}, status=401)
                return
            if request["url_path"] == "/api/libraries/lib_pod/recent-episodes":
                send_json(handler, [episode])
            elif request["url_path"] == "/api/items/li_abc":
                send_json(handler, expanded)
            else:
                send_json(handler, {"error": "not found"}, status=404)

        with MockServer(responder) as abs_server:
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_pod"],
            }
            config.SHARED_TRANSCRIPT_CACHE = False
            # Missing token returns [] without touching the ABS API.
            self.assertEqual(
                podcast_ingest.discover_user_podcasts("nobody", settings, ""), []
            )
            self.assertEqual(abs_server.requests, [])

            cards_alice = podcast_ingest.discover_user_podcasts(
                "alice", settings, "tok-alice", budget=0
            )
            alice_requests = list(abs_server.requests)
            self.assertTrue(alice_requests)
            self.assertTrue(
                all(
                    request["headers"].get("authorization") == "Bearer tok-alice"
                    for request in alice_requests
                )
            )
            boundary = len(abs_server.requests)
            cards_bob = podcast_ingest.discover_user_podcasts(
                "bob", settings, "tok-bob", budget=0
            )
            bob_requests = abs_server.requests[boundary:]
            self.assertTrue(bob_requests)
            self.assertTrue(
                all(
                    request["headers"].get("authorization") == "Bearer tok-bob"
                    for request in bob_requests
                )
            )

        sha = hashlib.sha256(content).hexdigest()
        expected_alice = storage.podcast_sidecar_id(
            sha, user_id="alice", shared=False
        )
        expected_bob = storage.podcast_sidecar_id(sha, user_id="bob", shared=False)
        self.assertNotEqual(expected_alice, expected_bob)
        self.assertEqual(cards_alice[0]["sidecar"]["id"], expected_alice)
        self.assertEqual(cards_bob[0]["sidecar"]["id"], expected_bob)
        self.assertIsNotNone(storage.read_podcast_sidecar(expected_alice))
        self.assertIsNotNone(storage.read_podcast_sidecar(expected_bob))

    def test_shared_transcript_cache_shares_sidecar_across_users(self):
        now = time.time()
        content = b"shared-audio"
        self.add_audio("Show/ep1.mp3", content)
        episode = self.make_episode(
            "ep1",
            "li_abc",
            "Episode 1",
            "/podcasts/Show/ep1.mp3",
            published=now - 60,
            description="Notes.",
        )
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }
        with self.make_abs_server(
            {"lib_pod": [episode]}, {"li_abc": expanded}
        ) as abs_server:
            config.SHARED_TRANSCRIPT_CACHE = True
            config.ASR_BASE_URL = "http://127.0.0.1:9"
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_pod"],
            }
            cards_alice = podcast_ingest.discover_user_podcasts(
                "alice", settings, "tok-alice", budget=0
            )
            cards_bob = podcast_ingest.discover_user_podcasts(
                "bob", settings, "tok-bob", budget=0
            )
        expected = storage.podcast_sidecar_id(
            hashlib.sha256(content).hexdigest(), shared=True
        )
        self.assertEqual(cards_alice[0]["sidecar"]["id"], expected)
        self.assertEqual(cards_bob[0]["sidecar"]["id"], expected)
        tasks = storage.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["payload"]["sidecar_id"], expected)
        self.assertEqual(set(tasks[0].get("user_ids") or []), {"alice", "bob"})

    def test_abs_api_errors_return_partial_or_empty_without_raising(self):
        episode = self.make_episode(
            "ep_missing",
            "li_abc",
            "Missing",
            "/podcasts/Show/missing.mp3",
            published=time.time() - 60,
            description="Show notes.",
        )
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }
        with self.make_abs_server(
            {"lib_good": [episode]},
            {"li_abc": expanded},
            failing_libraries={"lib_bad"},
        ) as abs_server:
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_bad", "lib_good"],
            }
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "tok", budget=0
            )
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["title"], "Missing")
            self.assertEqual(cards[0]["sidecar"]["status"], "missing_audio")

        def always_fail(server, handler, request):
            send_json(handler, {"error": "down"}, status=500)

        with MockServer(always_fail) as bad_server:
            settings = {
                "abs_url": bad_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_pod"],
            }
            self.assertEqual(
                podcast_ingest.discover_user_podcasts("alice", settings, "tok", budget=0),
                [],
            )
            settings["abs_library_ids"] = []
            self.assertEqual(
                podcast_ingest.discover_user_podcasts("alice", settings, "tok", budget=0),
                [],
            )

    def test_asr_error_marks_error_and_enqueues_retry(self):
        now = time.time()
        self.add_audio("Show/ep1.mp3", b"audio-one")
        episode = self.make_episode(
            "ep1",
            "li_abc",
            "Episode 1",
            "/podcasts/Show/ep1.mp3",
            published=now - 60,
            description="Show notes.",
        )
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }

        def failing_asr(server, handler, request):
            if request["url_path"] == "/v1/audio/transcriptions":
                send_json(handler, {"error": "backend down"}, status=500)
            else:
                send_json(handler, {"error": "unexpected"}, status=500)

        with (
            self.make_abs_server({"lib_pod": [episode]}, {"li_abc": expanded}) as abs_server,
            MockServer(failing_asr) as ai_server,
        ):
            config.ASR_BASE_URL = ai_server.base_url
            config.LLM_BASE_URL = ai_server.base_url
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_pod"],
            }
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "tok", budget=1
            )
            self.assertEqual(len(ai_server.requests_for("/v1/audio/transcriptions")), 1)
            self.assertEqual(len(ai_server.requests_for("/v1/chat/completions")), 0)

        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card["sidecar"]["status"], "error")
        self.assertEqual(card["sidecar"]["summary_status"], "error")
        self.assertEqual(card["summary"], "Show notes.")
        tasks = storage.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["type"], "podcast_transcribe")
        self.assertEqual(tasks[0]["payload"]["sidecar_id"], card["sidecar"]["id"])
        sidecar = self.read_sidecar(card["sidecar"]["id"])
        self.assertEqual(sidecar["transcription"]["status"], "error")
        self.assertIn("500", sidecar["transcription"]["last_error"])
        self.assertEqual(sidecar["digest"]["status"], "error")

    def test_too_large_marks_card_and_does_not_enqueue(self):
        now = time.time()
        self.add_audio("Show/big.mp3", b"z" * (1024 * 1024 + 10))
        episode = self.make_episode(
            "ep_big",
            "li_abc",
            "Big episode",
            "/podcasts/Show/big.mp3",
            published=now - 60,
            description="Big show notes.",
        )
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }
        with (
            self.make_abs_server({"lib_pod": [episode]}, {"li_abc": expanded}) as abs_server,
            MockServer(self.ai_responder) as ai_server,
        ):
            config.ASR_MAX_FILE_MB = 1
            self.configure_ai(ai_server)
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_pod"],
            }
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "tok", budget=1
            )
            self.assertEqual(ai_server.requests_for("/v1/audio/transcriptions"), [])
            self.assertEqual(ai_server.requests_for("/v1/chat/completions"), [])

        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card["sidecar"]["status"], "too_large")
        self.assertEqual(card["sidecar"]["summary_status"], "too_large")
        self.assertEqual(card["summary"], "Big show notes.")
        self.assertEqual(storage.list_tasks(), [])
        sidecar = self.read_sidecar(card["sidecar"]["id"])
        self.assertEqual(sidecar["transcription"]["status"], "too_large")

    def test_empty_media_dir_missing_audio_does_not_fail(self):
        now = time.time()
        episode = self.make_episode(
            "ep1",
            "li_abc",
            "Episode 1",
            "/podcasts/Show/ep1.mp3",
            published=now - 60,
            description="Notes.",
        )
        expanded = {
            "id": "li_abc",
            "media": {"metadata": {"title": "Catalyst"}, "episodes": []},
        }
        with self.make_abs_server(
            {"lib_pod": [episode]}, {"li_abc": expanded}
        ) as abs_server:
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_pod"],
            }
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "tok", budget=0
            )
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["sidecar"]["status"], "missing_audio")
        self.assertFalse(Path(self.media_dir / "Show/ep1.mp3").exists())


    def test_discovery_returns_structured_abs_errors_on_api_failure(self):
        with self.make_abs_server(
            {"lib_good": []}, {}, failing_libraries={"lib_bad"}
        ) as abs_server:
            settings = {
                "abs_url": abs_server.base_url,
                "abs_public_url": "https://abs.example.com",
                "abs_library_ids": ["lib_bad", "lib_good"],
            }
            cards = podcast_ingest.discover_user_podcasts(
                "alice", settings, "tok", budget=0
            )
        self.assertEqual(cards, [])
        self.assertTrue(getattr(cards, "errors", None))
        self.assertEqual(cards.errors[0]["feed_url"], settings["abs_url"])
        self.assertEqual(cards.errors[0]["source"], "audiobookshelf")
        self.assertIn("lib_bad", cards.errors[0]["error"])


if __name__ == "__main__":
    unittest.main()
