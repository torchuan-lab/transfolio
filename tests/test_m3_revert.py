"""M3 reviewed reverts, exact restoration, and retained publication history."""

from __future__ import annotations

import json
from unittest.mock import patch

from test_m3_dream import TOPIC, M3Fixture

from knowledge_wiki.errors import ErrorCode
from knowledge_wiki.proposals import create_revert_proposal
from knowledge_wiki.publish import rebuild_index_md
from knowledge_wiki.vault import atomic_write_bytes, atomic_write_json, run_git


class TestM3Revert(M3Fixture):
    def publish_update(self, claim: str, title: str = "Updated title") -> dict:
        self.write("draft.md", self.candidate(claim).replace("量化技术", title))
        return self.publish(self.seal())

    def assert_ancestor(self, commit: str) -> None:
        run_git(self.root, ["merge-base", "--is-ancestor", commit, "HEAD"])

    def test_restore_update_recovers_exact_page_relation_and_index(self) -> None:
        self.draft.write_bytes(self.candidate().replace("\n", "\r\n").encode("utf-8"))
        original = self.publish(self.seal())
        old = {path: path.read_bytes() for path in (self.page, self.relation)}
        old_index = self.index.read_text(encoding="utf-8")
        updated = self.publish_update("Overconfident claim [S1] [S2].")
        head = updated["published_commit"]
        proposal = self.cli("revert", head[:12], "--reason", "Reinstate the original language")
        self.assertEqual(proposal["operation"], "revert")
        self.assertEqual(proposal["revert_action"], "restore_page")
        self.assertEqual(proposal["target_sources"], original["target_sources"])
        self.assertEqual(proposal["verified_citations"], original["verified_citations"])
        self.assertEqual(proposal["contract_version"], "1.0")
        self.assertIsNone(proposal["model_id"])
        self.assertIsNone(proposal["amend_diff"])
        self.assertEqual(self.vault.git_head(), head)
        review = (self.root / proposal["review_md_path"]).read_text()
        for expected in (head, "-Overconfident claim", "Reinstate the original language", "--revision 1", proposal["seal_sha256"]):
            self.assertIn(expected, review)
        self.assertFalse(self.cli("review", proposal["proposal_id"])["stale"])

        restored = self.cli("publish", proposal["proposal_id"], "--revision", "1", "--seal", proposal["seal_sha256"])
        self.assertEqual(restored["status"], "published")
        self.assertEqual(run_git(self.root, ["rev-parse", "HEAD^"]).stdout.strip(), head)
        self.assertEqual(run_git(self.root, ["log", "-1", "--format=%s"]).stdout.strip(),
                         f"docs(wiki): revert {TOPIC} ({head[:12]}, {proposal['proposal_id']} r1)")
        self.assertEqual({path: path.read_bytes() for path in old}, old)
        restored_index = self.index.read_text(encoding="utf-8")
        self.assertEqual(restored_index, rebuild_index_md(self.vault))
        self.assertEqual(
            [line for line in restored_index.splitlines() if not line.startswith("<!-- knowledge-wiki-log-sha256 ")],
            [line for line in old_index.splitlines() if not line.startswith("<!-- knowledge-wiki-log-sha256 ")],
        )
        self.assert_ancestor(original["published_commit"])
        self.assert_ancestor(head)

    def test_interrupted_revert_recovers_and_retries_the_same_revision(self) -> None:
        self.publish(self.seal())
        updated = self.publish_update("A changed claim [S1] [S2].")
        head = updated["published_commit"]
        files = (self.page, self.relation, self.index, self.vault.wiki_dir / "_log.md")
        before = {path: path.read_bytes() for path in files}
        proposal = create_revert_proposal(self.vault, head)

        def interrupt_after_writing(path, contents, **kwargs):
            atomic_write_bytes(path, contents, **kwargs)
            if path == self.page:
                raise KeyboardInterrupt

        with patch("knowledge_wiki.publish.atomic_write_bytes", side_effect=interrupt_after_writing):
            with self.assertRaises(KeyboardInterrupt):
                self.publish(proposal)
        self.assertEqual(self.vault.git_head(), head)

        recovered = self.cli("recover")
        self.assertEqual(len(recovered["rolled_back"]), 1)
        self.assertEqual(recovered["rolled_back"][0]["proposal_id"], proposal["proposal_id"])
        self.assertEqual({path: path.read_bytes() for path in files}, before)
        self.assertEqual(self.cli("review", proposal["proposal_id"])["status"], "pending")

        result = self.publish(proposal)
        self.assertEqual(self.publish(proposal)["published_commit"], result["published_commit"])
        self.assertEqual(self.vault.git_head(), result["published_commit"])
        self.assertEqual(run_git(self.root, ["rev-parse", "HEAD^"]).stdout.strip(), head)

    def test_revert_first_publication_deletes_topic_and_leaves_other_topics_and_history(self) -> None:
        first = self.publish(self.seal())
        other = self.publish(self.seal("other"))
        proposal = self.cli("revert", first["published_commit"])
        self.assertEqual(proposal["revert_action"], "delete_page")
        self.assertEqual(proposal["target_sources"], [])
        self.assertEqual(proposal["verified_citations"], [])
        self.assertEqual(proposal["subsequent_commits"], [])
        review = (self.root / proposal["review_md_path"]).read_text()
        self.assertIn("+++ /dev/null", review)

        published = self.publish(proposal)
        self.assertFalse(self.page.exists())
        self.assertFalse(self.relation.exists())
        self.assertEqual([topic["topic_id"] for topic in self.cli("topics")["topics"]], ["other"])
        self.assertEqual(self.index.read_text(), rebuild_index_md(self.vault))
        self.assertNotIn(f"wiki/{TOPIC}", self.index.read_text())
        self.assert_ancestor(first["published_commit"])
        self.assert_ancestor(other["published_commit"])
        changes = run_git(self.root, ["diff-tree", "--no-commit-id", "--name-status", "-r", "HEAD"]).stdout
        self.assertIn(f"D\twiki/{TOPIC}.md", changes)
        self.assertIn(f"D\t.knowledge-wiki/topics/{TOPIC}.json", changes)
        tx = json.loads((self.root / published["transaction_path"]).read_text())
        self.assertEqual([item.get("delete", False) for item in tx["files"]], [True, True, False, False])

        restore_deletion = create_revert_proposal(self.vault, published["published_commit"])
        self.assertEqual(restore_deletion["revert_action"], "restore_page")
        self.publish(restore_deletion)
        self.assertTrue(self.page.is_file())

    def test_later_topic_changes_are_listed_and_diff_uses_current_version(self) -> None:
        first = self.publish(self.seal())
        second = self.publish_update("Claim added in second commit [S1] [S2].")
        third = self.publish_update("Latest version is the review baseline [S1] [S2].")
        self.publish(self.seal("other"))
        proposal = create_revert_proposal(self.vault, second["published_commit"])
        self.assertEqual(proposal["subsequent_commits"], [third["published_commit"]])
        self.assertEqual(proposal["base_commit"], self.vault.git_head())
        self.assertEqual(proposal["candidate_sha256"], first["candidate_sha256"])
        review = (self.root / proposal["review_md_path"]).read_text()
        self.assertIn(third["published_commit"], review)
        self.assertIn("Later commits modified this topic", review)
        self.assertIn("-Latest version is the review baseline", review)
        self.assertIn("+量化结果", review)

    def test_missing_historical_evidence_warns_without_blocking_review_or_publish(self) -> None:
        original = self.publish(self.seal())
        updated = self.publish_update("A changed claim [S1] [S2].")
        (self.root / self.paper["evidence_path"]).unlink()
        proposal = create_revert_proposal(self.vault, updated["published_commit"])
        self.assertEqual(len(proposal["warnings"]), 1)
        warning = proposal["warnings"][0]
        self.assertEqual((warning["source_id"], warning["error_code"]),
                         (self.paper["source_id"], ErrorCode.SOURCE_UNAVAILABLE))
        self.assertIn("Historical evidence warnings", (self.root / proposal["review_md_path"]).read_text())
        self.assertFalse(self.cli("review", proposal["proposal_id"])["stale"])
        self.publish(proposal)
        self.assertEqual(self.cli("show", TOPIC)["verified_citations"], original["verified_citations"])

    def test_reject_preserves_page_and_revert_is_fixed_to_sealed_historical_target(self) -> None:
        published = self.publish(self.seal())
        before = (self.page.read_bytes(), self.relation.read_bytes(), self.index.read_bytes())
        proposal = create_revert_proposal(self.vault, published["published_commit"])
        self.cli("amend", proposal["proposal_id"], "--revision", "1", "draft.md", "--summary", "changes.md",
                 error="INVALID_INPUT")
        proposal_path = (self.root / proposal["review_md_path"]).with_name("proposal.json")
        sealed = json.loads(proposal_path.read_bytes())
        atomic_write_json(proposal_path, {**sealed, "revert_action": "restore_page"})
        self.check_error(ErrorCode.SEAL_MISMATCH, self.publish, proposal)
        atomic_write_json(proposal_path, sealed)
        rejected = self.cli("reject", proposal["proposal_id"], "--revision", "1", "--reason", "Keep the page")
        self.assertEqual(rejected["status"], "rejected")
        self.check_error(ErrorCode.INVALID_INPUT, self.publish, proposal)
        self.assertEqual((self.page.read_bytes(), self.relation.read_bytes(), self.index.read_bytes()), before)
        self.assertEqual(self.vault.git_head(), published["published_commit"])

    def test_invalid_initial_nonformal_multitopic_and_nonancestor_targets(self) -> None:
        root = self.vault.git_head()
        self.cli("revert", root, error="SCOPE_VIOLATION")
        self.cli("revert", "imaginary", error="INVALID_INPUT")
        self.publish(self.seal())
        self.publish(self.seal("other"))
        head = self.vault.git_head()
        tree = run_git(self.root, ["rev-parse", "HEAD^{tree}"]).stdout.strip()
        dangling = run_git(self.root, ["commit-tree", tree, "-p", root, "-m", "Outside HEAD history"]).stdout.strip()
        self.cli("revert", dangling, error="SCOPE_VIOLATION")

        for paths in (["unrelated.txt"], [f"wiki/{TOPIC}.md", "wiki/other.md"]):
            with self.subTest(paths=paths):
                for path in paths:
                    self.write(path, self.candidate("Edited externally [S1]."))
                run_git(self.root, ["add", "--", *paths])
                tree = run_git(self.root, ["write-tree"]).stdout.strip()
                commit = run_git(self.root, ["commit-tree", tree, "-p", head, "-m", "External test edit"]).stdout.strip()
                run_git(self.root, ["update-ref", "HEAD", commit, head])
                self.cli("revert", commit, error="SCOPE_VIOLATION")
                head = commit

    def test_revert_stale_after_another_publication(self) -> None:
        original = self.publish(self.seal())
        proposal = create_revert_proposal(self.vault, original["published_commit"])
        self.publish(self.seal("other"))
        failure = self.check_error(ErrorCode.STALE_BASELINE, self.publish, proposal)
        self.assertIn("base_commit changed", failure.repair_hints["stale_reasons"])
        self.assertTrue(self.page.exists())
