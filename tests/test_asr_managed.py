"""Tests for managed local ASR HTTP server, Vault ASR config, presets, and auto-capture integration."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.request import Request, urlopen

from knowledge_wiki import asr_manager
from knowledge_wiki.asr import (
    OpenAIHttpASRAdapter,
    read_vault_asr_config,
    resolve_asr_adapter,
    write_vault_asr_config,
)
from knowledge_wiki.asr_manager import (
    asr_status,
    configure_asr,
    disable_asr,
    format_asr_status_panel,
    preset_spec,
    read_asr_log_tail,
    setup_local_asr,
)
from knowledge_wiki.asr_server import (
    _LazyEngineRunner,
    cleanup_own_state_file,
    create_asr_http_server,
    start_idle_watchdog,
)
from knowledge_wiki.capture import capture_url
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.mcp_server import KnowledgeWikiMcpServer
from knowledge_wiki.vault import init_vault, load_vault


class TestManagedAsr(unittest.TestCase):
    def test_file_asr_endpoints_are_rejected_without_io(self) -> None:
        for create in (
            lambda: OpenAIHttpASRAdapter(endpoint="file:///etc/hosts"),
            lambda: resolve_asr_adapter("openai-compatible", endpoint="file:///etc/hosts"),
        ):
            with self.subTest(create=create), self.assertRaises(WikiError) as caught:
                create()
            self.assertEqual(caught.exception.error_code, ErrorCode.INVALID_INPUT)
        with mock.patch("knowledge_wiki.asr_manager.build_safe_http_opener") as opener:
            self.assertIsNone(asr_manager._probe_health("file://localhost/etc/hosts"))
            opener.assert_not_called()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        home = self.root / "home"
        home.mkdir()
        cfg = home / ".gitconfig"
        cfg.write_text("[user]\n\tname = ASR Tester\n\temail = asr@example.test\n", encoding="utf-8")
        self._old_env = dict(os.environ)
        os.environ["HOME"] = str(home)
        os.environ["GIT_CONFIG_GLOBAL"] = str(cfg)
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        self.vault_dir = self.root / "vault"
        init_vault(self.vault_dir, attachments_dir=self.root / "attachments")
        self.vault = load_vault(self.vault_dir)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def test_asr_endpoint_override_keeps_configured_key_on_its_origin(self) -> None:
        write_vault_asr_config(self.vault, {
            "endpoint": "https://asr.example.test/v1/audio/transcriptions",
            "model": "test-model",
            "api_key_env": "TEST_CONFIGURED_ASR_KEY",
        })
        audio = self.root / "snippet.wav"
        audio.write_bytes(b"sample audio")
        cases = (
            (None, None, "Bearer configured-test-key"),
            ("https://ASR.example.test:443/custom", None, "Bearer configured-test-key"),
            ("https://other.example.test/custom", None, None),
            ("https://asr.example.test:8443/custom", None, None),
            ("http://asr.example.test:443/custom", None, None),
            ("https://other.example.test/custom", "TEST_OVERRIDE_ASR_KEY", "Bearer override-test-key"),
        )
        with mock.patch.dict(os.environ, {
            "TEST_CONFIGURED_ASR_KEY": "configured-test-key",
            "TEST_OVERRIDE_ASR_KEY": "override-test-key",
        }), mock.patch("knowledge_wiki.adapters.base.build_safe_http_opener") as opener_factory:
            open_request = opener_factory.return_value
            open_request.open.return_value.__enter__.return_value.read.return_value = b'{"text":"Sample"}'
            for backend in ("auto", "whisper"):
                for endpoint, key_env, expected_header in cases:
                    with self.subTest(backend=backend, endpoint=endpoint, key_env=key_env):
                        adapter = resolve_asr_adapter(backend, endpoint=endpoint, api_key_env=key_env, vault=self.vault)
                        assert adapter is not None
                        adapter.transcribe(audio)
                        request = open_request.open.call_args.args[0]
                        self.assertEqual(request.get_header("Authorization"), expected_header)

    def test_asr_config_rejects_plaintext_secrets_without_changing_file(self) -> None:
        path = self.vault.config_path
        before = path.read_bytes()
        for config in ({"api_key": "plain"}, {"endpoint": "http://localhost", "note": "sk-1234567890abcdef"}):
            with self.subTest(config=config), self.assertRaises(WikiError) as caught:
                write_vault_asr_config(self.vault, config)
            self.assertEqual(caught.exception.error_code, ErrorCode.INVALID_INPUT)
            self.assertEqual(path.read_bytes(), before)

    def test_mlx_whisper_bounds_timestamps_to_decoded_audio(self) -> None:
        audio_path = self.root / "clip.m4a"
        samples = range(16010)
        decoder = mock.Mock(return_value=samples)
        in_range = {"start": 0.1, "end": 0.4, "text": "First."}
        crossing_end = {"start": 0.8, "end": 1.2, "text": "Last."}
        out_of_range = {"start": 1.3, "end": 1.6, "text": "Outside."}
        transcribe = mock.Mock(side_effect=[
            {"text": "First. Last. Outside.", "segments": [in_range, crossing_end, out_of_range]},
            {"text": "Outside.", "segments": [out_of_range]},
        ])
        with mock.patch.dict(sys.modules, {
            "mlx_whisper": SimpleNamespace(transcribe=transcribe),
            "mlx_whisper.audio": SimpleNamespace(SAMPLE_RATE=16000, load_audio=decoder),
        }):
            runner = _LazyEngineRunner(engine="whisper", model="test-mlx-whisper")
            result = runner.transcribe(audio_path, "en")
            outside_only = runner.transcribe(audio_path, "en")

        self.assertEqual(result, {
            "text": "First. Last.",
            "language": "en",
            "duration": 1.000625,
            "segments": [
                {"id": 1, **in_range},
                {"id": 2, "start": 0.8, "end": 1.0, "text": "Last."},
            ],
        })
        self.assertEqual(outside_only["segments"], [])
        self.assertEqual(outside_only["text"], "")
        self.assertEqual(decoder.call_args_list, [mock.call(str(audio_path))] * 2)
        self.assertEqual(transcribe.call_args_list, [mock.call(samples, path_or_hf_repo="test-mlx-whisper", language="en")] * 2)

    def test_local_http_asr_server_roundtrip_and_vault_auto_resolution(self) -> None:
        # Start our real pure-stdlib OpenAI-compatible HTTP ASR server on an ephemeral port.
        def fake_transcribe(audio_path: Path, language: str | None) -> dict:
            assert audio_path.is_file()
            assert audio_path.read_bytes() == b"FAKE-M4A-AUDIO-DATA"
            return {
                "text": "在 Claude Code 和 Codex 周围正在长出新一代个人研究工作流。",
                "language": language or "zh",
                "duration": 22.0,
                "segments": [
                    {"id": 1, "start": 0.0, "end": 10.5, "text": "在 Claude Code 和 Codex 周围正在长出新一代工作流。"},
                    {"id": 2, "start": 10.5, "end": 22.0, "text": "本地模型与标准协议解耦是长期演进的关键。"},
                ],
            }

        server = create_asr_http_server(host="127.0.0.1", port=0, engine="qwen3-asr", model="test-qwen3-asr", transcriber=fake_transcribe)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{port}/v1/audio/transcriptions"

            # Before configuring Vault ASR, auto resolves to None.
            self.assertIsNone(resolve_asr_adapter("auto", vault=self.vault))

            # Configure Vault to use this local OpenAI-compatible ASR endpoint.
            cfg_res = configure_asr(
                self.vault,
                endpoint=endpoint,
                model="test-qwen3-asr",
                engine="qwen3-asr",
            )
            self.assertTrue(cfg_res["health_reachable"])
            self.assertEqual(cfg_res["health"]["engine"], "qwen3-asr")
            self.assertIsNotNone(read_vault_asr_config(self.vault))

            # `asr_status` & MCP `wiki_asr_status` see endpoint_online=True.
            st = asr_status(vault=self.vault, pkg_root=self.root)
            self.assertTrue(st["endpoint_online"])
            mcp = KnowledgeWikiMcpServer(default_vault=self.vault_dir)
            mcp_st = json.loads(mcp.call_tool("wiki_asr_status", {})["content"][0]["text"])
            self.assertTrue(mcp_st["ok"])
            self.assertTrue(mcp_st["data"]["endpoint_online"])

            # `resolve_asr_adapter("auto", vault=...)` now auto-resolves without explicit --asr flag!
            adapter = resolve_asr_adapter("auto", vault=self.vault)
            self.assertIsNotNone(adapter)
            assert adapter is not None

            # End-to-end Xiaoyuzhou episode capture using Vault-configured ASR over real local HTTP!
            next_data = {
                "props": {
                    "pageProps": {
                        "episode": {
                            "eid": "6ad2412d",
                            "title": "新的创业机会，正在 Claude Code 和 Codex 周围长出来",
                            "duration": 22,
                            "pubDate": "2026-10-18T08:00:00Z",
                            "podcast": {"title": "十字路口Crossing"},
                            "enclosure": {"url": "https://media.xyzcdn.net/ep6.m4a"},
                        }
                    }
                }
            }
            xyz_html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script></html>'.encode("utf-8")
            fetch_map = {
                "https://www.xiaoyuzhoufm.com/episode/6ad2412d": xyz_html,
                "https://media.xyzcdn.net/ep6.m4a": b"FAKE-M4A-AUDIO-DATA",
            }
            res = capture_url(
                self.vault,
                "https://www.xiaoyuzhoufm.com/episode/6ad2412d",
                asr_adapter=adapter,
                fetcher=lambda u, _t: fetch_map[u],
            )
            self.assertEqual(res["source_id"], "xyz-6ad2412d")
            self.assertEqual(res["kind"], "transcript")
            ev = (self.vault_dir / res["evidence_path"]).read_text(encoding="utf-8")
            self.assertIn("在 Claude Code 和 Codex 周围正在长出新一代工作流", ev)
            self.assertIn("[SEG-0002]", ev)

            # Explicit `--asr none` still disables ASR cleanly even when Vault config exists.
            self.assertIsNone(resolve_asr_adapter("none", vault=self.vault))

            # Missing API key env var raises clean ASR_UNAVAILABLE before sending any network traffic.
            key_adapter = OpenAIHttpASRAdapter(endpoint=endpoint, model="whisper-1", api_key_env="MISSING_TEST_ASR_KEY")
            sample_audio = self.root / "clip.m4a"
            sample_audio.write_bytes(b"FAKE-M4A-AUDIO-DATA")
            with self.assertRaises(WikiError) as ctx:
                key_adapter.transcribe(sample_audio)
            self.assertEqual(ctx.exception.error_code, ErrorCode.ASR_UNAVAILABLE)

            # Disable clears Vault ASR config cleanly.
            disable_asr(self.vault)
            self.assertIsNone(read_vault_asr_config(self.vault))
        finally:
            server.shutdown()
            server.server_close()

    def test_preset_setup_persists_whisper_preset_without_installing(self) -> None:
        whisper_spec = preset_spec("whisper")
        self.assertEqual(whisper_spec["engine"], "whisper")
        res = setup_local_asr(
            self.vault,
            engine="whisper",
            port=0,
            auto_start=True,
            pkg_root=self.root,
            install_deps=False,
        )
        self.assertEqual(res["engine"], "whisper")
        self.assertEqual(res["endpoint"], "http://127.0.0.1:0/v1/audio/transcriptions")
        saved = read_vault_asr_config(self.vault)
        assert saved is not None
        self.assertTrue(saved["auto_start"])
        self.assertTrue(saved["managed_local"])

    def test_setup_defaults_and_status_model_match(self) -> None:
        setup = setup_local_asr(self.vault, engine="whisper", pkg_root=self.root, install_deps=False)
        self.assertTrue(setup["asr_config"]["auto_start"])
        self.assertEqual(setup["asr_config"]["idle_timeout"], 900)

        server = create_asr_http_server(port=0, engine="whisper", model="running-model", transcriber=lambda *_: {"text": "ok"})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            configure_asr(self.vault, endpoint=f"http://127.0.0.1:{server.server_address[1]}/v1/audio/transcriptions", model="configured-model", engine="whisper")
            self.assertFalse(asr_status(self.vault, pkg_root=self.root)["config_matches_running"])
            configure_asr(self.vault, endpoint=f"http://127.0.0.1:{server.server_address[1]}/v1/audio/transcriptions", model="running-model", engine="whisper")
            self.assertTrue(asr_status(self.vault, pkg_root=self.root)["config_matches_running"])
        finally:
            server.shutdown()
            server.server_close()

    def test_start_restarts_managed_on_config_drift_and_refuses_unmanaged(self) -> None:
        endpoint = "http://127.0.0.1:8123/v1/audio/transcriptions"
        state_file = asr_manager.asr_state_file(pkg_root=self.root)
        state_file.parent.mkdir(parents=True)
        state_file.write_text(json.dumps({"pid": 4242, "endpoint": endpoint}), encoding="utf-8")
        health = {"pid": 4242, "engine": "whisper", "model": "old-model"}
        start_result = {"endpoint": endpoint, "health": {"model": "new-model"}}
        with mock.patch.object(asr_manager, "_probe_health", return_value=health), mock.patch.object(
            asr_manager, "_is_managed_asr_process", return_value=True
        ) as is_managed, mock.patch.object(asr_manager, "stop_local_asr") as stop, mock.patch.object(
            asr_manager, "_start_local_asr_unlocked", return_value=start_result
        ) as restart:
            result = asr_manager.start_local_asr(
                engine="whisper", model="new-model", port=8123, pkg_root=self.root
            )
        stop.assert_called_once_with(pkg_root=self.root)
        restart.assert_called_once()
        is_managed.assert_called_once_with(4242, endpoint=endpoint)
        self.assertTrue(result["restarted_for_config_change"])

        for external_health, state_endpoint in (
            ({"pid": 9001, "engine": "whisper", "model": "old-model"}, endpoint),
            ({"engine": "whisper", "model": "old-model"}, endpoint),
            ({"pid": 4242, "engine": "whisper", "model": "old-model"}, "http://127.0.0.1:9999/v1/audio/transcriptions"),
        ):
            state_file.write_text(json.dumps({"pid": 4242, "endpoint": state_endpoint}), encoding="utf-8")
            with mock.patch.object(asr_manager, "_probe_health", return_value=external_health), mock.patch.object(
                asr_manager, "_is_managed_asr_process", return_value=True
            ), mock.patch.object(asr_manager, "stop_local_asr") as stop, mock.patch.object(
                asr_manager, "_start_local_asr_unlocked"
            ) as restart:
                with self.assertRaises(WikiError) as ctx:
                    asr_manager.start_local_asr(
                        engine="whisper", model="new-model", port=8123, pkg_root=self.root
                    )
            self.assertEqual(ctx.exception.error_code, ErrorCode.ASR_FAILED)
            stop.assert_not_called()
            restart.assert_not_called()

    def test_idle_watchdog_waits_for_active_transcription_and_cleans_own_state(self) -> None:
        state_file = self.root / "server.json"
        state_file.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        entered = threading.Event()
        release = threading.Event()

        def slow_transcribe(*_args):
            entered.set()
            release.wait(5)
            return {"text": "completed"}

        server = create_asr_http_server(port=0, transcriber=slow_transcribe)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        boundary = "kw-boundary"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\nContent-Type: audio/wav\r\n\r\naudio\r\n--{boundary}--\r\n").encode()
        request = Request(f"http://127.0.0.1:{server.server_address[1]}/v1/audio/transcriptions", data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        responses: list[dict] = []
        errors: list[BaseException] = []

        def send_request() -> None:
            try:
                with urlopen(request, timeout=5) as response:
                    responses.append(json.loads(response.read()))
            except BaseException as exc:
                errors.append(exc)

        req_thread = threading.Thread(target=send_request, daemon=True)
        req_thread.start()
        try:
            self.assertTrue(entered.wait(timeout=5))
            start_idle_watchdog(server, idle_timeout_seconds=0.15, check_interval=0.05)
            time.sleep(0.25)
            self.assertTrue(server_thread.is_alive())
            release.set()
            req_thread.join(timeout=5)
            self.assertFalse(req_thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(len(responses), 1)
            self.assertEqual(responses[0]["text"], "completed")
            server_thread.join(timeout=5)
            self.assertFalse(server_thread.is_alive())
            self.assertTrue(cleanup_own_state_file(state_file))
            state_file.write_text(json.dumps({"pid": os.getpid() + 1}), encoding="utf-8")
            self.assertFalse(cleanup_own_state_file(state_file))
            self.assertTrue(state_file.exists())
        finally:
            release.set()
            if server_thread.is_alive():
                server.shutdown()
                server_thread.join(timeout=5)
            req_thread.join(timeout=5)
            server.server_close()

    def test_stop_rejects_pid_reuse_and_cleans_state(self) -> None:
        state_file = asr_manager.asr_state_file(pkg_root=self.root)
        state_file.parent.mkdir(parents=True)
        state_file.write_text(json.dumps({"pid": os.getpid(), "endpoint": "http://127.0.0.1:1/v1/audio/transcriptions"}), encoding="utf-8")
        real_kill = os.kill
        def kill_spy(pid, sig):
            if sig != 0:
                self.fail("stop_local_asr must not signal an unmanaged process")
            return real_kill(pid, sig)
        with mock.patch.object(asr_manager.os, "kill", side_effect=kill_spy), mock.patch.object(
            asr_manager.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "python unrelated.py", "")
        ):
            result = asr_manager.stop_local_asr(pkg_root=self.root)
        self.assertFalse(result["stopped"])
        self.assertIn("not a managed", result["reason"])
        self.assertFalse(state_file.exists())

    def test_live_status_health_file_and_owned_cleanup(self) -> None:
        status_file = self.root / "status.json"
        entered = threading.Event()
        release = threading.Event()
        def slow_transcribe(*_args):
            entered.set(); release.wait(2)
            return {"text": "ok", "duration": 12.0, "segments": [{"text": "ok"}]}
        server = create_asr_http_server(port=0, transcriber=slow_transcribe, status_file=status_file)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        body = b'--b\r\nContent-Disposition: form-data; name="file"; filename="episode.wav"\r\nContent-Type: audio/wav\r\n\r\naudio\r\n--b--\r\n'
        request = Request(f"http://127.0.0.1:{server.server_address[1]}/v1/audio/transcriptions", data=body, headers={"Content-Type": "multipart/form-data; boundary=b"})
        result = []
        def send_request():
            with urlopen(request, timeout=3) as response:
                result.append(response.read())
        client = threading.Thread(target=send_request, daemon=True); client.start()
        try:
            self.assertTrue(entered.wait(1))
            with urlopen(f"http://127.0.0.1:{server.server_address[1]}/health") as response:
                health = json.loads(response.read())
            self.assertEqual(health["status"], "transcribing")
            self.assertEqual(health["current_job"]["filename"], "episode.wav")
            self.assertEqual(health["current_job"]["stage"], "transcribing")
            self.assertGreaterEqual(health["current_job"]["elapsed_seconds"], 0)
            self.assertEqual(health["queued_jobs"], 0)
            self.assertEqual(json.loads(status_file.read_text())["status"], "transcribing")
            queued_client = threading.Thread(target=send_request, daemon=True); queued_client.start()
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                with urlopen(f"http://127.0.0.1:{server.server_address[1]}/health") as response:
                    queued_health = json.loads(response.read())
                if queued_health["queued_jobs"]:
                    break
                time.sleep(0.02)
            self.assertEqual(queued_health["queued_jobs"], 1)
            release.set(); client.join(2)
            queued_client.join(2)
            with urlopen(f"http://127.0.0.1:{server.server_address[1]}/health") as response:
                done = json.loads(response.read())
            self.assertEqual(done["last_job"]["status"], "ok")
            self.assertEqual(done["last_job"]["filename"], "episode.wav")
        finally:
            release.set(); server._kw_stop_heartbeat.set(); server.shutdown(); server.server_close()
        self.assertTrue(cleanup_own_state_file(status_file))
        status_file.write_text(json.dumps({"pid": os.getpid()+1}), encoding="utf-8")
        self.assertFalse(cleanup_own_state_file(status_file))

    def test_status_reports_startup_while_daemon_awaits_live_status(self) -> None:
        state_file = asr_manager.asr_state_file(pkg_root=self.root)
        state_file.parent.mkdir()
        state_file.write_text(json.dumps({"pid": 123}), encoding="utf-8")
        with (
            mock.patch.object(asr_manager, "_probe_health", return_value=None),
            mock.patch.object(asr_manager, "_is_managed_asr_process", return_value=True),
        ):
            status = asr_status(pkg_root=self.root)
        self.assertTrue(status["managed_daemon_running"])
        self.assertIsNone(status["live_status"])
        self.assertEqual(status["progress_summary"], "Starting / loading model · awaiting live status")

    def test_status_file_fallback_log_cleaning_and_dashboard(self) -> None:
        runtime = self.root / ".asr-runtime"; runtime.mkdir()
        endpoint = "http://127.0.0.1:8099/v1/audio/transcriptions"
        asr_manager.asr_state_file(pkg_root=self.root).write_text(json.dumps({"pid": 123, "endpoint": endpoint, "engine": "whisper", "model": "m"}), encoding="utf-8")
        asr_manager.asr_status_file(pkg_root=self.root).write_text(json.dumps({"pid": 123, "engine": "whisper", "model": "m", "status": "transcribing", "queued_jobs": 2, "current_job": {"stage": "transcribing", "filename": "ep.wav", "chunk_index": 2, "chunk_total": 4, "percent": 50, "elapsed_seconds": 3}, "idle_timeout": 900, "last_job": {"status": "ok", "filename": "old.wav"}}), encoding="utf-8")
        log = asr_manager.asr_log_file(pkg_root=self.root); log.write_text("bar 10%\rbar 50%\rbar 90%\nnext\n", encoding="utf-8")
        with mock.patch.object(asr_manager, "_probe_health", return_value=None), mock.patch.object(asr_manager, "_is_managed_asr_process", return_value=True), mock.patch.object(asr_manager, "_installed_asr_engines", return_value=[]):
            status = asr_status(pkg_root=self.root)
        self.assertEqual(status["live_status_source"], "status_file")
        self.assertEqual(status["live_status"]["status"], "transcribing")
        self.assertEqual(read_asr_log_tail(log), ["bar 90%", "next"])
        panel = format_asr_status_panel(status)
        for text in ("RUNNING (status_file)", "ep.wav", "2/4 (50%)", "Progress:", "Queued: 2", "Recent Log Tail"):
            self.assertIn(text, panel)
        for live, expected in (({"status":"loading_model"}, "loading_model"), ({"status":"idle", "idle_timeout":900, "idle_seconds":120}, "auto-sleep in 780s")):
            self.assertIn(expected, format_asr_status_panel({"live_status":live, "endpoint_online":True}))
        self.assertIn("OFFLINE", format_asr_status_panel({"live_status":None, "endpoint_online":False}))

    def test_rotate_asr_log_if_needed(self) -> None:
        log_path = self.root / "server.log"
        log_path.write_bytes(b"12345")
        self.assertTrue(asr_manager.rotate_asr_log_if_needed(log_path, max_bytes=4))
        self.assertEqual(log_path.with_suffix(".log.1").read_bytes(), b"12345")
        self.assertFalse(log_path.exists())

    def test_setup_local_asr_emits_stage_progress(self) -> None:
        messages: list[str] = []
        res = setup_local_asr(
            self.vault,
            engine="whisper",
            port=8012,
            pkg_root=self.root,
            install_deps=False,
            progress_fn=messages.append,
        )
        self.assertEqual(res["engine"], "whisper")
        self.assertIn("download_hints", res)
        hints = res["download_hints"]
        self.assertEqual(hints["estimated_download_size"], "~1.6 GB")
        self.assertTrue(hints["cache_dir"])
        self.assertTrue(hints["hf_endpoint"])
        self.assertIn("hf-mirror.com", hints["mirror_hint"])
        self.assertTrue(any("[3/3] Configured local ASR (whisper /" in m for m in messages))
        self.assertTrue(any("Model weights (~1.6 GB)" in m and "hf-mirror.com" in m for m in messages))

        # Verify venv + pip install stages emit [1/3], [2/3], [3/3] when mocked.
        full_messages: list[str] = []
        fake_check = subprocess.CompletedProcess([], 1, "", "")
        fake_ok = subprocess.CompletedProcess([], 0, "", "")

        def fake_run(cmd, *args, **kwargs):
            if "-m" in cmd and "venv" in cmd:
                vpy = asr_manager.asr_venv_python(pkg_root=self.root)
                vpy.parent.mkdir(parents=True, exist_ok=True)
                vpy.write_text("#!/bin/sh\n", encoding="utf-8")
                return fake_ok
            if "-c" in cmd:
                return fake_check
            return fake_ok

        with mock.patch.object(asr_manager.subprocess, "run", side_effect=fake_run):
            setup_local_asr(
                self.vault,
                engine="whisper",
                port=8013,
                pkg_root=self.root,
                install_deps=True,
                progress_fn=full_messages.append,
            )
        self.assertTrue(any("[1/3] Creating isolated ASR virtualenv" in m for m in full_messages))
        self.assertTrue(any("[2/3] Installing " in m for m in full_messages))
        self.assertTrue(any("[3/3] Configured local ASR (whisper /" in m for m in full_messages))

    def test_setup_local_asr_prefers_uv_and_upgrades_pip_on_fallback_and_uses_persistent_wheel_dir(self) -> None:
        cmds: list[list[str]] = []
        fake_check = subprocess.CompletedProcess([], 1, "", "")
        fake_ok = subprocess.CompletedProcess([], 0, "", "")

        def fake_run(cmd, *args, **kwargs):
            cmds.append(list(cmd))
            if "-m" in cmd and "venv" in cmd:
                vpy = asr_manager.asr_venv_python(pkg_root=self.root)
                vpy.parent.mkdir(parents=True, exist_ok=True)
                vpy.write_text("#!/bin/sh\n", encoding="utf-8")
                return fake_ok
            if "-c" in cmd:
                return fake_check
            return fake_ok

        # 1. With uv on PATH, uses `uv pip install --python <vpy>`.
        with (
            mock.patch("shutil.which", return_value="/usr/local/bin/uv"),
            mock.patch.object(asr_manager.subprocess, "run", side_effect=fake_run),
        ):
            setup_local_asr(self.vault, engine="whisper", port=8014, pkg_root=self.root, install_deps=True)
        self.assertTrue(any(c[:4] == ["/usr/local/bin/uv", "pip", "install", "--python"] for c in cmds))

        # 2. Without uv on PATH, upgrades pip + packaging before installing engine packages.
        cmds.clear()
        with (
            mock.patch("shutil.which", return_value=None),
            mock.patch.object(asr_manager.subprocess, "run", side_effect=fake_run),
        ):
            setup_local_asr(self.vault, engine="whisper", port=8014, pkg_root=self.root, install_deps=True)
        upgrade_cmds = [c for c in cmds if "--upgrade" in c and "packaging" in c]
        self.assertEqual(len(upgrade_cmds), 1)

        # 3. Packaged wheel layout (no pyproject.toml at package_root) stores .venv-asr persistently under ~/.local/share/transfolio.
        with mock.patch.object(asr_manager, "package_root", return_value=self.root / "site-packages"):
            self.assertEqual(
                asr_manager.asr_venv_dir(),
                Path(os.environ["HOME"]) / ".local" / "share" / "transfolio" / ".venv-asr",
            )


if __name__ == "__main__":
    unittest.main()
