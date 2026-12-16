"""Offline tests for guarded automatic digest generation."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from knowledge_wiki.auto_digest import (
    ClaudeDigestRunner,
    CodexDigestRunner,
    CustomCommandDigestRunner,
    _validate_config,
    configure_auto_digest,
    read_auto_digest_config,
    resolve_digest_runner,
    run_auto_digest,
)
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.vault import init_vault, load_vault


class Runner:
    def __init__(self, callback):
        self.callback = callback
        self.calls = []

    def run(self, vault, prompt, *, timeout_seconds):
        self.calls.append(prompt)
        return self.callback(vault, len(self.calls))


class TestAutoDigest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "vault"
        init_vault(self.root)
        self.vault = load_vault(self.root)
        self.source = "source-demo"
        version = "v1"
        source_dir = self.vault.sources_dir / self.source / version
        source_dir.mkdir(parents=True)
        (source_dir / "evidence.md").write_text("Evidence", encoding="utf-8")
        self.vault.source_registry_dir.mkdir(parents=True, exist_ok=True)
        (self.vault.source_registry_dir / f"{self.source}.json").write_text(
            json.dumps({"source_id": self.source, "current_version": version}),
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_cli_runners_filter_environment_and_claude_tools(self):
        for runner, own_key, own_value, excluded in (
            (ClaudeDigestRunner(), "ANTHROPIC_API_KEY", "claude-secret", "OPENAI_API_KEY"),
            (CodexDigestRunner(), "OPENAI_API_KEY", "codex-secret", "ANTHROPIC_API_KEY"),
        ):
            env = {own_key: own_value, excluded: "cross-provider", "AWS_SECRET_ACCESS_KEY": "aws-secret",
                   "GITHUB_TOKEN": "github-secret", "STRIPE_API_KEY": "stripe-secret", "PATH": "/bin"}
            observed = {}
            with patch.dict(os.environ, env, clear=True), patch(
                "knowledge_wiki.auto_digest.subprocess.run",
                side_effect=lambda *args, _observed=observed, **kwargs: _observed.update(kwargs)
                or SimpleNamespace(returncode=0, stdout="", stderr=""),
            ):
                runner._invoke(self.vault, ["cli"], 10)
            child_env = observed["env"]
            self.assertEqual(child_env[own_key], own_value)
            self.assertEqual(child_env["TRANSFOLIO_VAULT"], str(self.vault.root))
            for secret in (excluded, "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "STRIPE_API_KEY"):
                self.assertNotIn(secret, child_env)

        with patch("knowledge_wiki.auto_digest.shutil.which", return_value="/usr/bin/claude"), patch.object(
            ClaudeDigestRunner, "_invoke", return_value={}
        ) as invoke:
            ClaudeDigestRunner().run(self.vault, "prompt", timeout_seconds=2)
        self.assertEqual(invoke.call_args.args[1][-1], "Read,Write,Edit")

    def test_config_defaults_persists_and_validates(self):
        self.assertFalse(read_auto_digest_config(self.vault)["enabled"])
        cfg = configure_auto_digest(self.vault, enabled=True, max_digests_per_day=4)
        self.assertEqual(cfg["max_digests_per_day"], 4)
        self.assertTrue(read_auto_digest_config(self.vault)["enabled"])
        for kwargs in ({"max_digests_per_day": -1}, {"backend": "wat"}):
            with self.assertRaises(WikiError):
                configure_auto_digest(self.vault, **kwargs)

    def test_config_rejects_plaintext_secrets_without_changing_file(self):
        path = self.vault.config_path
        before = path.read_bytes()
        for value in ("run sk-1234567890abcdef", "Bearer abc123"):
            with self.subTest(value=value), self.assertRaises(WikiError) as caught:
                configure_auto_digest(self.vault, command_template=value)
            self.assertEqual(caught.exception.error_code, ErrorCode.INVALID_INPUT)
            self.assertEqual(path.read_bytes(), before)


    def test_command_backend_explicitly_forwards_only_configured_env_names(self):
        config = configure_auto_digest(
            self.vault,
            backend="command",
            command_template="echo {{prompt_file}}",
            command_env_vars=["OPENAI_API_KEY", "OPENAI_API_KEY"],
        )
        self.assertEqual(config["command_env_vars"], ["OPENAI_API_KEY"])
        runner = resolve_digest_runner(
            "command",
            command_template=config["command_template"],
            allowed_env_vars=tuple(config["command_env_vars"]),
        )
        self.assertIsInstance(runner, CustomCommandDigestRunner)
        observed = {}
        with patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "selected", "UNSELECTED_SECRET": "stripped", "PATH": "/bin"},
            clear=True,
        ), patch(
            "knowledge_wiki.auto_digest.subprocess.run",
            side_effect=lambda *args, **kwargs: observed.update(kwargs)
            or SimpleNamespace(returncode=0, stdout="", stderr=""),
        ):
            runner._invoke(self.vault, ["cmd"], 10)
        self.assertEqual(observed["env"]["OPENAI_API_KEY"], "selected")
        self.assertNotIn("UNSELECTED_SECRET", observed["env"])
        for names in (["BAD-NAME"], ["OPENAI_API_KEY=secret"], "OPENAI_API_KEY"):
            with self.subTest(names=names), self.assertRaises(WikiError):
                _validate_config({"command_env_vars": names})

    def test_validates_success_and_repairs_once(self):
        report = {
            "valid": True,
            "errors": [],
            "quality_metrics": {"retention_ratio": 0.8},
        }
        runner = Runner(lambda vault, attempt: {})
        with patch(
            "knowledge_wiki.auto_digest.validate_digest", return_value=report
        ) as validate:
            result = run_auto_digest(self.vault, self.source, runner=runner)
        self.assertTrue(result["ok"])
        self.assertEqual(result["quality_metrics"]["retention_ratio"], 0.8)
        validate.assert_called_once()

        runner = Runner(lambda vault, attempt: {})
        with patch(
            "knowledge_wiki.auto_digest.validate_digest",
            side_effect=[
                {"valid": False, "errors": [{"error_code": "MISSING_SEGMENT"}]},
                report,
            ],
        ):
            repaired = run_auto_digest(self.vault, self.source, runner=runner)
        self.assertTrue(repaired["ok"])
        self.assertEqual(repaired["attempts"], 2)
        self.assertIn("MISSING_SEGMENT", runner.calls[1])

    def test_exhaustion_preserves_evidence_and_rejects_wiki_mutation(self):
        runner = Runner(lambda vault, attempt: {})
        with patch(
            "knowledge_wiki.auto_digest.validate_digest",
            return_value={
                "valid": False,
                "errors": [{"error_code": "OVER_COMPRESSED"}],
            },
        ):
            result = run_auto_digest(self.vault, self.source, runner=runner)
        self.assertFalse(result["ok"])
        self.assertTrue(
            (self.vault.sources_dir / self.source / "v1" / "evidence.md").is_file()
        )
        self.assertEqual(len(runner.calls), 2)

        runner = Runner(
            lambda vault, attempt: (
                (vault.wiki_dir / "illegal.md").write_text("bad", encoding="utf-8")
                or {}
            )
        )
        with self.assertRaises(WikiError) as caught:
            run_auto_digest(self.vault, self.source, runner=runner)
        self.assertEqual(caught.exception.error_code, "VALIDATION_FAILED")

    def test_source_limit_and_missing_cli(self):
        result = run_auto_digest(
            self.vault, self.source, max_source_chars=1, runner=Runner(lambda *_: {})
        )
        self.assertEqual(result["reason"], "exceeds_max_source_chars")
        with patch("knowledge_wiki.auto_digest.shutil.which", return_value=None):
            with self.assertRaises(WikiError) as caught:
                resolve_digest_runner("codex")
        self.assertEqual(caught.exception.error_code, ErrorCode.ADAPTER_UNSUPPORTED)

    def test_nested_agent_runner_failure_fails_fast_with_direct_authoring_hint(self):
        class _FailingCodexRunner(Runner):
            backend_name = "codex"

        runner = _FailingCodexRunner(
            lambda _vault, _attempt: {"returncode": 1, "stdout": "", "stderr": "sandbox network blocked"}
        )
        with patch.dict(os.environ, {"CODEX_SANDBOX": "seatbelt"}):
            result = run_auto_digest(self.vault, self.source, runner=runner)
        self.assertFalse(result["ok"])
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(result["error_code"], ErrorCode.INVALID_INPUT)
        self.assertIn("Draft the digest directly", result["message"])
        self.assertIn("sandbox network blocked", result["repair_hints"]["runner_stderr_tail"])

        # Outside an active agent session, non-zero runner stderr is still surfaced in diagnostics.
        runner2 = _FailingCodexRunner(
            lambda _vault, _attempt: {"returncode": 2, "stdout": "", "stderr": "codex auth missing"}
        )
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"CODEX_SANDBOX", "CODEX_THREAD_ID", "CODEX_CI", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"}
        }
        with patch.dict(os.environ, clean_env, clear=True):
            result2 = run_auto_digest(self.vault, self.source, runner=runner2)
        self.assertFalse(result2["ok"])
        self.assertEqual(result2["attempts"], 2)
        self.assertEqual(result2["repair_hints"]["runner_diagnostics"]["runner_returncode"], 2)
        self.assertIn("codex auth missing", result2["repair_hints"]["runner_diagnostics"]["runner_stderr_tail"])
