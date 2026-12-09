"""M3 Dreaming diagnostics, deterministic seals, and incremental publication."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from test_m2_evidence import (
    PAPER_QUOTE,
    TRANSCRIPT,
    TRANSCRIPT_QUOTE,
    WikiFixture,
)

from knowledge_wiki.dream import prepare_dream
from knowledge_wiki.errors import ErrorCode
from knowledge_wiki.proposals import prepare_ingest, seal_proposal
from knowledge_wiki.publish import publish_proposal
from knowledge_wiki.vault import atomic_write_json, sha256_bytes

TOPIC = "quantization"


class M3Fixture(WikiFixture):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.vault.root
        self.summary = self.write("changes.md", "Review the supporting evidence.\n")
        self.draft = self.write("draft.md", self.candidate())
        self.page = self.root / f"wiki/{TOPIC}.md"
        self.relation = self.vault.topic_relations_dir / f"{TOPIC}.json"
        self.index = self.vault.wiki_dir / "_index.md"

    def cli_command(self, *args: str) -> list[str]:
        return [sys.executable, "-m", "knowledge_wiki", "--vault", str(self.root), *args]

    def response(self, returncode: int, stdout: str, stderr: str, *, error: str | None = None) -> dict:
        self.assertEqual(returncode, 2 if error else 0, stdout + stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["contract_version"], "1.0")
        self.assertEqual(payload["ok"], error is None)
        if error:
            self.assertEqual(payload["error_code"], error)
            return payload
        return payload["data"]

    def cli(self, *args: str, error: str | None = None) -> dict:
        result = subprocess.run(self.cli_command(*args), capture_output=True, text=True, timeout=20)
        return self.response(result.returncode, result.stdout, result.stderr, error=error)

    def prepare(self, topic: str = TOPIC) -> dict:
        return prepare_ingest(self.vault, topic, [self.paper["source_id"], self.transcript["source_id"]], title="Topic")

    def seal_run(self, snapshot: dict) -> dict:
        return seal_proposal(self.vault, snapshot["run_id"], self.draft, self.summary, model_id="m3-test-model")

    def seal(self, topic: str = TOPIC) -> dict:
        return self.seal_run(self.prepare(topic))

    def publish(self, proposal: dict) -> dict:
        return publish_proposal(self.vault, proposal["proposal_id"], proposal["revision"], proposal["seal_sha256"])


class TestM3Dream(M3Fixture):
    def test_third_source_limits_prior_claim_and_reuses_real_pending_revision(self) -> None:
        initial = self.publish(self.seal())
        third_quote = "The result does not generalize to a one-item batch."
        third = self.import_source("challenge.md", third_quote, "article", "challenge")
        snapshot = self.cli("prepare", TOPIC, "--dream", "--source", "challenge", "--source", "challenge")
        self.assertEqual(snapshot["base_commit"], initial["published_commit"])
        self.assertEqual(snapshot["dream_status"], "revision_needed")
        self.assertEqual([entry["status"] for entry in snapshot["source_diagnostics"]], ["unchanged", "unchanged", "added"])
        self.assertEqual([entry["status"] for entry in snapshot["citation_diagnostics"]], ["VALID", "VALID"])
        self.assertEqual(snapshot["sources"][-1]["sha256"], third["sha256"])
        self.write("draft.md", self.candidate("Prior result holds at batch size 32 [S1] [S2], but not batch size 1 [S3].")
                   + f'- [S3] `challenge`: "{third_quote}"\n')
        proposal = self.seal_run(snapshot)
        retry = prepare_dream(self.vault, TOPIC, add_source_ids=["challenge"])
        self.assertTrue(retry["reused"])
        self.assertEqual(retry["run_id"], snapshot["run_id"])
        self.assertEqual(retry["snapshot_sha256"], snapshot["snapshot_sha256"])
        self.assertEqual(retry["reused_pending_proposal"]["proposal_id"], proposal["proposal_id"])
        review = (self.root / proposal["review_md_path"]).read_text()
        self.assertEqual(proposal["operation"], "dream")
        self.assertEqual(proposal["model_id"], "m3-test-model")
        self.assertIsNone(proposal["amend_diff"])
        for content in ("## Dreaming drift diagnostics", "`challenge` — `added`", PAPER_QUOTE, third_quote):
            self.assertIn(content, review)

        amended = self.cli("amend", proposal["proposal_id"], "--revision", "1", "draft.md", "--summary", "changes.md")
        self.assertEqual(amended["revision"], 2)
        self.assertEqual(amended["operation"], "dream")
        self.assertEqual(amended["drift_report"], proposal["drift_report"])
        self.assertEqual(prepare_dream(self.vault, TOPIC, add_source_ids=["challenge"])
                         ["reused_pending_proposal"]["revision"], 2)
        published = self.publish(amended)
        shown = self.cli("show", TOPIC)
        self.assertEqual(shown["git_head"], published["published_commit"])
        self.assertEqual(len(shown["verified_citations"]), 3)
        self.assertIn("but not batch size 1", shown["body"])
        self.assertIsNone(prepare_dream(self.vault, TOPIC)["reused_pending_proposal"])

    def test_anchor_moves_and_transcript_metadata_is_refreshed_without_editing_draft(self) -> None:
        initial = self.publish(self.seal())
        old = initial["verified_citations"][1]
        new_transcript = TRANSCRIPT.replace(
            "00:00:01.000 --> 00:00:08.000",
            "00:00:00.000 --> 00:00:02.000\nAdded context before the quoted segment.\n\n00:00:02.000 --> 00:00:08.000",
        )
        updated = self.import_source("interview.vtt", new_transcript, "transcript", self.transcript["source_id"])
        snapshot = self.cli("prepare", TOPIC, "--dream")
        shifted = snapshot["citation_diagnostics"][1]
        self.assertEqual((shifted["status"], shifted["error_code"]), ("ANCHOR_SHIFTED", ErrorCode.ANCHOR_SHIFTED))
        self.assertEqual(shifted["old_lines"], [old["line_start"], old["line_end"]])
        self.assertEqual(shifted["new_lines"], [old["line_start"] + 1, old["line_end"] + 1])
        self.assertEqual((shifted["old_version"], shifted["new_version"]), (old["version"], updated["version"]))
        self.assertEqual(shifted["new_source_sha256"], updated["sha256"])
        self.assertEqual(shifted["segment_ids"], ["SEG-0002"])
        self.assertEqual((shifted["timestamp_start"], shifted["timestamp_end"]), ("00:00:02", "00:00:08"))
        proposal = self.seal_run(snapshot)
        self.assertEqual(proposal["candidate_sha256"], initial["candidate_sha256"])
        self.assertEqual(proposal["verified_citations"][1]["excerpt"], TRANSCRIPT_QUOTE)
        self.assertEqual(proposal["verified_citations"][1]["line_start"], shifted["new_lines"][0])
        self.assertIn("ANCHOR_SHIFTED", (self.root / proposal["review_md_path"]).read_text())
        self.publish(proposal)
        self.assertEqual(self.cli("show", TOPIC)["verified_citations"], proposal["verified_citations"])

    def test_missing_quote_reports_candidates_and_seal_rechecks_verbatim_content(self) -> None:
        initial = self.publish(self.seal())
        self.import_source("interview.vtt", TRANSCRIPT.replace(TRANSCRIPT_QUOTE, "The reported throughput changed."),
                           "transcript", self.transcript["source_id"])
        snapshot = self.cli("prepare", TOPIC, "--dream")
        missing = snapshot["citation_diagnostics"][1]
        self.assertEqual((missing["status"], missing["error_code"]), ("QUOTE_MISSING", ErrorCode.QUOTE_MISSING))
        self.assertEqual(missing["old_evidence"]["excerpt"], TRANSCRIPT_QUOTE)
        self.assertEqual(len(missing["closest_lines"]), 3)
        err = self.cli("seal", snapshot["run_id"], "draft.md", "--summary", "changes.md", error="QUOTE_NOT_FOUND")
        self.assertEqual(err["repair_hints"]["citation_id"], "S2")
        self.assertEqual(err["repair_hints"]["closest_lines"], missing["closest_lines"])
        self.assertEqual(self.vault.git_head(), initial["published_commit"])

    def test_explicitly_bound_old_version_is_rejected_even_when_quote_survives(self) -> None:
        self.publish(self.seal())
        self.import_source("old-paper.md", f"New context.\n\n{PAPER_QUOTE}", "paper", self.paper["source_id"])
        snapshot = prepare_dream(self.vault, TOPIC)
        self.assertEqual(snapshot["citation_diagnostics"][0]["status"], "ANCHOR_SHIFTED")
        self.check_error(ErrorCode.STALE_BASELINE, self.seal_run, snapshot)

    def test_removal_and_unavailable_source_preserve_published_page_if_no_evidence_remains(self) -> None:
        initial = self.publish(self.seal())
        before = self.page.read_bytes()
        path = self.root / self.transcript["evidence_path"]
        path.unlink()
        snapshot = self.cli("prepare", TOPIC, "--dream", "--remove-source", self.paper["source_id"])
        self.assertEqual(snapshot["dream_status"], "needs_review")
        self.assertEqual(snapshot["sources"], [])
        self.assertEqual([item["status"] for item in snapshot["source_diagnostics"]], ["removed", "unavailable"])
        self.assertEqual([item["status"] for item in snapshot["citation_diagnostics"]],
                         ["SOURCE_REMOVED", "SOURCE_UNAVAILABLE"])
        self.assertIn("missing", snapshot["citation_diagnostics"][1]["reason"])
        err = self.check_error(ErrorCode.SOURCE_UNAVAILABLE, self.seal_run, snapshot)
        self.assertEqual(err.repair_hints["citation_diagnostics"], snapshot["citation_diagnostics"])
        self.assertEqual(self.vault.git_head(), initial["published_commit"])
        self.assertEqual(self.page.read_bytes(), before)

    def test_partial_removal_and_corruption_block_old_draft_but_allow_remaining_evidence(self) -> None:
        self.publish(self.seal())
        evidence = self.root / self.transcript["evidence_path"]
        evidence.write_bytes(b"unregistered bytes\n")
        for removals, citation_status in (([], "SOURCE_UNAVAILABLE"), ([self.transcript["source_id"]], "SOURCE_REMOVED")):
            with self.subTest(removals=removals):
                snapshot = prepare_dream(self.vault, TOPIC, remove_source_ids=removals)
                self.assertEqual(snapshot["dream_status"], "revision_needed")
                self.assertEqual(snapshot["citation_diagnostics"][1]["status"], citation_status)
                self.assertEqual(len(snapshot["sources"]), 1)
                self.check_error(ErrorCode.SCOPE_VIOLATION, self.seal_run, snapshot)
        self.write("draft.md", "\n".join(self.candidate("The paper only supports batch size 32 [S1].").splitlines()[:-1]) + "\n")
        published = self.publish(self.seal_run(snapshot))
        self.assertEqual(len(published["verified_citations"]), 1)
        self.assertEqual([source["source_id"] for source in self.cli("show", TOPIC)["sources"]], [self.paper["source_id"]])

    def test_registry_and_evidence_failures_have_detailed_diagnostics(self) -> None:
        self.publish(self.seal())
        reg = self.vault.source_registry_dir / f"{self.paper['source_id']}.json"
        original = json.loads(reg.read_bytes())
        evidence = self.root / self.paper["evidence_path"]
        original_bytes = evidence.read_bytes()

        reg.unlink()
        self.assertIn("Artifact not found", prepare_dream(self.vault, TOPIC)["source_diagnostics"][0]["reason"])
        atomic_write_json(reg, {**original, "status": "partial_read"})
        self.assertIn("no ready", prepare_dream(self.vault, TOPIC)["source_diagnostics"][0]["reason"])

        digest = sha256_bytes(b"\xff")
        evidence.write_bytes(b"\xff")
        atomic_write_json(reg, {**original, "current_sha256": digest, "versions": [
            {**original["versions"][0], "sha256": digest},
        ]})
        self.assertIn("utf-8", prepare_dream(self.vault, TOPIC)["source_diagnostics"][0]["reason"])
        evidence.write_bytes(original_bytes)
        atomic_write_json(reg, original)

        read_bytes = Path.read_bytes

        def permission_denied(path):
            if path == evidence:
                raise PermissionError("Access denied for evidence")
            return read_bytes(path)

        with patch.object(Path, "read_bytes", permission_denied):
            self.assertIn("Access denied", prepare_dream(self.vault, TOPIC)["source_diagnostics"][0]["reason"])

    def test_no_changes_seal_creates_no_proposal_and_damaged_snapshot_is_not_reused(self) -> None:
        self.publish(self.seal())
        snapshot = self.cli("prepare", TOPIC, "--dream")
        self.assertEqual(snapshot["dream_status"], "no_changes")
        self.assertEqual(len(snapshot["checked_sources"]), 2)
        before = set(self.vault.reviews_dir.iterdir())
        result = self.seal_run(snapshot)
        self.assertEqual(result["status"], "no_changes")
        self.assertEqual(result["run_id"], snapshot["run_id"])
        self.assertEqual(result["checked_sources"], snapshot["sources"])
        self.assertEqual(result["drift_report"], snapshot["citation_diagnostics"])
        self.assertEqual(set(self.vault.reviews_dir.iterdir()), before)
        self.assertEqual(prepare_dream(self.vault, TOPIC)["run_id"], snapshot["run_id"])
        path = self.root / snapshot["snapshot_path"]
        payload = json.loads(path.read_bytes())
        atomic_write_json(path, {**payload, "dream_status": "needs_review"})
        self.check_error(ErrorCode.STALE_BASELINE, self.seal_run, snapshot)
        retry = prepare_dream(self.vault, TOPIC)
        self.assertFalse(retry["reused"])
        self.assertNotEqual(retry["run_id"], snapshot["run_id"])

    def test_dream_requires_publication_and_valid_additions(self) -> None:
        self.write(f"wiki/{TOPIC}.md", self.candidate())
        self.cli("prepare", TOPIC, "--dream", error="SOURCE_NOT_FOUND")
        self.page.unlink()
        self.cli("prepare", TOPIC, error="INVALID_INPUT")
        self.cli("prepare", TOPIC, "--source", self.paper["source_id"], "--remove-source",
                 self.transcript["source_id"], error="INVALID_INPUT")
        self.publish(self.seal())
        self.cli("prepare", TOPIC, "--dream", "--source", "unknown", error="SOURCE_NOT_FOUND")
        self.cli("prepare", TOPIC, "--dream", "--source", "both", "--remove-source", "both", error="INVALID_INPUT")
        added = self.import_source("new.md", "An additional evidence source.", "article", "new-source")
        (self.root / added["evidence_path"]).unlink()
        self.cli("prepare", TOPIC, "--dream", "--source", "new-source", error="SOURCE_UNAVAILABLE")

    def test_new_current_version_makes_dream_proposal_stale_even_if_old_blob_survives(self) -> None:
        self.publish(self.seal())
        self.write("draft.md", self.candidate("Refine the calculation [S1] [S2]."))
        proposal = self.seal_run(prepare_dream(self.vault, TOPIC))
        self.import_source("interview.vtt", TRANSCRIPT.replace("single device", "dedicated device"),
                           "transcript", self.transcript["source_id"])
        self.assertTrue((self.root / self.transcript["evidence_path"]).is_file())
        err = self.check_error(ErrorCode.STALE_BASELINE, self.publish, proposal)
        self.assertIn("current evidence version changed: episode-42", err.repair_hints["stale_reasons"])
        review = self.cli("review", proposal["proposal_id"])
        self.assertTrue(review["stale"])
        self.assertIsNone(prepare_dream(self.vault, TOPIC)["reused_pending_proposal"])
