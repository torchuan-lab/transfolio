"""M2 vault isolation, stale and tampered proposals, and transaction recovery."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from test_m2_evidence import WikiFixture

from knowledge_wiki.capture import read_source_evidence
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.proposals import (
    amend_proposal,
    list_proposals,
    prepare_ingest,
    review_proposal,
    seal_proposal,
)
from knowledge_wiki.publish import publish_proposal
from knowledge_wiki.query import list_topics, search_wiki, show_topic
from knowledge_wiki.vault import Vault, atomic_write_json, run_git


class TestM2Safety(WikiFixture):
    def setUp(self) -> None:
        super().setUp()
        self.draft = self.write("draft.md", self.candidate())
        self.summary = self.write("changes.md", "Add evidence review.\n")

    def prepare(self, topic: str = "quantization") -> dict:
        return prepare_ingest(self.vault, topic, [self.paper["source_id"], self.transcript["source_id"]], title="Topic")

    def seal(self, topic: str = "quantization") -> dict:
        return seal_proposal(self.vault, self.prepare(topic)["run_id"], self.draft, self.summary)

    def publish(self, proposal: dict) -> dict:
        return publish_proposal(self.vault, proposal["proposal_id"], proposal["revision"], proposal["seal_sha256"])

    def state(self) -> dict[str, bytes]:
        return {path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in self.root.rglob("*") if path.is_file()}

    def proposal_file(self, proposal: dict, name: str) -> Path:
        return (self.root / proposal["review_md_path"]).with_name(name)

    def test_proposal_artifact_symlinks_are_rejected_or_skipped(self) -> None:
        external = self.root.parent / "proposal-secret.md"
        external.write_text("EXTERNAL SECRET", encoding="utf-8")
        for name in ("candidate.md", "summary.md"):
            proposal = self.seal("symlink-" + name.split(".")[0])
            artifact = self.proposal_file(proposal, name)
            artifact.unlink()
            artifact.symlink_to(external)
            with self.subTest(name=name), self.assertRaises(WikiError) as caught:
                review_proposal(self.vault, proposal["proposal_id"])
            self.assertEqual(caught.exception.error_code, ErrorCode.SCOPE_VIOLATION)
            listed = list_proposals(self.vault, status="all")
            self.assertNotIn(proposal["proposal_id"], {item["proposal_id"] for item in listed})
            self.assertNotIn("EXTERNAL SECRET", json.dumps(listed))

    def test_source_evidence_version_must_be_single_component(self) -> None:
        self.vault.source_registry_dir.mkdir(parents=True, exist_ok=True)
        (self.vault.source_registry_dir / "source-a.json").write_text(
            json.dumps({"source_id": "source-a", "current_version": "v1"}), encoding="utf-8"
        )
        with self.assertRaises(WikiError) as caught:
            read_source_evidence(self.vault, "source-a", version="../source-b/v1")
        self.assertEqual(caught.exception.error_code, ErrorCode.SCOPE_VIOLATION)

    def test_query_and_review_do_not_take_write_lock_or_change_any_file(self) -> None:
        self.publish(self.seal("published"))
        self.draft.write_text(self.candidate("Unique pending-only wording [S1]."), encoding="utf-8")
        pending = self.seal("pending")
        self.write("wiki/untracked.md", self.candidate("Unique uncommitted text [S1]."))
        self.write("wiki/published.md", self.candidate("Uncommitted replacement [S1]."))
        before = self.state()
        head = self.vault.git_head()
        with patch.object(Vault, "write_lock", side_effect=AssertionError("Read-only command acquired a lock")):
            self.assertEqual([topic["topic_id"] for topic in list_topics(self.vault)], ["published"])
            shown = show_topic(self.vault, "published")
            self.assertIn("量化结果", shown["content"])
            self.assertNotIn("Uncommitted replacement", shown["content"])
            self.check_error(ErrorCode.SOURCE_NOT_FOUND, show_topic, self.vault, "pending")
            self.assertEqual(search_wiki(self.vault, "pending-only"), [])
            self.assertEqual(search_wiki(self.vault, "uncommitted"), [])
            self.assertEqual(search_wiki(self.vault, "量化")[0]["topic_id"], "published")
            self.assertEqual(review_proposal(self.vault, pending["proposal_id"])["status"], "pending")
        self.assertEqual(self.state(), before)
        self.assertEqual(self.vault.git_head(), head)

    def test_advanced_head_and_changed_evidence_block_stale_revisions(self) -> None:
        still_pending = self.seal()
        competing = self.seal("other")
        self.publish(competing)
        review = review_proposal(self.vault, still_pending["proposal_id"])
        self.assertTrue(review["stale"])
        self.assertIn("base_commit changed", review["stale_reasons"])
        self.check_error(ErrorCode.STALE_BASELINE, self.publish, still_pending)
        self.check_error(ErrorCode.STALE_BASELINE, amend_proposal, self.vault, still_pending["proposal_id"], 1,
                         self.draft, self.summary)

        prepared = self.prepare("drift")
        sealed = seal_proposal(self.vault, prepared["run_id"], self.draft, self.summary)
        self.write(self.paper["evidence_path"], "Modified source contents.\n")
        for fn, args in ((seal_proposal, (self.vault, prepared["run_id"], self.draft, self.summary)),
                         (self.publish, (sealed,))):
            error = self.check_error(ErrorCode.STALE_BASELINE, fn, *args)
            self.assertIn("evidence_sha256 changed", error.repair_hints["stale_reasons"][0])
        self.check_error(ErrorCode.SOURCE_UNAVAILABLE, self.prepare)

    def test_dirty_formal_paths_are_detected_before_seal_or_publish(self) -> None:
        snapshot = self.prepare()
        proposal = seal_proposal(self.vault, snapshot["run_id"], self.draft, self.summary)
        start = self.vault.git_head()
        self.write("wiki/_index.md", "manual edit\n")
        self.check_error(ErrorCode.GIT_DIRTY_CONFLICT, seal_proposal, self.vault, snapshot["run_id"], self.draft, self.summary)
        self.check_error(ErrorCode.GIT_DIRTY_CONFLICT, self.publish, proposal)
        self.assertEqual((self.root / "wiki/_index.md").read_text(), "manual edit\n")
        run_git(self.root, ["restore", "--", "wiki/_index.md"])
        path = ".knowledge-wiki/topics/manual.json"
        self.write(path, "{}\n")
        run_git(self.root, ["add", "--", path])
        self.check_error(ErrorCode.GIT_DIRTY_CONFLICT, self.publish, proposal)
        self.assertEqual(self.vault.git_head(), start)
        self.assertEqual(list(self.vault.transactions_dir.iterdir()), [])

    def test_seal_verifies_artifacts_and_baseline_metadata(self) -> None:
        proposal = self.seal()
        head = self.vault.git_head()
        self.check_error(ErrorCode.SEAL_MISMATCH, publish_proposal, self.vault, proposal["proposal_id"], 1, "wrong")
        for filename in ("candidate.md", "summary.md", "proposal.json"):
            path = self.proposal_file(proposal, filename)
            before = path.read_bytes()
            if filename == "proposal.json":
                tampered = json.loads(before)
                tampered["base_commit"] = "0" * 40
                atomic_write_json(path, tampered)
            else:
                path.write_bytes(before + b"\n")
            self.check_error(ErrorCode.SEAL_MISMATCH, self.publish, proposal)
            path.write_bytes(before)
        self.assertEqual(self.vault.git_head(), head)
        self.assertEqual(list(self.vault.transactions_dir.iterdir()), [])

    def test_outside_vault_inputs_and_symlinked_paths_are_rejected(self) -> None:
        snapshot = self.prepare()
        outside = self.root.parent / "outside.md"
        outside.write_text(self.candidate())
        self.check_error(ErrorCode.SCOPE_VIOLATION, seal_proposal, self.vault, snapshot["run_id"], outside, self.summary)
        linked = self.root / "linked.md"
        linked.symlink_to(outside)
        self.check_error(ErrorCode.SCOPE_VIOLATION, seal_proposal, self.vault, snapshot["run_id"], linked, self.summary)
        self.check_error(ErrorCode.SCOPE_VIOLATION, self.prepare, "../invalid")
        self.check_error(ErrorCode.SCOPE_VIOLATION, review_proposal, self.vault, "prop-../outside")
        evidence = self.root / self.paper["evidence_path"]
        evidence.unlink()
        evidence.symlink_to(outside)
        self.check_error(ErrorCode.SCOPE_VIOLATION, self.prepare)

    def test_commit_failure_rolls_back_formal_files_and_preserves_unrelated_staging(self) -> None:
        proposal = self.seal()
        self.write("unrelated.txt", "staged outside formal paths\n")
        run_git(self.root, ["add", "--", "unrelated.txt"])
        staged = run_git(self.root, ["diff", "--cached", "--binary"]).stdout
        head = self.vault.git_head()
        index = (self.root / "wiki/_index.md").read_bytes()

        def fail_commit(root, args, **kwargs):
            if args[0] == "commit-tree":
                raise WikiError(ErrorCode.GIT_DIRTY_CONFLICT, "Simulated commit failure.")
            return run_git(root, args, **kwargs)

        with patch("knowledge_wiki.publish.run_git", side_effect=fail_commit):
            self.check_error(ErrorCode.GIT_DIRTY_CONFLICT, self.publish, proposal)
        self.assertEqual(self.vault.git_head(), head)
        self.assertEqual((self.root / "wiki/_index.md").read_bytes(), index)
        self.assertFalse((self.root / "wiki/quantization.md").exists())
        self.assertFalse((self.root / ".knowledge-wiki/topics/quantization.json").exists())
        self.assertEqual(run_git(self.root, ["diff", "--cached", "--binary"]).stdout, staged)
        tx = json.loads(next(self.vault.transactions_dir.glob("*.json")).read_text())
        self.assertEqual(tx["status"], "rolled_back")
        self.assertEqual(review_proposal(self.vault, proposal["proposal_id"])["status"], "pending")
        self.publish(proposal)
        self.assertEqual(run_git(self.root, ["diff", "--cached", "--binary"]).stdout, staged)

    def test_external_head_change_at_publication_leaves_external_commit_intact(self) -> None:
        proposal = self.seal()
        index = (self.root / "wiki/_index.md").read_bytes()
        self.write("external.txt", "Independent change.\n")
        run_git(self.root, ["add", "--", "external.txt"])

        def advance_head(root, args, **kwargs):
            if args[0] == "update-ref":
                run_git(root, ["commit", "--only", "-m", "Independent commit", "--", "external.txt"])
            return run_git(root, args, **kwargs)

        with patch("knowledge_wiki.publish.run_git", side_effect=advance_head):
            self.check_error(ErrorCode.STALE_BASELINE, self.publish, proposal)
        self.assertEqual(run_git(self.root, ["log", "-1", "--format=%s"]).stdout.strip(), "Independent commit")
        self.assertEqual((self.root / "wiki/_index.md").read_bytes(), index)
        self.assertFalse((self.root / "wiki/quantization.md").exists())
        self.assertEqual(run_git(self.root, ["status", "--porcelain", "--", "wiki/", ".knowledge-wiki/topics/"]).stdout, "")
        self.assertEqual(review_proposal(self.vault, proposal["proposal_id"])["status"], "pending")

    def test_retries_finalize_a_committed_transaction_without_a_second_git_commit(self) -> None:
        proposal = self.seal()

        def fail_proposal_update(path, payload):
            if path.name == "proposal.json":
                raise OSError("Simulated metadata interruption.")
            atomic_write_json(path, payload)

        with patch("knowledge_wiki.publish.atomic_write_json", side_effect=fail_proposal_update):
            with self.assertRaises(OSError):
                self.publish(proposal)
        head = self.vault.git_head()
        self.assertEqual(review_proposal(self.vault, proposal["proposal_id"])["status"], "pending")
        recovered = self.publish(proposal)
        self.assertEqual(recovered["published_commit"], head)
        self.assertEqual(self.vault.git_head(), head)
        self.assertEqual(len(list(self.vault.transactions_dir.glob("*.json"))), 1)

    def test_prepared_journal_recovers_interrupted_writes(self) -> None:
        proposal = self.seal()
        old_head = self.vault.git_head()
        index = (self.root / "wiki/_index.md").read_bytes()

        def interrupt_after_writing(path, contents, **kwargs):
            from knowledge_wiki.vault import atomic_write_bytes

            atomic_write_bytes(path, contents, **kwargs)
            if path.name == "quantization.md":
                raise KeyboardInterrupt

        with patch("knowledge_wiki.publish.atomic_write_bytes", side_effect=interrupt_after_writing):
            with self.assertRaises(KeyboardInterrupt):
                self.publish(proposal)
        self.assertEqual(self.vault.git_head(), old_head)
        self.assertEqual((self.root / "wiki/_index.md").read_bytes(), index)
        self.check_error(ErrorCode.SOURCE_NOT_FOUND, show_topic, self.vault, "quantization")
        self.publish(proposal)
        self.assertEqual(run_git(self.root, ["rev-parse", "HEAD^"]).stdout.strip(), old_head)
        self.assertEqual({json.loads(path.read_text())["status"] for path in self.vault.transactions_dir.glob("*.json")},
                         {"rolled_back", "committed"})
