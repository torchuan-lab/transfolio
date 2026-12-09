import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from knowledge_wiki.capture import import_local_file
from knowledge_wiki.chunking import (
    build_triage_window,
    estimate_tokens,
)
from knowledge_wiki.cli import main
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.triage import (
    _resolve_section_id,
    compute_overall_score,
    compute_triage_decision,
    interests_fingerprint,
    rerank_triage_ties,
    run_triage,
)
from knowledge_wiki.vault import (
    init_vault,
    load_vault,
    read_vault_config,
    save_vault_config,
)


class StubClient:
    endpoint = "https://api.example.test/v1"
    model = "stub-model"

    def __init__(self, responses=None, error=None):
        self.responses = list(responses or [])
        self.error = error
        self.calls = []

    def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if self.error:
            raise self.error
        if self.responses:
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        return valid_response()


def valid_response(**changes):
    result = {"evidence_cue": "Evidence supports the finding.", "relevance": 4, "novelty": 3, "rigor_utility": 4, "section_id": None, "matched_focus_questions": [], "one_liner": "A useful result with evidence.", "archive_reason": None}
    result.update(changes)
    return result


class TriageWindowTest(unittest.TestCase):
    def test_paper_outline_abstract_real_newlines_and_token_caps(self):
        paper = "---\ntitle: excluded\n---\n## Abstract\nAbstract finding.\n## Method\nDetails.\n" + "opening words\n" * 5000
        window = build_triage_window(paper, kind="paper", max_input_tokens=1500)
        self.assertIn("## Abstract\nAbstract finding.", window)
        self.assertIn("## Method", window)
        self.assertNotIn("title: excluded", window)
        self.assertLessEqual(estimate_tokens(window), 1500)
        self.assertLessEqual(estimate_tokens(build_triage_window(paper, kind="paper", max_input_tokens=2500)), 2500)
        self.assertLessEqual(estimate_tokens(build_triage_window(paper, kind="paper", max_input_tokens=5)), 5)

    def test_transcript_sampling_and_visual_headings(self):
        evidence = "\n".join(f"segment-{i}" for i in range(120))
        window = build_triage_window(evidence, kind="transcript", visuals_headings=["## Visual section", "### Detail"], max_input_tokens=2500)
        for value in ("segment-0", "segment-39", "segment-50", "segment-69", "segment-100", "segment-119", "## Visual section", "### Detail"):
            self.assertIn(value, window)
        self.assertLessEqual(estimate_tokens(window), 2500)

    def test_long_transcript_preserves_head_middle_tail_and_visuals(self):
        evidence = "\n".join(f"segment-{i} " + "x" * 230 for i in range(120))
        window = build_triage_window(evidence, kind="transcript", visuals_headings=["## Key Architecture Slide"], max_input_tokens=1500)
        self.assertLessEqual(estimate_tokens(window), 1500)
        for marker in ("segment-0", "segment-50", "segment-119", "## Key Architecture Slide"):
            self.assertIn(marker, window)

    def test_article_and_earnings_cues_are_bounded(self):
        text = "## Overview\n" + "ordinary text\n" * 50 + "Revenue grew 18%\n" + "Cost was $3 billion\n" + "GAAP margin 22%\n" * 30
        for kind in ("article", "earnings_ir"):
            window = build_triage_window(text, kind=kind, max_input_tokens=2500)
            self.assertIn("## Overview", window)
            self.assertIn("18%", window)
            self.assertIn("$3 billion", window)
            self.assertLessEqual(estimate_tokens(window), 2500)


class TriageVaultTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault_path = self.root / "vault"
        init_vault(self.vault_path, attachments_dir=self.root / "attachments")
        self.vault = load_vault(self.vault_path)
        config = read_vault_config(self.vault)
        config.setdefault("models", {})["llm_local"] = {"endpoint": "https://api.example.test/v1", "model": "stub-model", "max_context_tokens": 4096}
        config["interests"] = {"topics": ["markets"], "focus_questions": ["What changed?"], "exclude_keywords": [], "skim_score_threshold": 3.0, "deep_score_threshold": 4.0}
        config["briefing"] = {"sections": [{"id": "markets", "keywords": ["revenue"]}]}
        save_vault_config(self.vault, config)
        self.source_file = self.root / "source.md"
        self.source_file.write_text("# Results\nRevenue grew 20% and demonstrates durable growth.\n", encoding="utf-8")
        self.import_source("source-a")

    def tearDown(self):
        self.tmp.cleanup()

    def import_source(self, sid, *, local_only=False, title="Research source"):
        return import_local_file(self.vault, self.source_file, kind="article", source_id=sid, title=title, language="en", public_safe=not local_only, local_only=local_only)

    def test_end_to_end_d2_metrics_index_and_evidence_immutability(self):
        client = StubClient([valid_response(matched_focus_questions=["What changed?", "What changed?", "unapproved"], section_id="bad", one_liner="x" * 100)])
        imported = self.import_source("fresh")
        evidence = self.vault_path / imported["evidence_path"]
        before = evidence.read_bytes()
        result = run_triage(self.vault, "fresh", client=client, matched_sub_ids=["sub-1"])
        path = self.vault_path / result["path"]
        report = json.loads(path.read_text())
        for key in ("contract_version", "source_version", "privacy_scope", "matched_sub_ids", "provenance"):
            self.assertIn(key, report)
        self.assertEqual(report["source_version"], imported["version"])
        self.assertEqual(report["matched_sub_ids"], ["sub-1"])
        self.assertIn("folio_version", report["provenance"])
        self.assertIn("prompt_version", report["provenance"])
        self.assertIn("generated_at", report["provenance"])
        self.assertEqual(report["matched_focus_questions"], ["What changed?"])
        self.assertEqual(report["section_id"], "markets")
        self.assertLessEqual(len(report["one_liner"]), 60)
        self.assertIn(f"{report['overall_score']:.1f}", (self.vault_path / "library/_index.md").read_text())
        self.assertEqual(evidence.read_bytes(), before)
        self.assertFalse(path.with_name("skim.md").exists())
        self.assertFalse(path.with_name("card.json").exists())
        metric_path = next(self.vault.metrics_dir.glob("*.jsonl"))
        metric = json.loads(metric_path.read_text().splitlines()[-1])
        for key in ("task", "slot", "provider", "model", "duration_ms", "chunks", "validation_passed", "retries", "is_local"):
            self.assertIn(key, metric)
        self.assertEqual(metric["task"], "triage")
        self.assertNotIn("source_id", metric)

    def test_exclude_title_and_body_window_short_circuit(self):
        config = read_vault_config(self.vault)
        config["interests"]["exclude_keywords"] = ["blacklisted"]
        save_vault_config(self.vault, config)
        for sid, title, body in (("title-block", "Blacklisted source", "ordinary"), ("body-block", "Ordinary", "Blacklisted finding in body")):
            self.source_file.write_text(body, encoding="utf-8")
            self.import_source(sid, title=title)
            client = StubClient()
            result = run_triage(self.vault, sid, client=client)
            self.assertEqual(client.calls, [])
            self.assertEqual(result["decision"], "skip")
            self.assertEqual(result["overall_score"], 1.0)
            self.assertEqual(result["triage"]["provenance"]["model_id"], "deterministic_filter")

    def test_invalid_response_retries_and_persistent_failure_writes_nothing(self):
        invalid = valid_response(relevance=True)
        fixed = valid_response()
        client = StubClient([invalid, fixed])
        result = run_triage(self.vault, "source-a", client=client, force=True)
        self.assertFalse(result["reused"])
        self.assertEqual(len(client.calls), 2)
        self.assertIn("validation errors", client.calls[1][0][0]["content"])
        self.import_source("bad-output")
        bad = StubClient([valid_response(relevance=8), valid_response(one_liner=" "), valid_response(relevance=False)])
        with self.assertRaises(WikiError) as caught:
            run_triage(self.vault, "bad-output", client=bad)
        self.assertEqual(caught.exception.error_code, ErrorCode.MODEL_FAILED)
        version = json.loads((self.vault.source_registry_dir / "bad-output.json").read_text())["current_version"]
        self.assertFalse((self.vault.library_dir / "bad-output" / version / "triage.json").exists())
        self.assertEqual(len(bad.calls), 3)

    def test_idempotence_staleness_and_force(self):
        client = StubClient()
        run_triage(self.vault, "source-a", client=client)
        self.assertEqual(len(client.calls), 1)
        again = run_triage(self.vault, "source-a", client=client)
        self.assertTrue(again["reused"])
        self.assertEqual(len(client.calls), 1)
        config = read_vault_config(self.vault)
        config["interests"]["topics"] = ["changed"]
        save_vault_config(self.vault, config)
        stale = run_triage(self.vault, "source-a", client=client)
        self.assertTrue(stale["interests_stale"])
        run_triage(self.vault, "source-a", client=client, force=True)
        self.assertEqual(len(client.calls), 2)

    def test_local_only_privacy_blocks_single_and_rerank(self):
        self.import_source("private-source", local_only=True)
        cloud = StubClient()
        with self.assertRaises(WikiError) as caught:
            run_triage(self.vault, "private-source", client=cloud)
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        tied = [{"source_id": f"s{i}", "title": "T", "one_liner": "L", "overall_score": 5.0, "scores": {"relevance": 5, "novelty": 5, "rigor_utility": 5}, "privacy_scope": "local_only" if i == 0 else "public"} for i in range(6)]
        with self.assertRaises(WikiError) as caught:
            rerank_triage_ties(self.vault, tied, client=cloud)
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)

    def test_cli_single_batch_human_and_version_rejection(self):
        self.import_source("source-b")
        mocked = {"ok": True, "reused": False, "source_id": "source-a", "title": "source", "version": "v", "privacy_scope": "public", "path": "library/triage.json", "overall_score": 4.2, "scores": {"relevance": 4, "novelty": 4, "rigor_utility": 5}, "decision": "recommend_deep", "matched_focus_questions": [], "one_liner": "Good result"}
        batch = {"ok": True, "count": 2, "results": [mocked, {**mocked, "source_id": "source-b"}], "rerank": {"applied": False}}
        with patch("knowledge_wiki.triage.run_triage", return_value=mocked), patch("knowledge_wiki.triage.run_triage_batch", return_value=batch):
            for args in (["triage", "source-a", "--vault", str(self.vault_path)], ["triage", "source-a", "--human", "--vault", str(self.vault_path)], ["triage", "source-a", "source-b", "--vault", str(self.vault_path)], ["triage", "source-a", "source-b", "--human", "--vault", str(self.vault_path)]):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(main(args), 0)
                    self.assertTrue(out.getvalue().strip())
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertNotEqual(main(["triage", "source-a", "source-b", "--version", "x", "--vault", str(self.vault_path)]), 0)
            self.assertIn("INVALID_INPUT", out.getvalue())


class TriagePureAndRerankTest(unittest.TestCase):
    def test_scores_sections_fingerprint_and_focus_contract(self):
        self.assertEqual(compute_overall_score(5, 3, 4), 4.1)
        self.assertEqual(compute_triage_decision(4.1, skim_threshold=3, deep_threshold=4), "recommend_deep")
        self.assertEqual(compute_triage_decision(3.2, skim_threshold=3, deep_threshold=4), "skim_only")
        self.assertEqual(compute_triage_decision(2, skim_threshold=3, deep_threshold=4), "skip")
        sections = [{"id": "markets", "keywords": ["revenue", "growth"]}]
        self.assertEqual(_resolve_section_id("unknown", sections, "revenue grew"), "markets")
        self.assertEqual(_resolve_section_id("markets", sections, ""), "markets")
        self.assertEqual(len(interests_fingerprint({}, sections)), 16)

    def test_rerank_noop_under_six_and_reconciles_duplicates_missing_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            init_vault(Path(tmp) / "vault")
            vault = load_vault(Path(tmp) / "vault")
            items = [{"source_id": f"s{i}", "title": "T" * 100, "one_liner": "L" * 100, "overall_score": 4.8, "scores": {"relevance": 5, "novelty": 5, "rigor_utility": 5}, "privacy_scope": "public"} for i in range(6)]
            client = StubClient([{"ranking_rationale": "Evidence order", "ranked_source_ids": ["s5", "s5", "unknown"]}])
            noop = rerank_triage_ties(vault, items[:5], client=client)
            self.assertFalse(noop["applied"])
            self.assertEqual(client.calls, [])
            ranked = rerank_triage_ties(vault, items, client=client)
            self.assertEqual(ranked["ranked_source_ids"], ["s5", "s0", "s1", "s2", "s3", "s4"])
            payload = client.calls[0][0][1]["content"]
            self.assertLess(estimate_tokens(payload), 800)
            fallback = rerank_triage_ties(vault, items, client=StubClient(error=RuntimeError("model failed")))
            self.assertTrue(fallback["fallback"])

            unconfigured_path = Path(tmp) / "unconfigured"
            init_vault(unconfigured_path)
            unconfigured = load_vault(unconfigured_path)
            no_model = rerank_triage_ties(unconfigured, items, client=None)
            self.assertTrue(no_model["applied"])
            self.assertTrue(no_model["fallback"])
            self.assertEqual(no_model["ranked_source_ids"], [f"s{i}" for i in range(6)])
            private = [{**item, "privacy_scope": "local_only" if i == 0 else "public"} for i, item in enumerate(items)]
            with self.assertRaises(WikiError) as caught:
                rerank_triage_ties(unconfigured, private, client=StubClient())
            self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)


if __name__ == "__main__":
    unittest.main()
