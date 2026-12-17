"""Tests for Personal Agent autonomous mode, seal --publish, and briefing --auto-build."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from knowledge_wiki.capture import import_local_file
from knowledge_wiki.cli import main
from knowledge_wiki.dream import prepare_dream
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.proposals import create_revert_proposal, prepare_ingest
from knowledge_wiki.publish import publish_proposal
from knowledge_wiki.vault import (
    init_vault,
    load_vault,
    read_autonomy_mode,
    read_vault_config,
    save_vault_config,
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

    def test_vault_defaults_to_autonomous_and_config_switches_modes(self) -> None:
        self.assertEqual(read_autonomy_mode(self.vault), ("autonomous", True))

        code, cfg = self._cli("config")
        self.assertEqual(code, 0)
        self.assertEqual(cfg["data"]["autonomy_mode"], "autonomous")
        self.assertTrue(cfg["data"]["autonomy_mode_configured"])

        code, status = self._cli("status")
        self.assertEqual(code, 0)
        self.assertEqual(status["data"]["autonomy_mode"], "autonomous")

        code, updated = self._cli("config", "--autonomy", "supervised")
        self.assertEqual(code, 0)
        self.assertEqual(updated["data"]["autonomy_mode"], "supervised")
        self.assertEqual(read_autonomy_mode(self.vault), ("supervised", True))

        # Legacy Vault configs without autonomy_mode default to autonomous.
        raw = read_vault_config(self.vault)
        raw.pop("autonomy_mode", None)
        save_vault_config(self.vault, raw)
        self.assertEqual(read_autonomy_mode(self.vault), ("autonomous", False))

    def test_seal_publish_auto_publishes_and_preserves_quote_guard(self) -> None:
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

    def test_dream_needs_review_auto_publishes_and_surfaces_in_briefing_auto_build(self) -> None:
        quote_v1 = "Initial evidence supports autonomous default publishing."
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
        self.assertTrue(dream_pub["data"]["auto_published"])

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
