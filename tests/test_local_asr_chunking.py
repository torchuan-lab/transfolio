from __future__ import annotations

import json
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from knowledge_wiki.asr import (
    OpenAIHttpASRAdapter,
    build_asr_glossary_prompt,
    plan_pause_chunks,
)
from knowledge_wiki.asr_server import (
    _invoke_transcriber,
    _LazyEngineRunner,
    create_asr_http_server,
)
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.hardware import HardwareProfile
from knowledge_wiki.router import resolve_task_route
from knowledge_wiki.scheduler import acquire_compute_lock
from knowledge_wiki.vault import Vault, record_local_metric, sha256_file


class LocalASRChunkingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".knowledge-wiki").mkdir()
        self.vault = Vault(self.root, self.root / "attachments")
        (self.vault.config_path).write_text(json.dumps({"models": {"asr": {"endpoint": "http://127.0.0.1:8123/v1", "model": "local-asr"}, "llm_local": {"endpoint": "http://localhost:8000/v1", "model": "local-llm"}}}))

    def tearDown(self):
        self.tmp.cleanup()

    def profile(self, ram):
        return HardwareProfile("Darwin", "arm64", "test", "apple_silicon", ram, None, None, 100, str(self.root))

    def test_compute_lock_exclusion_timeout_and_reacquire(self):
        path = self.root / "compute.lock"
        with acquire_compute_lock(lock_path=path, timeout_seconds=.1):
            with self.assertRaises(WikiError) as caught:
                acquire_compute_lock(lock_path=path, timeout_seconds=.01, poll_interval=.001)
            self.assertEqual(caught.exception.error_code, ErrorCode.RESOURCE_GUARD_BLOCKED)
            self.assertEqual(caught.exception.repair_hints["guard_type"], "compute_lock_timeout")
        with acquire_compute_lock(lock_path=path, timeout_seconds=.1):
            self.assertTrue(path.exists())

    def test_routes_asr_precedence_and_tier_context(self):
        route = resolve_task_route(self.vault, "asr", hardware_override=self.profile(8))
        self.assertEqual((route.slot, route.model, route.max_context_tokens), ("asr", "local-asr", 4096))
        self.assertTrue(route.is_local and route.requires_compute_lock)
        route = resolve_task_route(self.vault, "skim", hardware_override=self.profile(16))
        self.assertEqual(route.max_context_tokens, 8192)
        self.assertTrue(route.requires_compute_lock)
        self.assertEqual(resolve_task_route(self.vault, "visuals", hardware_override=self.profile(32)).tier, "studio-32g-48g")

    def test_chunk_planner_has_exact_contiguous_coverage(self):
        self.assertEqual(plan_pause_chunks([], 30), [(0.0, 30)])
        self.assertEqual(plan_pause_chunks([], 0), [])
        chunks = plan_pause_chunks([42, 50, 92], 135)
        self.assertEqual(chunks, [(0.0, 42.0), (42.0, 92.0), (92.0, 135)])
        chunks = plan_pause_chunks([], 135)
        self.assertEqual(chunks, [(0.0, 45.0), (45.0, 90.0), (90.0, 135.0)])
        self.assertTrue(all(a[1] == b[0] and a[1] > a[0] for a, b in pairwise(chunks)))
        self.assertEqual(chunks[-1][1], 135)

    def test_glossary_prompt_and_metric_allowlist(self):
        path = self.vault.state_dir / "glossary.json"
        path.write_text(json.dumps({"terms": [{"term": "TransFolio", "aliases": ["TF", "TF"]}, {"term": "ASR"}]}))
        self.assertEqual(build_asr_glossary_prompt(self.vault), "Glossary terms: TransFolio, TF, ASR")
        self.assertLessEqual(len(build_asr_glossary_prompt(self.vault, max_chars=25) or ""), 25)
        metric = record_local_metric(self.vault, {"task": "asr", "title": "secret", "url": "https://secret", "prompt": "private"})
        payload = json.loads(metric.read_text().strip())
        self.assertEqual(payload["task"], "asr")
        self.assertNotIn("title", payload); self.assertNotIn("url", payload); self.assertNotIn("prompt", payload)

    def test_glossary_prompt_supports_entries_and_filters_metadata(self):
        path = self.vault.state_dir / "glossary.json"
        path.write_text(json.dumps({"entries": [{"term": "Linear", "preferred": "Linear", "aliases": ["Linear loop"]}, {"term": "Datadog", "preferred": "Datadog"}], "custom_meta": "ignore-me"}))
        prompt = build_asr_glossary_prompt(self.vault)
        self.assertIn("Linear", prompt)
        self.assertIn("Linear loop", prompt)
        self.assertIn("Datadog", prompt)
        self.assertNotIn("entries", prompt)
        self.assertNotIn("custom_meta", prompt)
        self.assertNotIn("ignore-me", prompt)
        path.write_text(json.dumps({"whitelist": ["Canonical"], "terms": {"KV cache": {"preferred": "KV cache", "aliases": ["KV-cache"]}}, "schema_version": 2, "updated_at": "today"}))
        prompt = build_asr_glossary_prompt(self.vault)
        self.assertIn("Canonical", prompt)
        self.assertIn("KV cache", prompt)
        self.assertNotIn("schema_version", prompt)
        self.assertNotIn("updated_at", prompt)

    def test_chunked_transcription_offsets_clamps_prompts_and_records_metric(self):
        audio = self.root / "source.wav"; audio.write_bytes(b"audio")
        calls = []
        def post(body, boundary):
            calls.append(body)
            return json.dumps({"segments": [{"start": 0, "end": 100, "text": f"chunk {len(calls)}"}]})
        (self.vault.state_dir / "glossary.json").write_text(json.dumps({"terms": ["Canonical"]}))
        adapter = OpenAIHttpASRAdapter(endpoint="http://localhost:8123/v1/audio/transcriptions", vault=self.vault, prompt=build_asr_glossary_prompt(self.vault))
        adapter._post_audio = post
        def run(args, **kwargs):
            if args[0] == "ffprobe":
                return type("Result", (), {"stdout": "", "stderr": "", "returncode": 0})()
            if any("silencedetect" in str(arg) for arg in args):
                return type("Result", (), {"stdout": "", "stderr": "silence_end: 50 | silence_duration: 1\nsilence_end: 95 | silence_duration: 1", "returncode": 0})()
            Path(args[-1]).write_bytes(b"chunk")
            return type("Result", (), {"stdout": "", "stderr": "", "returncode": 0})()
        with patch("knowledge_wiki.asr.shutil.which", return_value="ffmpeg"), patch("knowledge_wiki.asr.subprocess.run", side_effect=run):
            doc = adapter.transcribe(audio, duration_seconds=135)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(b"Glossary terms: Canonical" in body for body in calls))
        self.assertEqual([segment.id for segment in doc.segments], [1, 2, 3])
        self.assertEqual([(s.start, s.end) for s in doc.segments], [(0.0, 49.5), (49.5, 94.5), (94.5, 135)])
        metric = json.loads(next(self.vault.metrics_dir.glob("*.jsonl")).read_text().strip())
        self.assertEqual(metric["chunks"], 3)
        self.assertFalse(any(word in json.dumps(metric) for word in ("Canonical", "source.wav", "https://", "chunk 1")))

    def test_short_audio_and_missing_ffmpeg_use_single_upload(self):
        audio = self.root / "short.wav"; audio.write_bytes(b"audio")
        adapter = OpenAIHttpASRAdapter()
        calls = []
        adapter._post_audio = lambda body, boundary: calls.append(body) or '{"text":"ok"}'
        with patch("knowledge_wiki.asr.shutil.which", return_value=None):
            adapter.transcribe(audio, duration_seconds=40)
        self.assertEqual(len(calls), 1)

    def test_prompt_echo_retries_only_the_affected_chunk(self):
        audio = self.root / "episode.wav"
        audio.write_bytes(b"audio")
        prompt = "Glossary terms: OceanBase, Atlas"
        adapter = OpenAIHttpASRAdapter(vault=self.vault, prompt=prompt)

        def export(args, **kwargs):
            Path(args[-1]).write_bytes(b"wav chunk")

        replies = [
            {"text": "Atlas appears in this episode."},
            {"text": "  Glossary terms:   OceanBase, Atlas.\n"},
            {"segments": [{"start": 2, "end": 43, "text": "We use OceanBase."}]},
            {"text": "Thanks for listening."},
        ]
        with (
            patch("knowledge_wiki.asr.probe_audio_duration", return_value=135),
            patch("knowledge_wiki.asr.detect_silence_points", return_value=[]),
            patch("knowledge_wiki.asr.shutil.which", return_value="ffmpeg"),
            patch("knowledge_wiki.asr.subprocess.run", side_effect=export),
            patch.object(adapter, "_post_audio", side_effect=map(json.dumps, replies)) as post,
        ):
            doc = adapter.transcribe(audio)
        bodies = [call.args[0] for call in post.call_args_list]
        self.assertEqual([b'name="prompt"' in body for body in bodies], [True, True, False, True])
        self.assertIn(b'filename="chunk-0001.wav"', bodies[1])
        self.assertIn(b'filename="chunk-0001.wav"', bodies[2])
        self.assertEqual(
            [(seg.id, seg.start, seg.end, seg.text) for seg in doc.segments],
            [
                (1, 0, 45, "Atlas appears in this episode."),
                (2, 47, 88, "We use OceanBase."),
                (3, 90, 135, "Thanks for listening."),
            ],
        )
        metric = json.loads(next(self.vault.metrics_dir.glob("*.jsonl")).read_text().strip())
        self.assertEqual(metric["retries"], 1)

    def test_prompt_echo_retry_fails_on_persistent_echo_or_empty_transcript(self):
        audio = self.root / "short.wav"
        audio.write_bytes(b"audio")
        prompt = "Glossary terms: OceanBase, Atlas"
        adapter = OpenAIHttpASRAdapter(prompt=prompt)
        echo = {"segments": [
            {"start": 0, "end": 10, "text": "Glossary terms: OceanBase,"},
            {"start": 10, "end": 20, "text": "Atlas."},
        ]}
        for retry in ({"text": prompt}, {"text": " \n "}, {"text": "..."}):
            with (
                self.subTest(retry=retry),
                patch("knowledge_wiki.asr.probe_audio_duration", return_value=40),
                patch.object(adapter, "_post_audio", side_effect=[json.dumps(echo), json.dumps(retry)]) as post,
            ):
                with self.assertRaises(WikiError) as caught:
                    adapter.transcribe(audio)
                self.assertEqual(caught.exception.error_code, ErrorCode.ASR_FAILED)
                self.assertEqual(caught.exception.stage, "asr")
                self.assertNotIn(prompt, str(caught.exception))
                self.assertEqual(
                    [b'name="prompt"' in call.args[0] for call in post.call_args_list],
                    [True, False],
                )

    def test_unusable_promptless_response_is_sanitized(self):
        audio = self.root / "episode.wav"
        audio.write_bytes(b"audio")
        prompt = "Glossary terms: OceanBase, Atlas"
        adapter = OpenAIHttpASRAdapter(prompt=prompt)
        for response in (
            prompt,
            HTTPError(adapter.endpoint, 502, prompt, {}, BytesIO(prompt.encode())),
            json.dumps({"segments": [{"text": None}]}),
            json.dumps({"text": ["invented text"]}),
            json.dumps(["not a transcript"]),
            json.dumps({"segments": [{"text": "Speech.", "start": prompt}]}),
        ):
            with (
                self.subTest(response_type=type(response).__name__),
                patch("knowledge_wiki.asr.probe_audio_duration", return_value=20),
                patch.object(adapter, "_post_audio", side_effect=[json.dumps({"text": prompt}), response]) as post,
            ):
                with self.assertRaises(WikiError) as caught:
                    adapter.transcribe(audio)
                self.assertEqual(caught.exception.error_code, ErrorCode.ASR_FAILED)
                self.assertNotIn(prompt, str(caught.exception))
                self.assertEqual(post.call_count, 2)

    def test_echo_retry_does_not_trigger_an_extra_auto_start_upload(self):
        audio = self.root / "short.wav"
        audio.write_bytes(b"audio")
        prompt = "Glossary terms: OceanBase"
        adapter = OpenAIHttpASRAdapter(prompt=prompt, auto_start_hook=lambda: None)
        with (
            patch("knowledge_wiki.asr.probe_audio_duration", return_value=20),
            patch.object(adapter, "_post_audio", side_effect=[json.dumps({"text": prompt}), TimeoutError()]) as post,
        ):
            with self.assertRaises(WikiError) as caught:
                adapter.transcribe(audio)
        self.assertEqual(caught.exception.error_code, ErrorCode.ASR_UNAVAILABLE)
        self.assertEqual(post.call_count, 2)

    def test_checkpoint_restarts_at_first_contaminated_chunk(self):
        audio = self.root / "episode.wav"
        audio.write_bytes(b"audio")
        prompt = "Glossary terms: OceanBase, Atlas"
        adapter = OpenAIHttpASRAdapter(vault=self.vault, prompt=prompt)
        checkpoint = self.vault.state_dir / "asr-checkpoints" / f"{sha256_file(audio)}.json"
        exported = []

        def export(args, **kwargs):
            path = Path(args[-1])
            exported.append(path.name)
            path.write_bytes(b"wav chunk")

        with (
            patch("knowledge_wiki.asr.probe_audio_duration", return_value=225),
            patch("knowledge_wiki.asr.detect_silence_points", return_value=[]),
            patch("knowledge_wiki.asr.shutil.which", return_value="ffmpeg"),
            patch("knowledge_wiki.asr.subprocess.run", side_effect=export),
        ):
            original = json.dumps({"text": "Cached speech."})
            with patch.object(adapter, "_post_audio", side_effect=[original] * 3 + [TimeoutError("interrupted")]):
                with self.assertRaises(WikiError):
                    adapter.transcribe(audio)
            prior = json.loads(checkpoint.read_bytes())
            self.assertEqual(len(prior["completed"]), 3)
            prior["completed"][1]["segments"][0]["text"] = prompt + "."
            checkpoint.write_text(json.dumps(prior))

            exported.clear()
            with patch.object(adapter, "_post_audio", return_value='{"segments": []}') as retry:
                with self.assertRaises(WikiError) as caught:
                    adapter.transcribe(audio)
            self.assertEqual(caught.exception.error_code, ErrorCode.ASR_FAILED)
            retry.assert_called_once()
            self.assertNotIn(b'name="prompt"', retry.call_args.args[0])
            self.assertEqual(exported, ["chunk-0001.wav"])
            self.assertEqual(json.loads(checkpoint.read_bytes())["completed"][0], prior["completed"][0])

            exported.clear()
            progress = []
            with patch.object(adapter, "_post_audio", return_value='{"text":"Rechecked speech."}'):
                doc = adapter.transcribe(audio, progress_fn=progress.append)
        self.assertEqual(exported, [f"chunk-{number:04d}.wav" for number in range(1, 5)])
        self.assertIn("[ASR] Resuming with 1/5 chunks complete", progress)
        self.assertEqual([seg.text for seg in doc.segments], ["Cached speech."] + ["Rechecked speech."] * 4)
        self.assertFalse(checkpoint.exists())

    def test_chunk_checkpoint_resumes_only_unfinished_chunks(self):
        audio = self.root / "episode.mp3"
        audio.write_bytes(b"full recording")
        adapter = OpenAIHttpASRAdapter(vault=self.vault)
        uploads = []
        progress = []
        export_paths = []
        fail = True

        def export(args, **kwargs):
            path = Path(args[-1])
            self.assertEqual(list(path.parent.glob("*.wav")), [])
            export_paths.append(path)
            path.write_bytes(b"wav chunk")

        def post(body, boundary):
            name = export_paths[-1].name
            uploads.append(name)
            if fail and name == "chunk-0002.wav":
                raise TimeoutError("test interruption")
            return '{"language":"en","segments":[{"start":1,"end":44,"text":"Speech","speaker":"S1"}]}'

        adapter._post_audio = post
        with (patch("knowledge_wiki.asr.probe_audio_duration", return_value=225),
              patch("knowledge_wiki.asr.detect_silence_points", return_value=[]),
              patch("knowledge_wiki.asr.shutil.which", return_value="ffmpeg"),
              patch("knowledge_wiki.asr.subprocess.run", side_effect=export)):
            with self.assertRaises(WikiError) as caught:
                adapter.transcribe(audio, progress_fn=progress.append)
            self.assertEqual(caught.exception.stage, "asr")
            self.assertTrue(all(not path.exists() for path in export_paths))
            checkpoint = self.vault.state_dir / "asr-checkpoints" / f"{sha256_file(audio)}.json"
            original_checkpoint = checkpoint.read_bytes()
            self.assertEqual(len(json.loads(original_checkpoint)["completed"]), 2)

            fail = False
            uploads.clear()
            doc = adapter.transcribe(audio, progress_fn=progress.append)
            self.assertEqual(uploads, [f"chunk-{index:04d}.wav" for index in range(2, 5)])
            self.assertIn("[ASR] Resuming with 2/5 chunks complete", progress)
            self.assertFalse(checkpoint.exists())
            self.assertEqual([seg.id for seg in doc.segments], list(range(1, 6)))
            self.assertEqual([(seg.start, seg.end) for seg in doc.segments], [(1 + i * 45, 44 + i * 45) for i in range(5)])
            self.assertTrue(all(seg.speaker == "S1" for seg in doc.segments))

            audio.write_bytes(b"different recording with the same duration")
            wrong_checkpoint = checkpoint.with_name(f"{sha256_file(audio)}.json")
            wrong_checkpoint.write_bytes(original_checkpoint)
            uploads.clear()
            adapter.transcribe(audio)
            self.assertEqual(len(uploads), 5)
            self.assertFalse(wrong_checkpoint.exists())

            audio.write_bytes(b"full recording")
            corrupt = json.loads(original_checkpoint)
            corrupt["completed"][1]["segments"][0]["end"] = 9999
            checkpoint.write_text(json.dumps(corrupt))
            uploads.clear()
            adapter.transcribe(audio)
            self.assertEqual(len(uploads), 5)
            self.assertFalse(checkpoint.exists())

    def test_real_local_http_upload(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.server.body = self.rfile.read(length)
                payload = b'{"text":"local server transcript"}'
                self.send_response(200); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload))); self.end_headers(); self.wfile.write(payload)
            def log_message(self, format, *args):
                pass
        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        except OSError as exc:
            self.skipTest(f"sandbox does not permit local socket binding: {exc}")
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            audio = self.root / "http.wav"; audio.write_bytes(b"wave-bytes")
            adapter = OpenAIHttpASRAdapter(endpoint=f"http://127.0.0.1:{server.server_port}/v1/audio/transcriptions")
            doc = adapter.transcribe(audio, duration_seconds=10)
            self.assertEqual(doc.segments[0].text, "local server transcript")
            self.assertIn(b"name=\"file\"", server.body)
        finally:
            server.shutdown(); thread.join(timeout=2); server.server_close()

    def test_chunk_export_failure_falls_back_to_single_upload(self):
        audio = self.root / "invalid.wav"; audio.write_bytes(b"fixture")
        adapter = OpenAIHttpASRAdapter()
        calls = []
        adapter._post_audio = lambda body, boundary: calls.append(body) or '{"text":"fallback"}'
        def run(args, **kwargs):
            if args[0] == "ffprobe":
                return type("Result", (), {"stdout": "", "stderr": "", "returncode": 0})()
            if any("silencedetect" in str(arg) for arg in args):
                return type("Result", (), {"stdout": "", "stderr": "", "returncode": 0})()
            raise OSError("invalid audio fixture")
        with patch("knowledge_wiki.asr.shutil.which", return_value="ffmpeg"), patch("knowledge_wiki.asr.subprocess.run", side_effect=run):
            doc = adapter.transcribe(audio, duration_seconds=135)
        self.assertEqual(doc.segments[0].text, "fallback")
        self.assertEqual(len(calls), 1)

    def test_chunking_uses_downloaded_audio_duration(self):
        audio = self.root / "long.wav"; audio.write_bytes(b"audio")
        adapter = OpenAIHttpASRAdapter(chunk_threshold_seconds=60)
        calls = []
        export_args = []
        adapter._post_audio = lambda body, boundary: calls.append(body) or '{"text":"ok"}'
        def run(args, **kwargs):
            if "silencedetect" in " ".join(map(str, args)):
                return type("Result", (), {"stdout": "", "stderr": "", "returncode": 0})()
            export_args.append(args)
            Path(args[-1]).write_bytes(b"chunk")
            return type("Result", (), {"stdout": "", "stderr": "", "returncode": 0})()
        with patch("knowledge_wiki.asr.probe_audio_duration", return_value=150.0), patch("knowledge_wiki.asr.shutil.which", return_value="ffmpeg"), patch("knowledge_wiki.asr.subprocess.run", side_effect=run):
            doc = adapter.transcribe(audio, duration_seconds=90)
        self.assertEqual(doc.coverage_end_seconds, 150.0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sum(float(args[args.index("-t") + 1]) for args in export_args), 150.0)

    def test_managed_runner_forwards_prompt_to_whisper_backends(self):
        runner = _LazyEngineRunner(engine="whisper", model="mock")
        calls = []
        class Impl:
            def transcribe(self, path, **kwargs):
                calls.append(kwargs)
                return iter(()), type("Info", (), {"language": "en", "duration": 1})()
        runner._ensure_loaded = lambda progress_cb=None: ("faster_whisper", Impl())
        runner.transcribe(self.root / "audio.wav", "en", prompt="Glossary terms: X")
        self.assertEqual(calls[0]["initial_prompt"], "Glossary terms: X")

        mlx_calls = []
        class MlxImpl:
            def transcribe(self, samples, **kwargs):
                mlx_calls.append(kwargs)
                return {"text": "mlx ok", "language": "en", "segments": [{"start": 0.0, "end": 1.0, "text": "mlx ok"}]}
        fake_mlx_audio = types.ModuleType("mlx_whisper.audio")
        fake_mlx_audio.SAMPLE_RATE = 16000
        fake_mlx_audio.load_audio = lambda path: [0.0] * 16000
        fake_mlx = types.ModuleType("mlx_whisper")
        fake_mlx.audio = fake_mlx_audio
        runner._ensure_loaded = lambda progress_cb=None: ("mlx_whisper", MlxImpl())
        with patch.dict(sys.modules, {"mlx_whisper": fake_mlx, "mlx_whisper.audio": fake_mlx_audio}):
            res = runner.transcribe(self.root / "audio.wav", "en", prompt="Glossary terms: MLX")
        self.assertEqual(res["text"], "mlx ok")
        self.assertEqual(mlx_calls[0]["initial_prompt"], "Glossary terms: MLX")

    def test_qwen_runner_forwards_and_gracefully_drops_unsupported_prompt(self):
        runner = _LazyEngineRunner(engine="qwen3-asr", model="mock")
        supported_calls = []
        class Supported:
            def generate(self, path, language=None, context=None):
                supported_calls.append((language, context))
                return {"text": "ok"}
        runner._ensure_loaded = lambda progress_cb=None: Supported()
        runner.transcribe(self.root / "audio.wav", "en", prompt="Glossary")
        self.assertEqual(supported_calls, [("English", "Glossary")])

        fallback_calls = []
        class LanguageOnly:
            def generate(self, path, language=None):
                fallback_calls.append(language)
                return {"text": "ok"}
        runner._ensure_loaded = lambda progress_cb=None: LanguageOnly()
        runner.transcribe(self.root / "audio.wav", "en", prompt="Glossary")
        self.assertEqual(fallback_calls, ["English"])

        runtime_fallback_calls = []
        class RejectPromptKwarg:
            def generate(self, path, **kwargs):
                runtime_fallback_calls.append(dict(kwargs))
                if "prompt" in kwargs:
                    raise TypeError("unexpected keyword argument 'prompt'")
                return {"text": "ok"}
        runner._ensure_loaded = lambda progress_cb=None: RejectPromptKwarg()
        runner.transcribe(self.root / "audio.wav", "en", prompt="Glossary")
        self.assertEqual(runtime_fallback_calls, [{"language": "English", "prompt": "Glossary"}, {"language": "English"}])

    def test_custom_transcriber_invocation_preserves_two_argument_callbacks(self):
        seen = []
        result = _invoke_transcriber(lambda path, language: seen.append(language) or {"text": "ok"}, self.root / "a.wav", "en", "Glossary")
        self.assertEqual(result["text"], "ok")
        self.assertEqual(seen, ["en"])

    def test_managed_http_server_forwards_glossary_prompt_to_inference_and_keeps_callback_compat(self):
        (self.vault.state_dir / "glossary.json").write_text(json.dumps({"terms": ["TransFolio", "oMLX"]}))
        prompt = build_asr_glossary_prompt(self.vault)
        inferred_kwargs = []
        class MockWhisperBackend:
            def transcribe(self, path, **kwargs):
                inferred_kwargs.append(dict(kwargs))
                seg = type("Seg", (), {"start": 0.0, "end": 1.0, "text": "TransFolio oMLX"})()
                info = type("Info", (), {"language": "en", "duration": 1.0})()
                return iter([seg]), info
        try:
            server = create_asr_http_server(host="127.0.0.1", port=0, engine="whisper", model="mock")
        except OSError as exc:
            self.skipTest(f"sandbox does not permit local socket binding: {exc}")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            audio = self.root / "prompt.wav"; audio.write_bytes(b"wave-bytes")
            adapter = OpenAIHttpASRAdapter(endpoint=f"http://127.0.0.1:{server.server_port}/v1/audio/transcriptions", prompt=prompt)
            with patch.object(_LazyEngineRunner, "_ensure_loaded", return_value=("faster_whisper", MockWhisperBackend())):
                doc = adapter.transcribe(audio, language="en", duration_seconds=5)
            self.assertEqual(doc.segments[0].text, "TransFolio oMLX")
            self.assertEqual(len(inferred_kwargs), 1)
            self.assertEqual(inferred_kwargs[0]["initial_prompt"], prompt)
            self.assertEqual(inferred_kwargs[0]["language"], "en")
        finally:
            server.shutdown(); thread.join(timeout=2); server.server_close()

        cb_calls = []
        server2 = create_asr_http_server(
            host="127.0.0.1",
            port=0,
            transcriber=lambda path, language: cb_calls.append((path.suffix, language)) or {"text": "compat ok", "language": language or "en"},
        )
        thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        try:
            audio2 = self.root / "compat.wav"; audio2.write_bytes(b"wave-bytes")
            adapter2 = OpenAIHttpASRAdapter(endpoint=f"http://127.0.0.1:{server2.server_port}/v1/audio/transcriptions", prompt=prompt)
            doc2 = adapter2.transcribe(audio2, language="en", duration_seconds=5)
            self.assertEqual(doc2.segments[0].text, "compat ok")
            self.assertEqual(cb_calls, [(".wav", "en")])
        finally:
            server2.shutdown(); thread2.join(timeout=2); server2.server_close()


if __name__ == "__main__":
    unittest.main()
