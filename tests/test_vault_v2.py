"""Offline tests for Vault v2 format and compatibility behavior."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from knowledge_wiki import CONTRACT_VERSION
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.human_format import render_human_response
from knowledge_wiki.installer import run_doctor
from knowledge_wiki.vault import (
    SUPPORTED_MAX_VAULT_FORMAT_VERSION,
    assert_no_plaintext_secrets,
    check_formal_tree_clean,
    init_vault,
    inspect_vault_format,
    load_vault,
    read_vault_config,
    run_git,
    save_vault_config,
    write_preferred_language,
)

SRC = Path(__file__).resolve().parents[1] / "src"


def cli(args: list[str], env: dict[str, str]) -> tuple[int, dict]:
    proc = subprocess.run([sys.executable, "-m", "knowledge_wiki", *args], capture_output=True,
                          text=True, env={**os.environ, "PYTHONPATH": str(SRC), **env}, timeout=30)
    return proc.returncode, json.loads(proc.stdout)


class VaultV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        gitconfig = self.home / ".gitconfig"
        gitconfig.write_text("[user]\n name = Vault Test\n email = test@example.test\n")
        self.env = {"HOME": str(self.home), "GIT_CONFIG_GLOBAL": str(gitconfig), "GIT_CONFIG_NOSYSTEM": "1"}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_vault(self, name: str = "vault") -> Path:
        path = self.base / name
        init_vault(path)
        return path

    def test_error_code_and_contract_version(self) -> None:
        self.assertEqual(ErrorCode.UNSUPPORTED_VAULT_VERSION, "UNSUPPORTED_VAULT_VERSION")
        self.assertEqual(CONTRACT_VERSION, "1.0")

    def test_fresh_vault_v2_whitelist_and_formal_tree_guard(self) -> None:
        path = self.make_vault()
        vault = load_vault(path)
        self.assertEqual(read_vault_config(vault)["vault_format_version"], 2)
        self.assertTrue((path / "notes").is_dir())
        self.assertTrue((path / "briefings").is_dir())
        gitignore = (path / ".gitignore").read_text()
        self.assertIn(".knowledge-wiki/*", gitignore)
        self.assertIn("!.knowledge-wiki/topics/", gitignore)
        for rel in ("notes/n.md", "briefings/b.md", ".knowledge-wiki/config.json", ".knowledge-wiki/metrics/m.jsonl"):
            target = path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("local")
        self.assertEqual(run_git(vault.root, ["status", "--porcelain"]).stdout, "")
        check_formal_tree_clean(vault)
        (path / ".knowledge-wiki/topics/sample.json").write_text("{}")
        self.assertTrue(run_git(vault.root, ["status", "--porcelain"]).stdout)
        with self.assertRaises(WikiError) as ctx:
            check_formal_tree_clean(vault)
        self.assertEqual(ctx.exception.error_code, ErrorCode.GIT_DIRTY_CONFLICT)

    def test_legacy_v1_read_only_write_preserves_unknown_keys_and_doctor(self) -> None:
        path = self.make_vault()
        config_path = path / ".knowledge-wiki/config.json"
        config = json.loads(config_path.read_text())
        config.pop("vault_format_version")
        config["future_key"] = {"kept": True}
        config_path.write_text(json.dumps(config, indent=2) + "\n")
        before = config_path.read_bytes()
        vault = load_vault(path)
        self.assertEqual(config_path.read_bytes(), before)
        write_preferred_language(vault, "zh-CN")
        updated = json.loads(config_path.read_text())
        self.assertEqual(updated["future_key"], {"kept": True})
        self.assertEqual(updated["preferred_language"], "zh-CN")
        before_doctor = config_path.read_bytes()
        doctor = run_doctor(home_dir=self.home, vault_path=path)
        self.assertEqual(doctor["vault_format"]["vault_format_version"], 1)
        self.assertFalse(doctor["vault_format"]["unsupported"])
        self.assertEqual(config_path.read_bytes(), before_doctor)
        self.assertIn("Vault Format: v1 (compatible)", render_human_response("doctor", doctor))

    def test_unsupported_future_vault_fails_load_and_status_but_doctor_reports(self) -> None:
        path = self.make_vault()
        config_path = path / ".knowledge-wiki/config.json"
        config = json.loads(config_path.read_text())
        config["vault_format_version"] = 99
        config_path.write_text(json.dumps(config))
        with self.assertRaises(WikiError) as ctx:
            load_vault(path)
        self.assertEqual(ctx.exception.error_code, ErrorCode.UNSUPPORTED_VAULT_VERSION)
        self.assertEqual(ctx.exception.repair_hints, {"found_version": 99, "supported_max_version": 2, "action": "folio update"})
        code, payload = cli(["status", "--vault", str(path)], self.env)
        self.assertEqual(code, 2)
        self.assertEqual(payload["error_code"], ErrorCode.UNSUPPORTED_VAULT_VERSION)
        self.assertEqual(payload["repair_hints"]["found_version"], 99)
        self.assertEqual(payload["repair_hints"]["supported_max_version"], SUPPORTED_MAX_VAULT_FORMAT_VERSION)
        self.assertEqual(payload["repair_hints"]["action"], "folio update")
        doctor = run_doctor(home_dir=self.home, vault_path=path)
        self.assertTrue(doctor["vault_format"]["unsupported"])
        self.assertEqual(doctor["vault_format"]["suggested_command"], "folio update")

    def test_inspect_symlink_escape_is_reported_without_doctor_crash(self) -> None:
        path = self.make_vault()
        outside = self.base / "outside.json"
        outside.write_text('{"vault_format_version": 99}')
        (path / ".knowledge-wiki/config.json").unlink()
        (path / ".knowledge-wiki/config.json").symlink_to(outside)
        result = inspect_vault_format(path)
        self.assertIsNone(result["vault_format_version"])
        self.assertIn("SCOPE_VIOLATION", result["error"])
        doctor = run_doctor(home_dir=self.home, vault_path=path)
        self.assertIn("SCOPE_VIOLATION", doctor["vault_format"]["error"])

    def test_secret_guard_rejects_credentials_without_echo_and_preserves_unknown(self) -> None:
        vault = load_vault(self.make_vault())
        safe = {"api_key_env": "OPENAI_API_KEY", "future": [1, {"x": True}]}
        save_vault_config(vault, safe)
        self.assertEqual(read_vault_config(vault), safe)
        payloads = [({key: "hidden-value"}, "hidden-value") for key in ("api_key", "openai_api_key", "auth_token", "cookie", "password", "authorization")]
        payloads += [({"field": value}, value) for value in ("sk-1234567890abcdef", "ghp_12345678901234567890", "AIza12345678901234567890", "Bearer hidden", "sessionid=hidden")]
        for payload, secret in payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(WikiError) as ctx:
                    assert_no_plaintext_secrets(payload)
                rendered = str(ctx.exception) + repr(ctx.exception.repair_hints)
                self.assertNotIn(secret, rendered)
                with self.assertRaises(WikiError):
                    save_vault_config(vault, payload)


if __name__ == "__main__":
    unittest.main()
