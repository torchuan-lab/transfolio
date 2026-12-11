"""Offline unit and mock-server tests for hardware probing and local model runtime."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from knowledge_wiki.asr import (
    read_vault_asr_config,
    resolve_asr_adapter,
    write_vault_asr_config,
)
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.hardware import (
    HardwareProfile,
    enforce_free_disk_guard,
    load_model_presets,
    recommend_tier,
)
from knowledge_wiki.human_format import render_human_response
from knowledge_wiki.installer import run_doctor
from knowledge_wiki.model_client import (
    ModelClient,
    configure_model_slot,
    detect_local_models,
    get_model_status,
    inspect_omlx_install,
    probe_loopback_slot,
    read_omlx_settings_hint,
    setup_model_preset,
)
from knowledge_wiki.vault import (
    init_vault,
    load_vault,
    read_vault_config,
    save_vault_config,
)

SRC = Path(__file__).resolve().parents[1] / "src"


def _cli(args: list[str], env: dict[str, str]) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, "-m", "knowledge_wiki", *args],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(SRC), **env},
        timeout=30,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout)


class HardwareRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        gitconfig = self.home / ".gitconfig"
        gitconfig.write_text("[user]\n\tname = Model Test\n\temail = model@example.test\n", encoding="utf-8")
        self.env = {
            "HOME": str(self.home),
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def profile(self, ram: float, disk: float, accelerator: str = "apple_silicon", vram: float | None = None) -> HardwareProfile:
        return HardwareProfile("Darwin", "arm64", "Apple M-Test", accelerator, ram, None, vram, disk, "/tmp")

    def make_vault(self, name: str = "vault") -> Path:
        path = self.base / name
        with patch.dict(os.environ, self.env):
            init_vault(path)
        return path

    def test_configured_slot_probe_distinguishes_readiness_capability_and_auth(self):
        endpoint = "http://127.0.0.1:8001/v1"
        entries = {"data": [
            {"id": "voice", "model_type": "audio_stt", "owned_by": "omlx"},
            {"id": "chat", "model_type": "llm", "owned_by": "omlx"},
        ]}
        with patch("knowledge_wiki.model_client._request_json", return_value=(200, entries)) as request:
            self.assertEqual(probe_loopback_slot("asr", endpoint, "voice"), "ready")
            self.assertEqual(probe_loopback_slot("llm_local", endpoint, "voice"), "model_not_ready")
            self.assertEqual(probe_loopback_slot("llm_local", endpoint, "chat"), "ready")
            self.assertEqual(probe_loopback_slot("asr", endpoint, "absent"), "model_not_ready")
            request.assert_called_with("http://127.0.0.1:8001/v1/models", 2.0, None)
            request.reset_mock()
            self.assertEqual(probe_loopback_slot("llm_local", "https://example.test", "chat"), "loopback_required")
            request.assert_not_called()
            with patch.dict(os.environ, {"FOLIO_TEST_TOKEN": "test-probe-token"}):
                request.return_value = (401, None)
                self.assertEqual(probe_loopback_slot("llm_local", endpoint, "chat", "FOLIO_TEST_TOKEN"), "auth_required")
                self.assertEqual(request.call_args.args[2], {"Authorization": "Bearer test-probe-token"})
            request.side_effect = OSError
            self.assertEqual(probe_loopback_slot("asr", endpoint, "voice"), "offline")
            request.side_effect = [(404, None), (404, None), (200, {"ok": True, "engine": "whisper", "model": "voice"})]
            self.assertEqual(probe_loopback_slot("asr", endpoint, "voice"), "ready")

    def test_six_tiers_disk_downgrade_and_cpu_only(self) -> None:
        cases = [
            (0, 0, "cloud-assist"),
            (8, 20, "compact-8g"),
            (16, 25, "baseline-16g"),
            (24, 35, "pro-24g"),
            (32, 50, "studio-32g-48g"),
            (64, 70, "flagship-64g-plus"),
        ]
        for ram, disk, tier in cases:
            self.assertEqual(recommend_tier(self.profile(ram, disk))["tier"], tier)
        downgraded = recommend_tier(self.profile(64, 40))
        self.assertEqual(downgraded["tier"], "pro-24g")
        self.assertTrue(downgraded["warnings"])
        self.assertEqual(recommend_tier(self.profile(128, 100, "cpu_only"))["tier"], "cloud-assist")
        self.assertEqual(len(load_model_presets()["tiers"]), 6)

    def test_disk_guard_blocks_under_15gb(self) -> None:
        with self.assertRaises(WikiError) as caught:
            enforce_free_disk_guard(14.9)
        self.assertEqual(caught.exception.error_code, ErrorCode.RESOURCE_GUARD_BLOCKED)
        self.assertEqual(caught.exception.repair_hints["guard_type"], "min_free_disk_gb")

    def test_omlx_settings_never_expose_auth_key(self) -> None:
        root = self.home / ".omlx"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "omlx").touch()
        (root / "settings.json").write_text(
            json.dumps(
                {
                    "server": {"host": "127.0.0.1", "port": 9123},
                    "cache": {"ssd_cache_max_size": "92GB"},
                    "auth": {"api_key": "secret-do-not-return"},
                }
            ),
            encoding="utf-8",
        )
        hint = read_omlx_settings_hint(self.home)
        self.assertEqual(hint["port"], 9123)
        self.assertEqual(hint["ssd_cache_max_gb"], 92.0)
        self.assertNotIn("secret-do-not-return", json.dumps(hint))
        install = inspect_omlx_install(self.home)
        self.assertTrue(install["installed"])
        self.assertEqual(install["start_command"], "omlx start")

    def test_model_client_single_v1_url_headers_repair_and_error_codes(self) -> None:
        def make_resp(content: str | None) -> MagicMock:
            obj = MagicMock()
            obj.__enter__.return_value = obj
            obj.read.return_value = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
            return obj

        opener = MagicMock()
        opener.open.side_effect = [
            make_resp(None),
            make_resp('<think>plan</think>\n```json\n{"ok": true}\n```'),
        ]
        with patch("knowledge_wiki.model_client._opener", return_value=opener):
            client = ModelClient("http://127.0.0.1:8001/v1", "demo")
            result = client.chat(
                [{"role": "user", "content": "json"}],
                json_schema={"name": "answer", "schema": {"type": "object"}},
                validator=lambda value: [] if value.get("ok") else ["ok must be true"],
            )
        self.assertEqual(result, {"ok": True})
        req = opener.open.call_args_list[0].args[0]
        self.assertEqual(req.full_url, "http://127.0.0.1:8001/v1/chat/completions")
        payload = json.loads(req.data)
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(req.get_header("X-omlx-cache-store"), "off")

        opener_fail = MagicMock()
        opener_fail.open.side_effect = [make_resp("[]"), make_resp("null"), make_resp("nope")]
        with patch("knowledge_wiki.model_client._opener", return_value=opener_fail):
            with self.assertRaises(WikiError) as caught:
                ModelClient("http://127.0.0.1:8001/v1", "demo").chat([], json_schema={"type": "object"}, max_repairs=2)
        self.assertEqual(caught.exception.error_code, ErrorCode.MODEL_FAILED)

        opener_500 = MagicMock()
        opener_500.open.side_effect = urllib.error.HTTPError("url", 502, "bad gateway", {}, None)
        with patch("knowledge_wiki.model_client._opener", return_value=opener_500):
            with self.assertRaises(WikiError) as caught500:
                ModelClient("http://127.0.0.1:8001/v1", "demo").chat([])
        self.assertEqual(caught500.exception.error_code, ErrorCode.MODEL_FAILED)

        opener_down = MagicMock()
        opener_down.open.side_effect = OSError("connection refused")
        with patch("knowledge_wiki.model_client._opener", return_value=opener_down):
            with self.assertRaises(WikiError) as caught_down:
                ModelClient("http://127.0.0.1:8001/v1", "demo").chat([])
        self.assertEqual(caught_down.exception.error_code, ErrorCode.MODEL_UNAVAILABLE)

    def test_schema_fallback_preserves_schema_in_prompt(self) -> None:
        def make_resp(text: str) -> MagicMock:
            obj = MagicMock()
            obj.__enter__.return_value = obj
            obj.read.return_value = json.dumps({"choices": [{"message": {"content": text}}]}).encode()
            return obj

        opener = MagicMock()
        opener.open.side_effect = [
            urllib.error.HTTPError("url", 400, "bad schema", {}, None),
            make_resp('{"answer": 42}'),
        ]
        with patch("knowledge_wiki.model_client._opener", return_value=opener):
            result = ModelClient("http://127.0.0.1:8000", "demo").chat(
                [{"role": "user", "content": "solve"}],
                json_schema={"type": "object", "properties": {"answer": {"type": "integer"}}},
            )
        self.assertEqual(result, {"answer": 42})
        second_payload = json.loads(opener.open.call_args_list[1].args[0].data)
        self.assertNotIn("response_format", second_payload)
        self.assertIn("answer", second_payload["messages"][-1]["content"])

    def test_setup_configure_status_legacy_asr_and_secret_rejection(self) -> None:
        vault_path = self.make_vault()
        vault = load_vault(vault_path)
        cfg = read_vault_config(vault)
        cfg["future_extension"] = {"keep": True}
        cfg["asr"] = {"endpoint": "http://127.0.0.1:8000/v1/audio/transcriptions", "model": "legacy-asr"}
        save_vault_config(vault, cfg)

        status_legacy = get_model_status(vault, home_dir=self.home, hardware_override=self.profile(16, 40), probe_timeout=0.1)
        self.assertEqual(status_legacy["asr_resolution_source"], "legacy.asr")
        self.assertEqual(status_legacy["slots"]["asr"]["model"], "legacy-asr")
        self.assertIn("Model Runtime Status", render_human_response("model-status", status_legacy))

        with self.assertRaises(WikiError) as bad_env:
            configure_model_slot(vault, slot="chat", api_key_env="sk-do-not-echo-this-secret-123456")
        self.assertEqual(bad_env.exception.error_code, ErrorCode.INVALID_INPUT)
        self.assertNotIn("sk-do-not-echo-this-secret-123456", str(bad_env.exception))

        setup_res = setup_model_preset(vault, preset="baseline-16g", prefer="bilingual", home_dir=self.home, hardware_override=self.profile(16, 40))
        self.assertEqual(setup_res["models"]["llm_local"]["model"], "mlx-community/Qwen3.5-9B-MLX-4bit")
        self.assertEqual(setup_res["models"]["asr"]["endpoint"], "http://127.0.0.1:8000/v1/audio/transcriptions")

        configured = configure_model_slot(vault, slot="chat", endpoint="https://api.example.test", model="custom-chat", api_key_env="OPENAI_API_KEY", max_context_tokens=16384, disable_thinking=False)
        self.assertEqual(configured["slot"], "llm_local")
        self.assertEqual(configured["config"]["endpoint"], "https://api.example.test/v1")
        self.assertFalse(configured["config"]["disable_thinking"])

        saved = read_vault_config(vault)
        self.assertEqual(saved["future_extension"], {"keep": True})
        status_new = get_model_status(vault, home_dir=self.home, hardware_override=self.profile(16, 40), probe_timeout=0.1)
        self.assertEqual(status_new["asr_resolution_source"], "models.asr")

        doctor = run_doctor(home_dir=self.home, vault_path=vault_path)
        self.assertIn("local_runtime", doctor)
        self.assertIn("Local Runtime:", render_human_response("doctor", doctor))

    def test_model_asr_config_resolves_and_normalizes_endpoint(self) -> None:
        vault = load_vault(self.make_vault("model-asr-vault"))
        configured = configure_model_slot(
            vault,
            slot="asr",
            endpoint="http://127.0.0.1:8001/v1",
            model="custom-asr",
            api_key_env="ASR_API_KEY",
        )
        self.assertEqual(configured["config"]["endpoint"], "http://127.0.0.1:8001/v1/audio/transcriptions")

        cfg = read_vault_asr_config(vault)
        self.assertEqual(cfg["endpoint"], "http://127.0.0.1:8001/v1/audio/transcriptions")
        self.assertEqual(cfg["model"], "custom-asr")
        self.assertEqual(cfg["api_key_env"], "ASR_API_KEY")
        self.assertEqual(cfg["backend"], "openai-compatible")
        adapter = resolve_asr_adapter("auto", vault=vault)
        self.assertEqual(adapter.endpoint, "http://127.0.0.1:8001/v1/audio/transcriptions")
        self.assertEqual(adapter.model, "custom-asr")
        self.assertEqual(adapter.api_key_env, "ASR_API_KEY")

    def test_applied_local_detection_configures_auto_asr_adapter(self) -> None:
        class OmlxHandler(BaseHTTPRequestHandler):
            def log_message(self, *_: object) -> None:
                pass

            def do_GET(self) -> None:
                if self.path == "/health":
                    body = {"status": "healthy", "engine_pool": {"final_ceiling": 16 * 1024**3}}
                elif self.path == "/v1/models":
                    body = {"data": [{"id": "Qwen3-ASR-1.7B-8bit", "owned_by": "omlx", "model_type": "audio_stt"}]}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), OmlxHandler)
        except PermissionError:
            self.skipTest("sandbox does not permit local socket binding")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            (self.home / ".omlx").mkdir(exist_ok=True)
            (self.home / ".omlx" / "settings.json").write_text(
                json.dumps({"server": {"host": "127.0.0.1", "port": server.server_port}}), encoding="utf-8"
            )
            vault = load_vault(self.make_vault("detected-asr-vault"))
            result = detect_local_models(
                vault=vault,
                apply=True,
                home_dir=self.home,
                probe_ports=[],
                hardware_override=self.profile(32, 40),
            )
            self.assertTrue(result["applied"])
            cfg = read_vault_asr_config(vault)
            self.assertEqual(cfg["endpoint"], f"http://127.0.0.1:{server.server_port}/v1/audio/transcriptions")
            self.assertEqual(cfg["model"], "Qwen3-ASR-1.7B-8bit")
            adapter = resolve_asr_adapter("auto", vault=vault)
            self.assertEqual(adapter.endpoint, cfg["endpoint"])
            self.assertEqual(adapter.model, cfg["model"])
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()

    def test_model_asr_takes_precedence_over_legacy_and_legacy_still_works(self) -> None:
        vault = load_vault(self.make_vault("asr-precedence-vault"))
        cfg_path = vault.config_path
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        data["asr"] = {"endpoint": "https://legacy.example.test/v1/audio/transcriptions", "model": "legacy"}
        data["models"] = {"asr": {"endpoint": "https://model.example.test/v1", "model": "preferred"}}
        cfg_path.write_text(json.dumps(data), encoding="utf-8")
        cfg = read_vault_asr_config(vault)
        self.assertEqual(cfg["endpoint"], "https://model.example.test/v1/audio/transcriptions")
        self.assertEqual(cfg["model"], "preferred")
        adapter = resolve_asr_adapter("auto", vault=vault)
        self.assertEqual(adapter.endpoint, cfg["endpoint"])
        self.assertEqual(adapter.model, "preferred")

        data.pop("models")
        cfg_path.write_text(json.dumps(data), encoding="utf-8")
        legacy = read_vault_asr_config(vault)
        self.assertEqual(legacy["endpoint"], "https://legacy.example.test/v1/audio/transcriptions")
        self.assertEqual(legacy["model"], "legacy")
        legacy_adapter = resolve_asr_adapter("auto", vault=vault)
        self.assertEqual(legacy_adapter.endpoint, legacy["endpoint"])
        self.assertEqual(legacy_adapter.model, "legacy")

    def test_asr_write_clears_or_supersedes_model_slot(self) -> None:
        vault = load_vault(self.make_vault("asr-write-vault"))
        data = json.loads(vault.config_path.read_text(encoding="utf-8"))
        data["asr"] = {"endpoint": "https://legacy.example.test/v1/audio/transcriptions"}
        data["models"] = {"asr": {"endpoint": "https://model.example.test/v1", "model": "stale"}, "llm_local": {"keep": True}}
        vault.config_path.write_text(json.dumps(data), encoding="utf-8")

        write_vault_asr_config(vault, None)
        cleared = json.loads(vault.config_path.read_text(encoding="utf-8"))
        self.assertNotIn("asr", cleared)
        self.assertNotIn("asr", cleared["models"])
        self.assertEqual(read_vault_asr_config(vault), None)

        data["models"]["asr"] = {"endpoint": "https://model.example.test/v1", "model": "stale"}
        vault.config_path.write_text(json.dumps(data), encoding="utf-8")
        new_cfg = {"endpoint": "https://new.example.test/v1/audio/transcriptions", "model": "new"}
        write_vault_asr_config(vault, new_cfg)
        resolved = read_vault_asr_config(vault)
        self.assertEqual(resolved["endpoint"], new_cfg["endpoint"])
        self.assertEqual(resolved["model"], "new")

    def test_local_omlx_ollama_detection_apply_and_cli_roundtrip(self) -> None:
        class OmlxHandler(BaseHTTPRequestHandler):
            auth = False

            def log_message(self, *_: object) -> None:
                pass

            def do_GET(self) -> None:
                if self.path == "/health":
                    body = {"status": "healthy", "engine_pool": {"final_ceiling": 16 * 1024**3, "current_model_memory": 6 * 1024**3}}
                elif self.path == "/v1/models" and self.auth:
                    self.send_response(401)
                    self.end_headers()
                    return
                elif self.path == "/v1/models":
                    body = {
                        "data": [
                            {"id": "Qwen3.5-4B-MLX-4bit", "owned_by": "omlx", "model_type": "vlm"},
                            {"id": "Qwen3.5-9B-MLX-4bit", "owned_by": "omlx", "model_type": "vlm"},
                            {"id": "Qwen3-ASR-1.7B-8bit", "owned_by": "omlx", "model_type": "audio_stt"},
                        ]
                    }
                elif self.path == "/v1/models/status":
                    body = {
                        "models": [
                            {"id": "Qwen3.5-9B-MLX-4bit", "max_context_window": 32768, "loaded": True},
                            {"id": "Qwen3.5-4B-MLX-4bit", "max_context_window": 32768, "loaded": False},
                        ]
                    }
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw)

        class OllamaHandler(BaseHTTPRequestHandler):
            def log_message(self, *_: object) -> None:
                pass

            def do_GET(self) -> None:
                if self.path == "/api/tags":
                    raw = json.dumps({"models": [{"name": "qwen3:8b", "digest": "abc"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self.send_response(404)
                    self.end_headers()

        try:
            omlx_srv = ThreadingHTTPServer(("127.0.0.1", 0), OmlxHandler)
            ollama_srv = ThreadingHTTPServer(("127.0.0.1", 0), OllamaHandler)
        except PermissionError:
            self.skipTest("sandbox does not permit local socket binding")

        t1 = threading.Thread(target=omlx_srv.serve_forever, daemon=True)
        t2 = threading.Thread(target=ollama_srv.serve_forever, daemon=True)
        t1.start()
        t2.start()
        try:
            root = self.home / ".omlx"
            root.mkdir(exist_ok=True)
            (root / "settings.json").write_text(
                json.dumps({"server": {"host": "127.0.0.1", "port": omlx_srv.server_port}, "cache": {"ssd_cache_max_size": "92GB"}}),
                encoding="utf-8",
            )
            vault_path = self.make_vault("apply-vault")
            vault = load_vault(vault_path)
            result = detect_local_models(
                vault=vault,
                apply=True,
                home_dir=self.home,
                probe_ports=[ollama_srv.server_port],
                hardware_override=self.profile(32, 21),
            )
            self.assertTrue(result["applied"])
            # Prefers loaded 9B model over alphabetical 4B on 32GB machine.
            self.assertEqual(result["recommended_slots"]["llm_local"]["model"], "Qwen3.5-9B-MLX-4bit")
            self.assertEqual(result["recommended_slots"]["llm_local"]["endpoint"], f"http://127.0.0.1:{omlx_srv.server_port}/v1")
            self.assertTrue(result["recommended_slots"]["llm_local"]["disable_thinking"])
            self.assertEqual(result["recommended_slots"]["asr"]["endpoint"], f"http://127.0.0.1:{omlx_srv.server_port}/v1/audio/transcriptions")
            self.assertEqual(len(result["detected_servers"]), 2)
            self.assertEqual(result["detected_servers"][1]["engine"], "ollama")
            self.assertEqual(result["detected_servers"][0]["models"][1]["max_context_window"], 32768)
            self.assertIn("Local Model Detection", render_human_response("model-detect", result))

            status = get_model_status(vault, home_dir=self.home, hardware_override=self.profile(32, 21))
            self.assertTrue(status["slots"]["llm_local"]["reachable"])
            self.assertTrue(status["slots"]["asr"]["reachable"])

            OmlxHandler.auth = True
            auth_res = detect_local_models(home_dir=self.home, probe_ports=[], hardware_override=self.profile(32, 60))
            self.assertTrue(auth_res["detected_servers"][0]["auth_required"])
            self.assertTrue(any("Authentication required" in w for w in auth_res["warnings"]))

            code, cli_payload = _cli(["model", "status", "--vault", str(vault_path)], self.env)
            self.assertEqual(code, 0)
            self.assertTrue(cli_payload["ok"])
            self.assertEqual(cli_payload["command"], "model-status")
        finally:
            omlx_srv.shutdown()
            ollama_srv.shutdown()
            t1.join(timeout=2)
            t2.join(timeout=2)
            omlx_srv.server_close()
            ollama_srv.server_close()


if __name__ == "__main__":
    unittest.main()
