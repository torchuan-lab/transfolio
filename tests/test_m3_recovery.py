"""M3 crash injection, journal reconciliation, and cross-process writer locking."""

from __future__ import annotations

import json
import select
import subprocess
import sys
from unittest.mock import patch

from test_m3_dream import TOPIC, M3Fixture

from knowledge_wiki.errors import ErrorCode
from knowledge_wiki.proposals import create_revert_proposal, review_proposal
from knowledge_wiki.vault import atomic_write_bytes, atomic_write_json, run_git


class TestM3Recovery(M3Fixture):
    def journal(self, proposal: dict) -> tuple:
        for path in self.vault.transactions_dir.glob("*.json"):
            tx = json.loads(path.read_bytes())
            if tx["proposal_id"] == proposal["proposal_id"] and tx["status"] != "rolled_back":
                return path, tx
        self.fail("Expected an active transaction journal")

    def assert_pending(self, proposal: dict) -> None:
        self.assertEqual(review_proposal(self.vault, proposal["proposal_id"])["status"], "pending")

    def assert_formal_clean(self) -> None:
        self.assertEqual(run_git(self.root, ["status", "--porcelain", "--", "wiki/", ".knowledge-wiki/topics/"]).stdout, "")

    def interrupt_git(self, proposal: dict, command: str, *, after: bool) -> None:
        def git(root, args, **kwargs):
            if args[0] == command:
                if after:
                    run_git(root, args, **kwargs)
                raise KeyboardInterrupt
            return run_git(root, args, **kwargs)

        with patch("knowledge_wiki.publish.run_git", side_effect=git), self.assertRaises(KeyboardInterrupt):
            self.publish(proposal)

    def test_crash_a_prepared_journal_leaves_head_and_original_files_intact(self) -> None:
        proposal = self.seal()
        head, index = self.vault.git_head(), self.index.read_bytes()

        def interrupt_after_journal(path, payload):
            atomic_write_json(path, payload)
            if payload.get("status") == "prepared":
                raise KeyboardInterrupt

        with patch("knowledge_wiki.publish.atomic_write_json", side_effect=interrupt_after_journal):
            with self.assertRaises(KeyboardInterrupt):
                self.publish(proposal)
        path, tx = self.journal(proposal)
        self.assertNotIn("commit_id", tx)
        self.assertFalse(self.page.exists())
        result = self.cli("recover")
        self.assertEqual((result["git_head"], result["recovered_count"]), (head, 1))
        self.assertEqual(result["rolled_back"][0]["tx_id"], tx["tx_id"])
        self.assertEqual(json.loads(path.read_bytes())["status"], "rolled_back")
        self.assertEqual(self.index.read_bytes(), index)
        self.assert_pending(proposal)
        self.assertEqual(self.cli("recover")["recovered_count"], 0)
        self.publish(proposal)

    def test_crash_b_after_partial_write_is_rolled_back_before_different_proposal_publishes(self) -> None:
        interrupted = self.seal()
        other = self.seal("other")
        old_index = self.index.read_bytes()

        def interrupt_after_page(path, contents, **kwargs):
            atomic_write_bytes(path, contents, **kwargs)
            if path == self.page:
                raise KeyboardInterrupt

        with patch("knowledge_wiki.publish.atomic_write_bytes", side_effect=interrupt_after_page):
            with self.assertRaises(KeyboardInterrupt):
                self.publish(interrupted)
        journal, _ = self.journal(interrupted)
        self.assertTrue(self.page.exists())
        self.assertFalse(self.relation.exists())
        self.assertEqual(self.index.read_bytes(), old_index)
        self.publish(other)
        self.assertFalse(self.page.exists())
        self.assertEqual(json.loads(journal.read_bytes())["status"], "rolled_back")
        self.assert_pending(interrupted)
        self.assert_formal_clean()

    def test_process_exit_inside_atomic_write_recovers_journal_owned_tempfile(self) -> None:
        proposal = self.seal()
        code = """
import os
import sys
from pathlib import Path
from unittest.mock import patch
from knowledge_wiki.cli import main

replace = os.replace

def interrupt(src, dst):
    if Path(dst).parent.name == "wiki":
        os._exit(73)
    return replace(src, dst)

with patch("os.replace", interrupt):
    raise SystemExit(main(sys.argv[1:]))
"""
        result = subprocess.run([
            sys.executable, "-c", code, "--vault", str(self.root), "publish", proposal["proposal_id"],
            "--revision", "1", "--seal", proposal["seal_sha256"],
        ], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
        _, tx = self.journal(proposal)
        self.assertEqual(len(list(self.vault.wiki_dir.glob(f".*.{tx['tx_id']}-*.tmp"))), 1)
        self.assertFalse(self.page.exists())
        self.assertEqual(self.cli("recover")["rolled_back"][0]["tx_id"], tx["tx_id"])
        self.assertEqual(list(self.vault.wiki_dir.glob(".*.tmp")), [])
        self.assert_pending(proposal)
        self.assert_formal_clean()

    def test_crash_b_after_staged_deletions_recovers_files_modes_and_unrelated_index(self) -> None:
        initial = self.publish(self.seal())
        self.page.chmod(0o640)
        proposal = create_revert_proposal(self.vault, initial["published_commit"])
        formal = {path: path.read_bytes() for path in (self.page, self.relation, self.index)}
        self.write("other.txt", "Unrelated staged content")
        run_git(self.root, ["add", "--", "other.txt"])

        self.interrupt_git(proposal, "reset", after=True)
        tx_path, tx = self.journal(proposal)
        self.assertFalse(self.page.exists())
        self.assertFalse(self.relation.exists())
        self.assertIn(f"D\twiki/{TOPIC}.md", run_git(self.root, ["diff", "--cached", "--name-status"]).stdout)
        recovery = self.cli("recover")
        self.assertEqual(recovery["rolled_back"][0]["tx_id"], tx["tx_id"])
        self.assertEqual(json.loads(tx_path.read_bytes())["status"], "rolled_back")
        self.assertEqual({path: path.read_bytes() for path in formal}, formal)
        self.assertEqual(self.page.stat().st_mode & 0o777, 0o640)
        self.assertEqual(run_git(self.root, ["diff", "--cached", "--name-only"]).stdout.splitlines(), ["other.txt"])
        self.assert_pending(proposal)
        self.publish(proposal)
        self.assertFalse(self.page.exists())
        self.assert_formal_clean()

    def test_crash_c_recovery_finishes_metadata_resyncs_worktree_and_never_commits_twice(self) -> None:
        proposal = self.seal()
        old_head, old_index = self.vault.git_head(), self.index.read_bytes()
        self.interrupt_git(proposal, "update-ref", after=True)
        journal, tx = self.journal(proposal)
        new_head, new_index = self.vault.git_head(), self.index.read_bytes()
        self.assertNotEqual(new_head, old_head)
        self.assertEqual(tx["commit_id"], new_head)
        self.assertEqual(tx["status"], "prepared")
        self.assert_pending(proposal)

        self.page.unlink()
        self.relation.unlink()
        self.index.write_bytes(old_index)
        paths = [entry["path"] for entry in tx["files"]]
        run_git(self.root, ["reset", "-q", old_head, "--", *paths])
        result = self.cli("recover")
        self.assertEqual(result["finalized"][0]["tx_id"], tx["tx_id"])
        self.assertEqual(result["rolled_back"], [])
        self.assertEqual(json.loads(journal.read_bytes())["status"], "committed")
        self.assertEqual(self.index.read_bytes(), new_index)
        self.assertTrue(self.page.is_file())
        self.assertTrue(self.relation.is_file())
        receipt = self.publish(proposal)
        self.assertEqual(receipt["published_commit"], new_head)
        self.assertEqual(self.cli("recover")["recovered_count"], 0)
        self.assertEqual(self.vault.git_head(), new_head)
        self.assert_formal_clean()

    def test_crash_c_retried_delete_replays_removal_from_committed_tree(self) -> None:
        initial = self.publish(self.seal())
        proposal = create_revert_proposal(self.vault, initial["published_commit"])
        earlier = {path: (path.read_bytes(), path.stat().st_mode & 0o777) for path in (self.page, self.relation)}
        self.interrupt_git(proposal, "update-ref", after=True)
        new_head = self.vault.git_head()
        for path, (contents, mode) in earlier.items():
            atomic_write_bytes(path, contents, mode=mode)
        recovered = self.publish(proposal)
        self.assertEqual(recovered["published_commit"], new_head)
        self.assertEqual(self.vault.git_head(), new_head)
        self.assertFalse(self.page.exists())
        self.assertFalse(self.relation.exists())
        self.assert_formal_clean()

    def test_crash_c_finds_publication_in_advanced_head_history(self) -> None:
        proposal = self.seal()
        self.interrupt_git(proposal, "update-ref", after=True)
        commit = self.vault.git_head()
        self.write("external.md", "An independent change after publication.\n")
        run_git(self.root, ["add", "--", "external.md"])
        tree = run_git(self.root, ["write-tree"]).stdout.strip()
        advanced = run_git(self.root, ["commit-tree", tree, "-p", commit, "-m", "Independent change"]).stdout.strip()
        run_git(self.root, ["update-ref", "HEAD", advanced, commit])

        result = self.cli("recover")
        self.assertEqual(result["git_head"], advanced)
        self.assertEqual(result["finalized"][0]["git_head"], commit)
        self.assertEqual(self.publish(proposal)["published_commit"], commit)
        self.assertEqual(self.vault.git_head(), advanced)
        self.assert_formal_clean()

    def test_crash_d_reports_manual_worktree_and_index_conflicts_without_mutating_anything(self) -> None:
        proposal = self.seal()
        self.interrupt_git(proposal, "update-ref", after=False)
        journal, tx = self.journal(proposal)
        self.page.write_bytes(b"Manual page edit\n")
        self.relation.write_bytes(b"Manual relation edit\n")
        run_git(self.root, ["add", "--", self.vault.relpath(self.relation)])
        self.write("wiki/manual.md", "Unrelated formal edit")
        before = (journal.read_bytes(), self.index.read_bytes(), self.page.read_bytes(), self.relation.read_bytes())
        staged = run_git(self.root, ["diff", "--cached", "--binary"]).stdout
        result = self.cli("recover", error="GIT_DIRTY_CONFLICT")
        self.assertEqual(result["repair_hints"]["transaction_id"], tx["tx_id"])
        self.assertEqual(set(result["repair_hints"]["paths"]), {
            self.vault.relpath(self.page), self.vault.relpath(self.relation), "wiki/manual.md",
        })
        self.assertEqual((journal.read_bytes(), self.index.read_bytes(), self.page.read_bytes(), self.relation.read_bytes()), before)
        self.assertEqual(run_git(self.root, ["diff", "--cached", "--binary"]).stdout, staged)
        self.assertEqual(self.vault.git_head(), tx["old_head"])
        self.assert_pending(proposal)

    def test_crash_d_after_cas_does_not_overwrite_user_edit_or_mark_published(self) -> None:
        proposal = self.seal()
        self.interrupt_git(proposal, "update-ref", after=True)
        path, tx = self.journal(proposal)
        self.index.write_bytes(b"Manually authored index\n")
        failure = self.check_error(ErrorCode.GIT_DIRTY_CONFLICT, self.publish, proposal)
        self.assertEqual(failure.repair_hints["paths"], ["wiki/_index.md"])
        self.assertEqual(failure.repair_hints["transaction_id"], tx["tx_id"])
        self.assertEqual(self.index.read_bytes(), b"Manually authored index\n")
        self.assertEqual(json.loads(path.read_bytes())["status"], "prepared")
        self.assertEqual(self.vault.git_head(), tx["commit_id"])
        self.assert_pending(proposal)

    def test_old_journal_without_recorded_git_blobs_can_roll_back_staged_work(self) -> None:
        proposal = self.seal()
        head = self.vault.git_head()
        self.interrupt_git(proposal, "update-ref", after=False)
        path, tx = self.journal(proposal)
        tx.pop("commit_id")
        for entry in tx["files"]:
            entry["new_sha256"] = entry.pop("new_b64_sha256")
            for field in ("new_blob", "new_mode", "new_git_mode"):
                entry.pop(field)
        atomic_write_json(path, tx)
        self.assertEqual(self.cli("recover")["rolled_back"][0]["tx_id"], tx["tx_id"])
        self.assertEqual(self.vault.git_head(), head)
        self.assertFalse(self.page.exists())
        self.assert_pending(proposal)
        self.assert_formal_clean()

    def test_commit_identity_is_verified_before_cas(self) -> None:
        proposal = self.seal()
        head = self.vault.git_head()

        def substitute_commit(root, args, **kwargs):
            if args[0] == "commit-tree":
                return run_git(root, ["rev-parse", "HEAD"])
            return run_git(root, args, **kwargs)

        with patch("knowledge_wiki.publish.run_git", side_effect=substitute_commit):
            self.check_error(ErrorCode.GIT_DIRTY_CONFLICT, self.publish, proposal)
        self.assertEqual(self.vault.git_head(), head)
        self.assertFalse(self.page.exists())
        self.assert_pending(proposal)

    def lock_holder(self) -> subprocess.Popen:
        code = """
import sys
from pathlib import Path
from knowledge_wiki.vault import load_vault

with load_vault(Path(sys.argv[1])).write_lock():
    print("locked", flush=True)
    sys.stdin.readline()
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(self.root)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.stop_process, proc)
        self.assertTrue(select.select([proc.stdout], [], [], 10)[0], "Lock holder did not signal readiness")
        self.assertEqual(proc.stdout.readline().strip(), "locked")
        return proc

    @staticmethod
    def stop_process(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=10)

    def test_cross_process_lock_timeout_then_recover_after_release(self) -> None:
        holder = self.lock_holder()
        code = """
import sys
from unittest.mock import patch
from knowledge_wiki.cli import main
from knowledge_wiki.vault import Vault

lock = Vault.write_lock
with patch.object(Vault, "write_lock", lambda vault: lock(vault, timeout_seconds=0.15)):
    raise SystemExit(main(["--vault", sys.argv[1], "recover"]))
"""
        timeout = subprocess.run([sys.executable, "-c", code, str(self.root)], capture_output=True, text=True, timeout=15)
        error = self.response(timeout.returncode, timeout.stdout, timeout.stderr, error="LOCK_TIMEOUT")
        self.assertEqual(error["repair_hints"]["lock_path"], str(self.vault.lock_path))
        holder.communicate(input="release\n", timeout=10)
        self.assertEqual(holder.returncode, 0)
        self.assertEqual(self.cli("recover")["recovered_count"], 0)

    def test_concurrent_seals_of_same_topic_see_pending_and_store_complete_revisions(self) -> None:
        run = self.prepare()
        holder = self.lock_holder()
        command = self.cli_command("seal", run["run_id"], "draft.md", "--summary", "changes.md")
        processes = []
        for model in ("model-one", "model-two"):
            proc = subprocess.Popen([*command, "--model-id", model], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(self.stop_process, proc)
            processes.append(proc)
        holder.communicate(input="release\n", timeout=10)
        results = []
        for proc in processes:
            stdout, stderr = proc.communicate(timeout=15)
            results.append(self.response(proc.returncode, stdout, stderr))
        first, second = sorted(results, key=lambda item: len(item["existing_pending_proposals"]))
        self.assertEqual(first["existing_pending_proposals"], [])
        self.assertEqual(second["existing_pending_proposals"][0]["proposal_id"], first["proposal_id"])
        for proposal in results:
            directory = (self.root / proposal["review_md_path"]).parent
            self.assertEqual({path.name for path in directory.iterdir()},
                             {"candidate.md", "summary.md", "proposal.json", "review.md"})
            self.assert_pending(proposal)
        self.assertEqual(len(list(self.vault.reviews_dir.iterdir())), 2)
        self.assertFalse(self.page.exists())
