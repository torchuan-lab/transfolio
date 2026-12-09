"""M2 CLI workflow from source snapshots through reviewed publication and search."""

from __future__ import annotations

import json
import subprocess
import sys

from test_m2_evidence import PAPER_QUOTE, WikiFixture

from knowledge_wiki.proposals import prepare_ingest
from knowledge_wiki.publish import rebuild_index_md
from knowledge_wiki.vault import run_git


class TestM2Workflow(WikiFixture):
    def cli(self, *args: str, error: str | None = None) -> dict:
        result = subprocess.run(
            [sys.executable, "-m", "knowledge_wiki", "--vault", str(self.root), *args],
            capture_output=True, text=True, check=False, timeout=15,
        )
        self.assertEqual(result.returncode, 2 if error else 0, result.stdout + result.stderr)
        response = json.loads(result.stdout)
        self.assertEqual(response["contract_version"], "1.0")
        self.assertEqual(response["command"], args[0])
        self.assertEqual(response["ok"], error is None)
        if error:
            self.assertEqual(response["error_code"], error)
            return response
        return response["data"]

    def prepare(self, topic: str, title: str | None = None) -> dict:
        args = ["prepare", topic, "--source", self.paper["source_id"], "--source", self.transcript["source_id"],
                "--source", self.paper["source_id"]]
        if title:
            args.extend(["--title", title])
        return self.cli(*args)

    def seal(self, snapshot: dict, **kwargs) -> dict:
        return self.cli("seal", snapshot["run_id"], "draft.md", "--summary", "changes.md", "--model-id", "test-model", **kwargs)

    def test_dual_source_review_amend_publish_and_read_in_fresh_processes(self) -> None:
        start = self.vault.git_head()
        initial_index = (self.root / "wiki/_index.md").read_bytes()
        snapshot = self.prepare("quantization", "量化技术")
        self.assertEqual([item["source_id"] for item in snapshot["sources"]], ["arxiv-2505.17612", "episode-42"])
        self.assertTrue(snapshot["is_new_topic"])
        self.assertEqual(snapshot["base_commit"], start)
        self.assertEqual(snapshot["operation"], "ingest")
        self.assertEqual(snapshot["existing_pending_proposals"], [])
        self.assertEqual(len(snapshot["snapshot_sha256"]), 64)
        self.assertEqual(json.loads((self.root / snapshot["snapshot_path"]).read_text())["contract_version"], "1.0")

        self.write("changes.md", "Compare the source conditions.\n")
        self.write("draft.md", self.candidate().replace("98.4", "99.4"))
        bad = self.seal(snapshot, error="QUOTE_NOT_FOUND")
        self.assertTrue(bad["repair_hints"]["closest_lines"])
        self.write("draft.md", self.candidate())
        first = self.seal(snapshot)
        proposal_id = first["proposal_id"]
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["model_id"], "test-model")
        self.assertEqual(first["snapshot_sha256"], snapshot["snapshot_sha256"])
        self.assertEqual(len(first["candidate_sha256"]), 64)
        self.assertEqual(len(first["summary_sha256"]), 64)
        self.assertEqual(self.prepare("quantization", "量化技术")["existing_pending_proposals"][0]["proposal_id"], proposal_id)
        self.assertFalse(self.cli("review", proposal_id)["stale"])
        review = (self.root / first["review_md_path"]).read_text()
        for part in (proposal_id, first["seal_sha256"], "--revision 1", "Compare the source conditions.",
                     "--- wiki/quantization.md", "[[sources/", "00:00:01 - 00:00:08", PAPER_QUOTE, self.candidate()):
            self.assertIn(part, review)
        self.assertEqual((self.root / "wiki/_index.md").read_bytes(), initial_index)
        self.assertEqual(self.cli("topics")["topics"], [])
        self.assertEqual(self.cli("search", "量化")["hits"], [])
        self.cli("show", "quantization", error="SOURCE_NOT_FOUND")

        self.write("draft.md", self.candidate("单设备可复核实验 [S1] [S2]。"))
        second = self.cli("amend", proposal_id, "--revision", "1", "draft.md", "--summary", "changes.md",
                          "--model-id", "model-revision-2")
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["model_id"], "model-revision-2")
        self.assertNotEqual(second["seal_sha256"], first["seal_sha256"])
        self.assertIn("+单设备可复核实验", second["amend_diff"])
        self.assertEqual(self.cli("review", proposal_id)["all_revisions"], [1, 2])
        self.assertEqual(self.cli("review", proposal_id, "--revision", "1")["status"], "superseded")
        self.cli("publish", proposal_id, "--revision", "1", "--seal", first["seal_sha256"], error="INVALID_INPUT")
        published = self.cli("publish", proposal_id, "--revision", "2", "--seal", second["seal_sha256"])
        self.assertEqual(published["status"], "published")
        new_head = self.vault.git_head()
        self.assertEqual(new_head, published["published_commit"])
        self.assertEqual(run_git(self.root, ["rev-parse", "HEAD^"]).stdout.strip(), start)
        self.assertEqual(run_git(self.root, ["log", "-1", "--format=%s"]).stdout.strip(),
                         f"docs(wiki): publish quantization ({proposal_id} r2)")
        self.assertEqual(set(run_git(self.root, ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]).stdout.splitlines()),
                         {"wiki/_index.md", "wiki/_log.md", "wiki/quantization.md",
                          ".knowledge-wiki/topics/quantization.json"})
        transaction = json.loads((self.root / published["transaction_path"]).read_text())
        self.assertEqual((transaction["status"], transaction["old_head"], transaction["new_head"]),
                         ("committed", start, new_head))

        published_page = self.cli("show", "quantization")
        self.assertEqual(published_page["git_head"], new_head)
        self.assertIn("单设备可复核实验", published_page["body"])
        self.assertEqual(published_page["sources"], snapshot["sources"])
        self.assertEqual(published_page["verified_citations"], second["verified_citations"])
        topic = self.cli("topics")["topics"][0]
        self.assertEqual((topic["topic_id"], topic["title"], topic["source_count"]), ("quantization", "量化技术", 2))
        index = self.root / "wiki/_index.md"
        self.assertIn("[量化技术](./quantization.md)", index.read_text())
        self.assertEqual(index.read_text(), rebuild_index_md(self.vault))
        hits = self.cli("search", "单设备 QUANTIZATION", "--limit", "1")["hits"]
        self.assertEqual(hits[0]["topic_id"], "quantization")
        self.assertEqual(hits[0]["evidence_paths"], [self.paper["evidence_path"], self.transcript["evidence_path"]])
        self.assertTrue(any("单设备" in line["preview"] for line in hits[0]["matches"]))
        index.unlink()
        self.assertEqual(self.cli("topics")["topics"], [topic])
        self.assertEqual(self.cli("search", "单设备 QUANTIZATION", "--limit", "1")["hits"], hits)
        self.assertFalse(index.exists())

    def test_existing_topic_merges_latest_bindings_and_reject_keeps_page(self) -> None:
        self.write("draft.md", self.candidate())
        self.write("changes.md", "Evidence comparison\n")
        initial = self.seal(self.prepare("quantization", "量化技术"))
        self.cli("publish", initial["proposal_id"], "--revision", "1", "--seal", initial["seal_sha256"])
        head = self.vault.git_head()
        page = self.root / "wiki/quantization.md"
        before = page.read_bytes()
        updated = self.import_source("old-paper.md", PAPER_QUOTE + "\nUpdated notes.", "paper", self.paper["source_id"])
        run = prepare_ingest(self.vault, "quantization", [self.transcript["source_id"]])
        self.assertFalse(run["is_new_topic"])
        self.assertEqual(run["title"], "量化技术")
        self.assertEqual(run["sources"][0]["version"], updated["version"])
        self.assertNotEqual(updated["version"], self.paper["version"])
        self.assertIsNotNone(run["target_page_sha256"])
        self.assertIsNotNone(run["topic_relation_sha256"])
        self.write("draft.md", self.candidate().replace(self.paper["version"], updated["version"]))
        proposal = self.seal(run)
        result = self.cli("reject", proposal["proposal_id"], "--revision", "1", "--reason", "Needs replication")
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["reject_reason"], "Needs replication")
        self.assertTrue(result["rejected_at"])
        self.assertEqual(self.vault.git_head(), head)
        self.assertEqual(page.read_bytes(), before)
        self.assertEqual(self.cli("show", "quantization")["sources"][0]["version"], self.paper["version"])
        self.cli("publish", proposal["proposal_id"], "--revision", "1", "--seal", proposal["seal_sha256"], error="INVALID_INPUT")
