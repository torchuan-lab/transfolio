"""Tests for Personal Agent autonomous mode, seal --publish, and briefing --auto-build."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from knowledge_wiki.capture import import_local_file
from knowledge_wiki.cli import main
from knowledge_wiki.dream import prepare_dream
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.human_format import render_human_response
from knowledge_wiki.proposals import (
    create_revert_proposal,
    prepare_ingest,
    review_proposal,
    seal_proposal,
)
from knowledge_wiki.publish import publish_proposal
from knowledge_wiki.transactions import recover_vault
from knowledge_wiki.vault import (
    atomic_write_json,
    init_vault,
    load_vault,
    read_autonomy_mode,
    read_vault_config,
    save_vault_config,
    write_autonomy_mode,
)


class TestAutonomyMode(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.vault_path = self.root / "vault"
        init_vault(
            self.vault_path,
            attachments_dir=self.root / "attachments",
            preferred_language="zh-CN",
        )
        self.vault = load_vault(self.vault_path)

    def _cli(self, *args: str) -> tuple[int, dict]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--vault", str(self.vault_path), *args])
        return code, json.loads(out.getvalue())

    def _add_source(self, source_id: str, text: str) -> dict:
        path = self.root / f"{source_id}.md"
        path.write_text(text, encoding="utf-8")
        return import_local_file(
            self.vault, path, kind="article", title=f"Source {source_id}", source_id=source_id
        )

    def _write_draft(
        self,
        run_id: str,
        *,
        title: str,
        source_id: str,
        version: str,
        quote: str,
        status: str = "active",
        summary_text: str = "Initial autonomous synthesis.",
    ) -> tuple[Path, Path]:
        run_dir = self.vault.runs_dir / run_id
        cand = run_dir / "candidate.md"
        summ = run_dir / "summary.md"
        cand.write_text(
            "---\n"
            "type: synthesis\n"
            f'title: "{title}"\n'
            'summary: "Evidence-backed autonomous note."\n'
            "tags: [ai-agent]\n"
            f"status: {status}\n"
            'timestamp: "2026-12-17"\n'
            "---\n\n"
            f"# {title}\n\n"
            "## Conclusions\n\n"
            "Autonomous mode keeps deterministic verification while removing manual approval friction [S1].\n\n"
            "## Sources\n\n"
            f'- [S1] `{source_id}` (`{version}`): "{quote}"\n',
            encoding="utf-8",
        )
        summ.write_text(f"- {summary_text}\n", encoding="utf-8")
        return cand, summ

    def test_vault_defaults_to_supervised_and_config_switches_modes(self) -> None:
        self.assertEqual(read_autonomy_mode(self.vault), ("supervised", True))

        code, cfg = self._cli("config")
        self.assertEqual(code, 0)
        self.assertEqual(cfg["data"]["autonomy_mode"], "supervised")
        self.assertTrue(cfg["data"]["autonomy_mode_configured"])

        code, status = self._cli("status")
        self.assertEqual(code, 0)
        self.assertEqual(status["data"]["autonomy_mode"], "supervised")

        code, updated = self._cli("config", "--autonomy", "autonomous")
        self.assertEqual(code, 0)
        self.assertEqual(updated["data"]["autonomy_mode"], "autonomous")
        self.assertEqual(read_autonomy_mode(self.vault), ("autonomous", True))

    def test_legacy_config_and_plain_seal_require_separate_local_write_authorization(self) -> None:
        quote = "The same evidence supports a pending draft."
        src = self._add_source("src-legacy", quote)
        head = self.vault.git_head()
        before = {path.name: path.read_bytes() for path in self.vault.wiki_dir.iterdir()}
        for key, mode, flags in (
            ("missing-mode", None, ("--publish",)),
            ("legacy-autonomous", "autonomous", ()),
        ):
            with self.subTest(key=key):
                raw = read_vault_config(self.vault)
                if mode is None:
                    raw.pop("autonomy_mode")
                else:
                    raw["autonomy_mode"] = mode
                save_vault_config(self.vault, raw)
                self.assertEqual(read_autonomy_mode(self.vault), (mode or "supervised", mode is not None))
                prep = prepare_ingest(self.vault, key, ["src-legacy"], title="Legacy vault")
                cand, summ = self._write_draft(
                    prep["run_id"], title="Legacy vault", source_id="src-legacy", version=src["version"], quote=quote,
                )
                code, res = self._cli("seal", prep["run_id"], str(cand), "--summary", str(summ), *flags)
                self.assertEqual(code, 0, res)
                self.assertEqual(res["data"]["status"], "pending")
                self.assertFalse(res["data"].get("auto_published"))
                self.assertIn("Pending approval", render_human_response("seal", res["data"]))
                self.assertEqual(self.vault.git_head(), head)
                self.assertEqual(read_vault_config(self.vault), raw)
                self.assertEqual({path.name: path.read_bytes() for path in self.vault.wiki_dir.iterdir()}, before)

    def test_mode_switch_after_seal_preserves_pending_proposal(self) -> None:
        write_autonomy_mode(self.vault, "autonomous")
        quote = "Verified evidence survives an autonomy mode change."
        src = self._add_source("src-mode-change", quote)
        prep = prepare_ingest(self.vault, "mode-change", ["src-mode-change"], title="Mode change")
        cand, summ = self._write_draft(
            prep["run_id"], title="Mode change", source_id="src-mode-change", version=src["version"], quote=quote,
        )
        head = self.vault.git_head()

        def seal_then_switch(*args, **kwargs):
            sealed = seal_proposal(*args, **kwargs)
            write_autonomy_mode(self.vault, "supervised")
            return sealed

        with patch("knowledge_wiki.publish.seal_proposal", side_effect=seal_then_switch):
            code, res = self._cli("seal", prep["run_id"], str(cand), "--summary", str(summ), "--publish")
        self.assertEqual(code, 0, res)
        self.assertEqual(res["data"]["status"], "pending")
        self.assertFalse(res["data"]["auto_published"])
        self.assertEqual(self.vault.git_head(), head)
        self.assertFalse((self.vault.wiki_dir / "mode-change.md").exists())

    def test_seal_publish_auto_publishes_and_preserves_quote_guard(self) -> None:
        write_autonomy_mode(self.vault, "autonomous")
        quote = "Deterministic citation sealing prevents fabricated quotes from entering wiki."
        src = self._add_source("src-alpha", f"# Alpha\n\n{quote}\n")
        prep = prepare_ingest(self.vault, "agent-autonomy", ["src-alpha"], title="Agent Autonomy")
        head_before = self.vault.git_head()

        # Fabricated quote is still blocked even when --publish is passed.
        bad_cand, bad_summ = self._write_draft(
            prep["run_id"],
            title="Agent Autonomy",
            source_id="src-alpha",
            version=src["version"],
            quote="This quote was fabricated by an AI.",
        )
        code, err = self._cli(
            "seal", prep["run_id"], str(bad_cand), "--summary", str(bad_summ), "--publish"
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(err["error_code"], ErrorCode.QUOTE_NOT_FOUND)
        self.assertEqual(self.vault.git_head(), head_before)

        # Valid verbatim quote seals and auto-publishes in one command.
        good_cand, good_summ = self._write_draft(
            prep["run_id"],
            title="Agent Autonomy",
            source_id="src-alpha",
            version=src["version"],
            quote=quote,
        )
        code, res = self._cli(
            "seal", prep["run_id"], str(good_cand), "--summary", str(good_summ), "--publish"
        )
        self.assertEqual(code, 0, res)
        data = res["data"]
        self.assertTrue(data["auto_published"])
        self.assertEqual(data["status"], "published")
        self.assertEqual(data["published_commit"], self.vault.git_head())
        self.assertNotEqual(self.vault.git_head(), head_before)
        self.assertEqual(data["revert_command"], f"folio revert {data['published_commit']}")
        self.assertTrue((self.vault.wiki_dir / "agent-autonomy.md").is_file())
        self.assertIn("[auto]", (self.vault.wiki_dir / "_log.md").read_text(encoding="utf-8"))

    def test_seal_publish_respects_supervised_mode_and_amend_publish_works(self) -> None:
        quote = "Supervised mode pauses before publishing to formal wiki paths."
        src = self._add_source("src-beta", f"# Beta\n\n{quote}\n")
        self._cli("config", "--autonomy", "supervised")
        prep = prepare_ingest(self.vault, "supervised-topic", ["src-beta"], title="Supervised Topic")
        cand, summ = self._write_draft(
            prep["run_id"],
            title="Supervised Topic",
            source_id="src-beta",
            version=src["version"],
            quote=quote,
        )
        head_before = self.vault.git_head()
        code, res = self._cli(
            "seal", prep["run_id"], str(cand), "--summary", str(summ), "--publish"
        )
        self.assertEqual(code, 0, res)
        self.assertFalse(res["data"]["auto_published"])
        self.assertEqual(res["data"]["status"], "pending")
        self.assertIn("supervised", res["data"]["auto_publish_skipped_reason"])
        self.assertEqual(self.vault.git_head(), head_before)

        # Switching back to autonomous allows amend --publish to finish in one step.
        self._cli("config", "--autonomy", "autonomous")
        code, amended = self._cli(
            "amend",
            res["data"]["proposal_id"],
            "--revision",
            str(res["data"]["revision"]),
            str(cand),
            "--summary",
            str(summ),
            "--publish",
        )
        self.assertEqual(code, 0, amended)
        self.assertTrue(amended["data"]["auto_published"])
        self.assertEqual(amended["data"]["status"], "published")
        self.assertEqual(amended["data"]["revision"], 2)

        # Revert proposals can never be auto-published.
        revert_prop = create_revert_proposal(
            self.vault, amended["data"]["published_commit"], reason="Undo test"
        )
        with self.assertRaises(WikiError) as ctx:
            publish_proposal(
                self.vault,
                revert_prop["proposal_id"],
                revert_prop["revision"],
                revert_prop["seal_sha256"],
                auto_published=True,
            )
        self.assertEqual(ctx.exception.error_code, ErrorCode.INVALID_INPUT)

    def test_recover_uses_only_the_exact_committed_log_entry_for_auto_publication(self) -> None:
        write_autonomy_mode(self.vault, "autonomous")
        quote = "The original source supports both proposed topics."
        src = self._add_source("src-recover", quote)

        def prepare(topic):
            prep = prepare_ingest(self.vault, topic, ["src-recover"], title=topic)
            cand, summ = self._write_draft(
                prep["run_id"], title=topic, source_id="src-recover", version=src["version"], quote=quote,
                status="needs_review",
            )
            return seal_proposal(self.vault, prep["run_id"], cand, summ)

        def interrupt_receipt(path, payload):
            if path.name == "proposal.json":
                raise OSError("Simulated interruption after the Git commit.")
            atomic_write_json(path, payload)

        automatic_commit = None
        for operation in ("automatic", "manual", "revert"):
            with self.subTest(operation=operation):
                proposal = (
                    create_revert_proposal(self.vault, automatic_commit)
                    if operation == "revert" else prepare(operation)
                )
                args = (self.vault, proposal["proposal_id"], proposal["revision"], proposal["seal_sha256"])
                with patch("knowledge_wiki.publish.atomic_write_json", side_effect=interrupt_receipt):
                    with self.assertRaisesRegex(OSError, "after the Git commit"):
                        publish_proposal(*args, auto_published=operation == "automatic")
                head = self.vault.git_head()
                self.assertEqual(review_proposal(self.vault, proposal["proposal_id"])["status"], "pending")
                self.assertEqual(len(recover_vault(self.vault)["finalized"]), 1)

                receipt = publish_proposal(*args)
                self.assertEqual(receipt["published_commit"], head)
                self.assertEqual(self.vault.git_head(), head)
                if operation == "automatic":
                    automatic_commit = head
                    self.assertTrue(receipt["auto_published"])
                    self.assertTrue(receipt["needs_review"])
                    self.assertEqual(receipt["revert_command"], f"folio revert {head}")
                else:
                    self.assertNotIn("auto_published", receipt)

    def test_dream_needs_review_auto_publishes_and_surfaces_in_briefing_auto_build(self) -> None:
        write_autonomy_mode(self.vault, "autonomous")
        quote_v1 = "Initial evidence supports explicitly authorized local publishing."
        quote_v2 = "Conflicting benchmark flags one edge case requiring Editor review."
        src1 = self._add_source("src-v1", f"# V1\n\n{quote_v1}\n")
        src2 = self._add_source("src-v2", f"# V2\n\n{quote_v2}\n")

        prep1 = prepare_ingest(self.vault, "dream-topic", ["src-v1"], title="Dream Topic")
        c1, s1 = self._write_draft(
            prep1["run_id"],
            title="Dream Topic",
            source_id="src-v1",
            version=src1["version"],
            quote=quote_v1,
        )
        code, _ = self._cli("seal", prep1["run_id"], str(c1), "--summary", str(s1), "--publish")
        self.assertEqual(code, 0)

        dream = prepare_dream(self.vault, "dream-topic", add_source_ids=["src-v2"])
        c2, s2 = self._write_draft(
            dream["run_id"],
            title="Dream Topic",
            source_id="src-v2",
            version=src2["version"],
            quote=quote_v2,
            status="needs_review",
            summary_text="Added conflicting source and marked needs_review.",
        )
        code, dream_pub = self._cli(
            "seal", dream["run_id"], str(c2), "--summary", str(s2), "--publish"
        )
        self.assertEqual(code, 0, dream_pub)
        result = dream_pub["data"]
        self.assertTrue(result["auto_published"])
        self.assertTrue(result["needs_review"])
        self.assertEqual(result["review_card"]["status"], "published")
        self.assertEqual(result["review_card"]["actions"], [])
        receipt = render_human_response("seal", result)
        self.assertIn("Written to the local wiki · needs_review", receipt)
        self.assertIn(result["published_commit"], receipt)
        self.assertIn(result["revert_command"], receipt)
        replay = publish_proposal(self.vault, result["proposal_id"], result["revision"], result["seal_sha256"])
        self.assertEqual(replay["published_commit"], self.vault.git_head())
        self.assertEqual(replay["published_commit"], result["published_commit"])
        self.assertEqual(replay["revert_command"], result["revert_command"])
        self.assertTrue(replay["needs_review"])

        # Bare briefing stays read-only when missing.
        code, missing = self._cli("briefing")
        self.assertEqual(code, 0)
        self.assertFalse(missing["data"]["exists"])

        # --auto-build builds today's briefing on demand and surfaces auto-published updates.
        code, built = self._cli("briefing", "--auto-build", "--include-captured")
        self.assertEqual(code, 0, built)
        self.assertTrue(built["data"]["exists"])
        self.assertTrue(built["data"]["auto_built"])
        updates = built["data"]["memory_health"]["auto_published_updates"]
        self.assertTrue(any(row["topic_id"] == "dream-topic" and row["needs_review"] for row in updates))

        issue_md = (self.vault.root / built["data"]["index_path"]).read_text(encoding="utf-8")
        self.assertIn("自动更新", issue_md)
        self.assertIn("待复核", issue_md)
        self.assertIn("dream-topic.md", issue_md)


if __name__ == "__main__":
    unittest.main()
