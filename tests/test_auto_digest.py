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
from knowledge_wiki.capture import import_local_file
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.vault import (
    init_vault,
    load_vault,
    sha256_file,
    write_preferred_language,
)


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
                {"valid": False, "errors": [{"error_code": "MISSING_SEGMENT", "repair_hints": {
                    "missing_segments": [{"id": 2}], "reason": "/tmp/synthetic-private-repair",
                }}]},
                report,
            ],
        ):
            repaired = run_auto_digest(self.vault, self.source, runner=runner)
        self.assertTrue(repaired["ok"])
        self.assertEqual(repaired["attempts"], 2)
        self.assertIn("MISSING_SEGMENT", runner.calls[1])
        self.assertIn('"missing_segments": [{"id": 2}]', runner.calls[1])
        self.assertNotIn("synthetic-private-repair", runner.calls[1])

    def test_external_digest_filters_every_attempt_and_validates_original(self):
        marker = "private-digest-fixture-abc"
        local_reference = "/tmp/synthetic-private-location/report.md"
        private_url = "http://127.0.0.1:8888/synthetic-private-location"
        source_file = Path(self.tmp.name) / f"{marker}.srt"
        source_file.write_text("1\n00:00:00,000 --> 00:00:04,000\nWe tested each sample twice.\n")
        source = import_local_file(
            self.vault, source_file, kind="transcript", source_id="public-test",
            title="Sample testing", language="en", public_safe=True,
        )
        write_preferred_language(self.vault, "en")
        public_url = "https://example.org/sample-testing"
        evidence = self.vault.root / source["evidence_path"]
        evidence_bytes, evidence_hash = evidence.read_bytes(), sha256_file(evidence)
        metadata_path = self.vault.root / source["metadata_path"]
        metadata = json.loads(metadata_path.read_text())
        metadata.update(
            original_url=public_url, canonical_url=private_url,
            attachments=[{"path": marker}], warnings=[marker],
        )
        metadata["details"].update(
            description="Public show notes", chapters=[{"title": "Testing", "notes": marker}],
            shownotes=local_reference, account=marker,
        )
        metadata_path.write_text(json.dumps(metadata))
        transcript_path = evidence.with_name("transcript.json")
        transcript = json.loads(transcript_path.read_text())
        transcript.update(model=marker, warnings=[marker])
        transcript["segments"][0].update(trace=marker, speaker=local_reference)
        transcript_path.write_text(json.dumps(transcript))
        registry = self.vault.source_registry_dir / "public-test.json"
        record = json.loads(registry.read_text())
        record.update(
            current_version=marker, title=marker, last_error={"message": marker},
            versions=[*record["versions"], {"version": marker}],
        )
        registry.write_text(json.dumps(record))
        (self.vault.state_dir / "glossary.json").write_text(json.dumps({"notes": marker}))
        head = self.vault.git_head()
        wiki = (self.vault.wiki_dir / "_index.md").read_bytes()
        observations = []
        evidence_link = f"../../../{source['evidence_path']}"

        def draft(staging, attempt):
            observations.append({
                staging.relpath(path): path.read_text() for path in staging.root.rglob("*")
                if path.is_file()
            })
            target = staging.root / source["suggested_digest_path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            broken = f"[Unexpected](missing/{marker})" if attempt == 1 else ""
            target.write_text(
                "---\ntype: transcript-digest\ntitle: Sample testing\ndescription: Testing method\n"
                f"resource: {public_url}\ntimestamp: 2026-01-01T00:00:00Z\n"
                "generated: digest-skill/v3.0\nverified: pending\nstatus: ready\ndepth: deep\ntags: []\n"
                f"sources:\n  - id: public-test\n    version: {source['version']}\n    path: {evidence_link}\n"
                f"---\n\n[Evidence]({evidence_link})\n\n{broken}\n\n"
                "### 00:00:00 - 00:00:04 | Test method\n\n[SEG-0001] We tested every sample twice.\n"
            )
            return {"returncode": 0, "stderr": marker}

        runner = Runner(draft)
        result = run_auto_digest(
            self.vault, "public-test", version=source["version"], runner=runner, context=marker,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["attempts"], 2)
        self.assertIn("BROKEN_LINK", runner.calls[1])
        for attempt, (prompt, files) in enumerate(zip(runner.calls, observations, strict=True), 1):
            with self.subTest(attempt=attempt):
                staged_evidence = files[source["evidence_path"]]
                for withheld in (marker, local_reference, private_url):
                    self.assertNotIn(withheld, prompt + json.dumps(files))
                self.assertNotIn(source_file.as_uri(), staged_evidence)
                self.assertFalse(any(path.endswith("/glossary.json") for path in files))
                self.assertEqual(staged_evidence.splitlines().index("## Transcript"),
                                 evidence_bytes.decode().splitlines().index("## Transcript"))
                for context in (public_url, "Public show notes", "Testing"):
                    self.assertIn(context, prompt)
        self.assertEqual(result["validation"]["evidence_sha256"], evidence_hash)
        saved_report = self.vault.root / result["validation"]["validation_path"]
        self.assertEqual(json.loads(saved_report.read_text())["evidence_sha256"], evidence_hash)
        self.assertEqual(evidence.read_bytes(), evidence_bytes)
        self.assertEqual(self.vault.git_head(), head)
        self.assertEqual((self.vault.wiki_dir / "_index.md").read_bytes(), wiki)

    def test_unshareable_evidence_is_rejected_before_external_staging(self):
        evidence = self.vault.sources_dir / self.source / "v1" / "evidence.md"
        for reference in ("file:/fixture-marker", "file:///private/fixture-marker", r"file:\fixture-marker",
                          "file:./fixture-marker", "file:fixture-marker.txt", "/Users/fixture-marker",
                          "/tmp/fixture-marker", "%2Ftmp%2Ffixture-marker"):
            with self.subTest(reference=reference):
                evidence.write_text(f"Verbatim source link: {reference}")
                runner = Runner(lambda *_: self.fail("runner received unshareable evidence"))
                with patch(
                    "knowledge_wiki.auto_digest.tempfile.TemporaryDirectory",
                    side_effect=AssertionError("unshareable input reached staging"),
                ) as stage, self.assertRaises(WikiError) as caught:
                    run_auto_digest(self.vault, self.source, runner=runner)
                stage.assert_not_called()
                self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
                self.assertEqual(caught.exception.repair_hints["reason"], "local_evidence_reference")
                self.assertNotIn("fixture-marker", str(caught.exception))

    def test_private_reference_in_evidence_can_be_processed_locally(self):
        evidence = self.vault.sources_dir / self.source / "v1" / "evidence.md"
        original = b"Source names /tmp/synthetic-private-location/report.md.\n"
        evidence.write_bytes(original)
        with patch("knowledge_wiki.local_ops.run_local_digest", return_value={"ok": True}) as local:
            result = run_auto_digest(self.vault, self.source, backend="local")
        self.assertTrue(result["ok"])
        local.assert_called_once_with(self.vault, self.source, version="v1", force=True)
        self.assertEqual(evidence.read_bytes(), original)

    def test_local_reference_in_staged_version_is_blocked(self):
        version = "%2Ftmp%2Ffixture-marker"
        version_path = self.vault.sources_dir / self.source / version
        version_path.mkdir()
        (version_path / "evidence.md").write_text("Public evidence.")
        runner = Runner(lambda *_: self.fail("runner received unshareable version"))
        with self.assertRaises(WikiError) as caught:
            run_auto_digest(self.vault, self.source, version=version, runner=runner)
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        self.assertNotIn("fixture-marker", str(caught.exception))

    def test_unknown_runner_cannot_stage_local_only_source(self):
        source_dir = self.vault.sources_dir / self.source / "v1"
        (source_dir / "metadata.json").write_text(json.dumps({"privacy_scope": "local_only"}))
        with patch("knowledge_wiki.auto_digest._run_in_digest_workspace") as stage, self.assertRaises(WikiError) as caught:
            run_auto_digest(self.vault, self.source, runner=Runner(lambda *_: self.fail("private runner invoked")))
        stage.assert_not_called()
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)

    def test_claimed_local_runner_is_blocked_before_private_staging(self):
        metadata = self.vault.sources_dir / self.source / "v1" / "metadata.json"
        metadata.write_text(json.dumps({"privacy_scope": "local_only"}))
        runner = Runner(lambda *_: self.fail("private runner invoked"))
        runner.backend_name = "local"
        runner.is_local_only_safe = True
        with patch("knowledge_wiki.auto_digest._digest_workspace", side_effect=AssertionError("reached staging")) as stage:
            for backend in ("auto", "pi", "codex", "claude", "command", "unknown", "local"):
                with self.subTest(backend=backend):
                    with self.assertRaises(WikiError) as caught:
                        run_auto_digest(self.vault, self.source, backend=backend, runner=runner)
                    self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            stage.assert_not_called()
        self.assertEqual(runner.calls, [])

    def test_resolved_runner_cannot_stage_source_after_access_is_revoked(self):
        metadata = self.vault.sources_dir / self.source / "v1" / "metadata.json"
        runner = Runner(lambda *_: self.fail("private runner invoked"))
        runner.backend_name = "local"
        runner.is_local_only_safe = True

        def resolve(*args, **kwargs):
            metadata.write_text(json.dumps({"privacy_scope": "local_only"}))
            return runner

        with patch("knowledge_wiki.auto_digest.resolve_digest_runner", side_effect=resolve), patch(
            "knowledge_wiki.auto_digest._digest_workspace", side_effect=AssertionError("reached staging")
        ) as stage, self.assertRaises(WikiError) as caught:
            run_auto_digest(self.vault, self.source, backend="codex")
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        stage.assert_not_called()
        self.assertEqual(runner.calls, [])

    def test_public_runner_cannot_opt_out_of_filtering(self):
        glossary = self.vault.state_dir / "glossary.json"
        glossary.write_text(json.dumps({"terms": {"fixture-private-glossary": "preferred"}}))
        runner = Runner(lambda staged, _: self.assertFalse((staged.state_dir / "glossary.json").exists()))
        runner.is_local_only_safe = True
        run_auto_digest(self.vault, self.source, runner=runner, context="fixture-private-context")
        self.assertEqual(len(runner.calls), 2)
        for prompt in runner.calls:
            self.assertNotIn("fixture-private-glossary", prompt)
            self.assertNotIn("fixture-private-context", prompt)

    def test_legacy_private_version_cannot_inherit_current_public_scope(self):
        registry = self.vault.source_registry_dir / f"{self.source}.json"
        registry.write_text(json.dumps({
            "current_version": "v2", "privacy_scope": "public", "canonical_url": "https://example.org/current",
        }))
        source_dir = self.vault.sources_dir / self.source / "v1"
        (source_dir / "metadata.json").write_text(json.dumps({
            "public_safe": False, "canonical_url": "file:///private/old-version",
        }))
        runner = Runner(lambda *_: {})
        with patch(
            "knowledge_wiki.auto_digest._digest_workspace", side_effect=AssertionError("private version reached staging"),
        ) as stage, self.assertRaises(WikiError) as caught:
            run_auto_digest(self.vault, self.source, version="v1", runner=runner)
        stage.assert_not_called()
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)

    def test_registered_old_version_requires_its_own_authorization(self):
        registry = self.vault.source_registry_dir / f"{self.source}.json"
        registry.write_text(json.dumps({
            "current_version": "v2", "privacy_scope": "public", "canonical_url": "https://example.org/current",
            "versions": [{"version": "v1"}, {"version": "v2"}],
        }))
        metadata = self.vault.sources_dir / self.source / "v1" / "metadata.json"
        for record in (None, {"canonical_url": "file:///private/old-version"},
                       {"privacy_scope": "unknown", "canonical_url": "https://example.org/old"}):
            with self.subTest(record=record):
                if record is not None:
                    metadata.write_text(json.dumps(record))
                runner = Runner(lambda *_: {})
                with patch(
                    "knowledge_wiki.auto_digest._digest_workspace",
                    side_effect=AssertionError("unauthorized version reached staging"),
                ) as stage, self.assertRaises(WikiError) as caught:
                    run_auto_digest(self.vault, self.source, version="v1", runner=runner)
                stage.assert_not_called()
                self.assertEqual(runner.calls, [])
                self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)

    def test_external_retry_rechecks_authorization(self):
        for change in ("vault", "version"):
            with self.subTest(change=change):
                config_path = self.vault.config_path
                config = config_path.read_bytes()
                metadata = self.vault.sources_dir / self.source / "v1" / "metadata.json"

                def revoke_access(_staging, attempt, change=change, config_path=config_path, config=config,
                                  metadata=metadata):
                    if attempt == 1 and change == "vault":
                        config_path.write_text(json.dumps({**json.loads(config), "privacy": {"vault_local_only": True}}))
                    elif attempt == 1:
                        metadata.write_text(json.dumps({"privacy_scope": "local_only"}))

                try:
                    runner = Runner(revoke_access)
                    with self.assertRaises(WikiError) as caught:
                        run_auto_digest(self.vault, self.source, runner=runner)
                    self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
                    self.assertEqual(len(runner.calls), 1)
                finally:
                    config_path.write_bytes(config)
                    metadata.unlink(missing_ok=True)

    def test_public_pdf_filename_and_diagnostic_notation(self):
        from knowledge_wiki.adapters.pdf import render_pdf_evidence_md

        notation = "Diagnostic locations use file:line or file:line:column format."
        filename = "part-`private-pdf-filename`.pdf"
        evidence = render_pdf_evidence_md(
            source_id=self.source, kind="paper", title="Public paper", canonical_url="https://example.org/paper",
            pdf_info={"extractor": "stdlib", "page_count": 1, "sha256": "example", "pages": [(1, notation)]},
            filename=filename,
        )
        relative = "sources/source-demo/v1/evidence.md"
        (self.vault.root / relative).write_text(evidence)
        observed = []
        runner = Runner(lambda staging, _attempt: observed.append((staging.root / relative).read_text()))
        run_auto_digest(self.vault, self.source, runner=runner)
        self.assertTrue(observed)
        for staged in observed:
            self.assertNotIn("private-pdf-filename", staged)
            self.assertEqual(staged.splitlines().index(notation), evidence.splitlines().index(notation))

    def test_public_evidence_with_leading_whitespace_hides_private_header(self):
        marker = "private-whitespace-header"
        evidence = f"\n \n---\nprivate_notes: {marker}\n---\n\nPublic evidence.\n"
        relative = "sources/source-demo/v1/evidence.md"
        (self.vault.root / relative).write_text(evidence)
        observed = []
        runner = Runner(lambda staging, _attempt: observed.append((staging.root / relative).read_text()))
        run_auto_digest(self.vault, self.source, runner=runner)
        self.assertTrue(observed)
        for staged in observed:
            self.assertNotIn(marker, staged)
            self.assertEqual(staged.splitlines().index("Public evidence."), evidence.splitlines().index("Public evidence."))

    def test_external_evidence_keeps_lf_anchors_when_a_title_contains_a_line_separator(self):
        title = "甲\u2028乙"
        quote = "观测结果表明校准过程稳定。"
        relative = "sources/source-demo/v1/evidence.md"
        evidence = self.vault.root / relative
        for registered_title, tail in ((title, "\n"), ("Other title", "")):
            with self.subTest(registered_title=registered_title, tail=tail):
                evidence.write_text(f"---\ntitle: {title}\n---\n{quote}{tail}", encoding="utf-8")
                evidence.with_name("metadata.json").write_text(json.dumps({"title": registered_title}))
                observed = []
                runner = Runner(lambda staging, _attempt, observed=observed: observed.append(
                    (staging.root / relative).read_text(encoding="utf-8")
                ))
                run_auto_digest(self.vault, self.source, runner=runner)
                self.assertEqual([text.split("\n").index(quote) + 1 for text in observed], [4, 4])
                header = f"title: {title}" if registered_title == title else ""
                self.assertEqual(observed, [f"---\n{header}\n---\n{quote}{tail}"] * 2)

    def test_legacy_bom_nested_in_import_wrapper_is_blocked_before_staging(self):
        evidence = self.vault.sources_dir / self.source / "v1" / "evidence.md"
        marker = "private-nested-header"
        evidence.write_text(
            "---\nimported_from: imported.md\n---\n\n# Public evidence\n\n"
            f"\ufeff---\nprivate_notes: {marker}\n---\n\nPublic evidence.\n",
        )
        runner = Runner(lambda *_: {})
        with self.assertRaises(WikiError) as caught:
            run_auto_digest(self.vault, self.source, runner=runner)
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        self.assertEqual(runner.calls, [])
        self.assertNotIn(marker, str(caught.exception))

    def test_external_invalid_utf8_draft_is_retried_with_safe_hint(self):
        def malformed(staging, attempt):
            if attempt == 1:
                target = staging.library_dir / self.source / "v1" / "digest.md"
                target.parent.mkdir(parents=True)
                target.write_bytes(b"\xff\xfeprivate-bad-draft")

        runner = Runner(malformed)
        result = run_auto_digest(self.vault, self.source, runner=runner)
        self.assertFalse(result["ok"])
        self.assertEqual(result["attempts"], 2)
        self.assertIn("UTF-8", runner.calls[1])
        self.assertNotIn("private-bad-draft", json.dumps(result) + runner.calls[1])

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

    def test_external_draft_alias_diagnostics_exclude_the_target(self):
        target = Path(self.tmp.name) / "private-digest-alias.txt"
        target.write_text("Local fixture")

        def link_draft(staging, _attempt):
            draft = staging.library_dir / self.source / "v1" / "digest.md"
            draft.parent.mkdir(parents=True)
            draft.symlink_to(target)

        with self.assertRaises(WikiError) as caught:
            run_auto_digest(self.vault, self.source, runner=Runner(link_draft))
        self.assertEqual(caught.exception.error_code, "VALIDATION_FAILED")
        self.assertNotIn(target.name, str(caught.exception) + json.dumps(caught.exception.repair_hints))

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
        self.assertEqual(result["repair_hints"]["runner_returncode"], 1)
        self.assertNotIn("sandbox network blocked", json.dumps(result))

        # The exit code survives an outer retry without forwarding runner output.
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
        self.assertNotIn("codex auth missing", json.dumps(result2) + "\n".join(runner2.calls))
