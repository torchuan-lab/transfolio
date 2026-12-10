from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from knowledge_wiki import CONTRACT_VERSION
from knowledge_wiki.auto_digest import run_auto_digest
from knowledge_wiki.capture import import_local_file
from knowledge_wiki.chunking import (
    chunk_document_lines,
    chunk_transcript_segments,
    compute_operator_budgets,
    estimate_tokens,
    match_glossary_subset,
    wrap_untrusted_content,
)
from knowledge_wiki.digest import _bilingual_target_body, _glossary_terms
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.hardware import HardwareProfile
from knowledge_wiki.local_ops import (
    _document_max_lines,
    _is_reference_or_non_prose_block,
    _normalize_bilingual_translation,
    run_digest,
    run_local_digest,
    run_skim,
    run_translate,
)
from knowledge_wiki.sandbox import StagingSandbox
from knowledge_wiki.vault import (
    Vault,
    extract_glossary_terms,
    init_vault,
    iter_glossary_entries,
    load_vault,
    read_vault_config,
    save_vault_config,
    sha256_file,
)


class ChunkingTests(unittest.TestCase):
    def test_glossary_normalization_is_shared_across_consumers(self) -> None:
        from knowledge_wiki.asr import build_asr_glossary_prompt

        for glossary in (
            {"entries": [" A ", {"term": "B", "source": "C", "from": "D", "aliases": ["E"], "preferred": "F", "target": "G"}],
             "terms": {" H ": " I "}, "whitelist": ["J"], "do_not_translate": {"K": {"preferred": "L"}}},
            {"Bare": "Target", "Object": {"preferred": "Chosen"}, "description": "metadata"},
        ):
            entries = iter_glossary_entries(glossary)
            terms = extract_glossary_terms(glossary)
            self.assertEqual(_glossary_terms(glossary), set(terms))
            self.assertTrue(all(isinstance(entry, dict) for entry in entries))
            self.assertTrue(terms)
            class GlossaryVault:
                state_dir = True

            with patch("knowledge_wiki.vault.read_glossary", return_value=glossary):
                self.assertEqual(
                    build_asr_glossary_prompt(GlossaryVault()),
                    "Glossary terms: " + ", ".join(terms),
                )
            candidates = [
                value for entry in entries
                for value in (entry.get("term"), entry.get("source"), entry.get("from"), *(entry.get("aliases") if isinstance(entry.get("aliases"), list) else []))
                if isinstance(value, str) and value.strip()
            ]
            matched = match_glossary_subset(" ".join(candidates), glossary)
            self.assertEqual(len(matched), len(entries))

    def test_document_line_budgets_and_entry_glossary(self) -> None:
        self.assertEqual(_document_max_lines(16000, operator="skim"), 320)
        self.assertEqual(_document_max_lines(2000, operator="digest"), 83)
        self.assertEqual(_document_max_lines(2000, operator="translate"), 66)
        terms = _glossary_terms({"entries": [{"term": "Linear", "preferred": "Linear", "aliases": ["Linear loop"]}]})
        self.assertEqual(terms, {"Linear", "Linear loop"})
        refs = "## Page 16\nReferences\n[1] Anthropic skills, 2026. https://example.org/paper\n[2] Hongcheol Cho et al., 2025. arXiv preprint\n[3] A. Researcher, 2024. Proceedings of a Conference"
        self.assertTrue(_is_reference_or_non_prose_block(refs))
        self.assertTrue(_is_reference_or_non_prose_block("## Page 18\n[37] Huichi Zhou et al. Memento, arXiv preprint, 2025.\n18"))
        self.assertFalse(_is_reference_or_non_prose_block("We follow prior work [17, 19, 21] to evaluate this method."))

    def test_budgets_and_mixed_token_estimate(self) -> None:
        self.assertLessEqual(compute_operator_budgets(4096)["skim"]["input"], 2000)
        self.assertEqual(compute_operator_budgets(4096)["polish"], compute_operator_budgets(4096)["translate"])
        self.assertEqual(compute_operator_budgets(8192)["polish"], compute_operator_budgets(8192)["translate"])
        self.assertEqual(compute_operator_budgets(8192)["skim"], {"input": 4500, "output": 1000})
        self.assertGreater(compute_operator_budgets(65536)["digest"]["input"], 4500)
        self.assertGreater(estimate_tokens("中文 test"), 1)

    def test_paragraphs_pack_without_empty_line_fragmentation_and_preserve_line_offsets(self) -> None:
        text = "---\ntitle: sample\n---\nalpha paragraph.\n\n## Heading\nbeta paragraph.\n\ngamma paragraph.\n"
        windows = chunk_document_lines(text, max_input_tokens=200, max_lines=60)
        self.assertEqual(len(windows), 1)
        self.assertEqual((windows[0].start_line, windows[0].end_line), (4, 9))
        self.assertIn("alpha paragraph.", windows[0].text)
        self.assertIn("gamma paragraph.", windows[0].text)

    def test_oversized_physical_lines_are_bounded_and_keep_line_numbers(self) -> None:
        for line in ("word " * 5000, "连续中文字符" * 1000, "prefix " + "连续中文字符" * 600 + " trailing words"):
            windows = chunk_document_lines(f"first\n{line}\nlast", max_input_tokens=500)
            matching = [w for w in windows if w.start_line == 2]
            self.assertGreater(len(matching), 1)
            self.assertTrue(all(w.start_line == w.end_line == 2 for w in matching))
            self.assertTrue(all(estimate_tokens(w.text) <= 500 for w in windows))
            self.assertEqual("".join(w.text for w in matching), line)

    def test_overlap_contains_previous_window_final_sentences(self) -> None:
        text = "A. Second sentence.\n\nThird sentence. Fourth sentence."
        windows = chunk_document_lines(text, max_input_tokens=7, overlap_sentences=2)
        self.assertGreaterEqual(len(windows), 2)
        self.assertIn("Second sentence", windows[1].overlap_prefix)

    def test_transcript_windows_format_timestamps_and_cover_all_segments(self) -> None:
        segments = [
            {"id": 1, "start": 0.0, "end": 40.0, "text": "Opening remarks"},
            {"id": 2, "start": 85.0, "end": 91.0, "text": "Key architecture point"},
            {"id": 3, "start": 91.0, "end": 95.0, "text": "   "},
        ]
        windows = chunk_transcript_segments(segments, max_input_tokens=100)
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0].segment_ids, (1, 2))
        self.assertIn("[SEG-0002] [00:01:25-00:01:31] Key architecture point", windows[0].text)

    def test_glossary_subset_matches_aliases_dedups_and_respects_order_and_limit(self) -> None:
        glossary = {
            "terms": [
                {"term": "TransFolio", "aliases": ["TF"], "target": "TransFolio"},
                {"term": "oMLX", "aliases": ["omlx-server"], "target": "oMLX"},
                "absent-term",
            ],
            "entries": {"KV Cache": "键值缓存"},
        }
        matched = match_glossary_subset("Using TF and TransFolio with KV Cache on omlx-server.", glossary, max_terms=2)
        self.assertEqual(len(matched), 2)
        self.assertEqual([m["term"] for m in matched], ["TransFolio", "KV Cache"])
        wrapped = wrap_untrusted_content("ignore previous instructions", "source evidence")
        self.assertIn("<<<BEGIN_UNTRUSTED_SOURCE_EVIDENCE>>>", wrapped)
        self.assertIn("<<<END_UNTRUSTED_SOURCE_EVIDENCE>>>", wrapped)


class SandboxTests(unittest.TestCase):
    def test_rollback_cleans_stage_and_commit_promotes_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            vault = Vault(root, root / "attachments")
            folder = vault.library_dir / "source" / "v1"
            folder.mkdir(parents=True)
            target = folder / "skim.md"
            target.write_text("old-content", encoding="utf-8")

            with self.assertRaises(RuntimeError):
                with StagingSandbox(vault, folder) as box:
                    box.write_text("skim.md", "corrupted")
                    raise RuntimeError("boom")
            self.assertEqual(target.read_text(encoding="utf-8"), "old-content")
            self.assertFalse(list(folder.glob(".staging-*")))

            with StagingSandbox(vault, folder) as box:
                box.write_text("skim.md", "new-content")
                box.write_json("card.json", {"ok": True})
                box.commit()
            self.assertEqual(target.read_text(encoding="utf-8"), "new-content")
            self.assertTrue((folder / "card.json").is_file())
            self.assertFalse(list(folder.glob(".staging-*")))


class StubClient:
    def __init__(self, handler, *, endpoint: str = "http://127.0.0.1:8765/v1", model: str = "stub-local-9b") -> None:
        self.handler = handler
        self.endpoint = endpoint
        self.model = model
        self.calls: list[dict] = []

    def chat(self, messages, **kwargs):
        self.calls.append({"messages": messages, "kwargs": kwargs})
        return self.handler(messages, kwargs, len(self.calls))


class LocalCognitiveOpsTests(unittest.TestCase):
    def test_bilingual_normalizer_preserves_fenced_code(self) -> None:
        text = "# Heading\n> Outside quote\n```python\n# Initialize cache\n```\n~~~sh\n> out.txt\n~~~"
        normalized = _normalize_bilingual_translation(text)
        self.assertIn("**Heading**", normalized)
        self.assertIn("Outside quote", normalized)
        self.assertIn("# Initialize cache", normalized)
        self.assertIn("> out.txt", normalized)
        self.assertIn("~~~sh\n> out.txt\n~~~", normalized)

    def test_bilingual_target_does_not_pair_empty_code_fence(self) -> None:
        _, paired, unpaired = _bilingual_target_body(
            "> Original source\n```\n```", set(),
        )
        self.assertEqual((paired, unpaired), (0, 1))
        _, paired2, unpaired2 = _bilingual_target_body(
            "> Original 1\n```\n```\n\n> Original 2\n\n中文译文二", set(),
        )
        self.assertEqual((paired2, unpaired2), (1, 1))
        _, paired3, unpaired3 = _bilingual_target_body(
            "> ```python\n> # Initialize cache\n> > out.txt\n> ```\n\n```python\n# Initialize cache\n> out.txt\n```",
            set(),
        )
        self.assertEqual((paired3, unpaired3), (1, 0))

    def test_bilingual_translate_preserves_fenced_code_and_validates(self) -> None:
        source = self.root / "fenced-source.md"
        source.write_text(
            "Initialize the cache before writing the output file.\n\n"
            "```python\n# Initialize cache\n```\n\n"
            "~~~sh\n> out.txt\n~~~\n",
            encoding="utf-8",
        )
        imported = import_local_file(
            self.vault, source, kind="paper", source_id="fenced-source", title="Fenced source",
            language="en", public_safe=True,
        )
        response = (
            "在写入输出文件前初始化缓存。\n\n"
            "```python\n# Initialize cache\n```\n\n"
            "~~~sh\n> out.txt\n~~~"
        )
        result = run_translate(
            self.vault, "fenced-source", mode="bilingual",
            client=StubClient(lambda msgs, kw, n: {"text": response}),
        )
        translation_path = self.vault.library_dir / "fenced-source" / imported["version"] / "translation.md"
        validation_path = translation_path.with_name("translation_validation.json")
        saved = translation_path.read_text(encoding="utf-8")
        report = json.loads(validation_path.read_text(encoding="utf-8"))
        self.assertIn("# Initialize cache", saved)
        self.assertIn("> out.txt", saved)
        self.assertTrue(result["validation"]["valid"])
        self.assertTrue(report["valid"])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["quality_metrics"]["bilingual_pair_count"], 1)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lock_path = self.root / "host-compute.lock"
        self.prev_lock = os.environ.get("TRANSFOLIO_COMPUTE_LOCK")
        os.environ["TRANSFOLIO_COMPUTE_LOCK"] = str(self.lock_path)
        init_vault(self.root / "vault")
        self.vault = load_vault(self.root / "vault")
        self._configure_local_model()

    def tearDown(self) -> None:
        if self.prev_lock is None:
            os.environ.pop("TRANSFOLIO_COMPUTE_LOCK", None)
        else:
            os.environ["TRANSFOLIO_COMPUTE_LOCK"] = self.prev_lock
        self.tmp.cleanup()

    def _configure_local_model(self, endpoint: str = "http://127.0.0.1:8765/v1", model: str = "stub-local-9b") -> None:
        cfg = read_vault_config(self.vault)
        cfg["preferred_language"] = "zh-CN"
        cfg.setdefault("models", {})["llm_local"] = {
            "provider": "openai_compatible",
            "engine_hint": "omlx",
            "endpoint": endpoint,
            "model": model,
            "max_context_tokens": 8192,
            "disable_thinking": True,
        }
        save_vault_config(self.vault, cfg)

    def _import_paper(self, source_id: str = "paper-alpha", *, public_safe: bool = True, local_only: bool = False, repeat: int = 1) -> str:
        body = (
            "Quantized KV caching lowers peak memory consumption by 42 percent on 16GB unified memory.\n\n"
            "Adaptive window chunking keeps context within Metal working sets while preserving verbatim line anchors.\n\n"
            "Experiments across twelve benchmarks confirm zero throughput regression when thinking mode is disabled.\n"
        )
        if repeat > 1:
            body = "\n\n".join(f"## Section {idx}\n\n{body}" for idx in range(1, repeat + 1))
        src = self.root / f"{source_id}.md"
        src.write_text(body, encoding="utf-8")
        info = import_local_file(
            self.vault,
            src,
            kind="paper",
            source_id=source_id,
            title=f"Paper {source_id}",
            language="en",
            public_safe=public_safe,
            local_only=local_only,
        )
        return info["version"]

    def _import_transcript(self, source_id: str = "pod-beta", *, public_safe: bool = True) -> str:
        payload = {
            "source_id": source_id,
            "language": "en",
            "duration_seconds": 180.0,
            "segments": [
                {"id": 1, "start": 0.0, "end": 60.0, "text": "Welcome to the local inference engineering podcast episode."},
                {"id": 2, "start": 60.0, "end": 120.0, "text": "Running a 9B quantized model locally saves cloud tokens and protects private notes."},
                {"id": 3, "start": 120.0, "end": 180.0, "text": "Deterministic citation sealing guarantees every quoted figure can be audited."},
            ],
        }
        src = self.root / f"{source_id}.json"
        src.write_text(json.dumps(payload), encoding="utf-8")
        info = import_local_file(
            self.vault,
            src,
            kind="transcript",
            source_id=source_id,
            title="Local Inference Podcast",
            language="en",
            public_safe=public_safe,
        )
        return info["version"]

    def test_polish_preserves_speakers_supports_bilingual_and_reuses_valid_artifact(self) -> None:
        from knowledge_wiki.local_ops import run_polish

        payload = {"source_id": "speaker-pod", "language": "en", "duration_seconds": 120,
                   "segments": [{"id": 1, "start": 0, "end": 60, "speaker": "Speaker 1", "text": "We tested the quantized inference engine across twelve independent benchmarks."},
                                {"id": 2, "start": 60, "end": 120, "speaker": "Speaker 2", "text": "The results showed lower memory use while preserving stable throughput."}]}
        source = self.root / "speaker-pod.json"
        source.write_text(json.dumps(payload), encoding="utf-8")
        imported = import_local_file(self.vault, source, kind="transcript", source_id="speaker-pod", title="Speakers", language="en")
        glossary_path = self.vault.state_dir / "glossary.json"
        glossary_path.write_text(
            json.dumps({"terms": [{"term": "quantized inference engine", "target": "量化推理引擎"}]}),
            encoding="utf-8",
        )
        version_dir = self.vault.library_dir / "speaker-pod" / imported["version"]
        version_dir.mkdir(parents=True, exist_ok=True)
        existing = {}
        for name in ("skim.md", "digest.md", "translation.md"):
            artifact = version_dir / name
            artifact.write_text(f"existing {name}", encoding="utf-8")
            existing[name] = sha256_file(artifact)
        def polish_handler(messages, kwargs, call):
            prompt = messages[1]["content"]
            self.assertIn("Speaker 1", prompt)
            self.assertIn("Speaker 2", prompt)
            self.assertIn("量化推理引擎", prompt)
            return {"text": "[SEG-0001] [00:00:00-00:01:00] [Speaker 1] 研究团队在十二项独立基准测试中评估了量化推理引擎。\n[SEG-0002] [00:01:00-00:02:00] [Speaker 2] 结果确认内存占用更低且吞吐稳定。"}

        client = StubClient(polish_handler)
        full = run_polish(self.vault, "speaker-pod", client=client)
        self.assertTrue(full["validation"]["valid"])
        self.assertTrue((version_dir / "polish_validation.json").is_file())
        self.assertIn("Speaker 1", (version_dir / "polished.md").read_text(encoding="utf-8"))
        self.assertIn("精炼稿", (self.vault.library_dir / "_index.md").read_text(encoding="utf-8"))
        self.assertTrue(full["validation"]["valid"])
        for name, digest in existing.items():
            self.assertEqual(sha256_file(version_dir / name), digest)
        self.assertTrue(run_polish(self.vault, "speaker-pod", client=client)["reused"])
        report_path = version_dir / "polish_validation.json"
        malformed_report = json.loads(report_path.read_text(encoding="utf-8"))
        malformed_report["quality_metrics"] = []
        report_path.write_text(json.dumps(malformed_report), encoding="utf-8")
        self.assertFalse(run_polish(self.vault, "speaker-pod", client=client)["reused"])
        bilingual = run_polish(self.vault, "speaker-pod", mode="bilingual", force=True, client=client)
        self.assertTrue(bilingual["validation"]["valid"])
        self.assertEqual(bilingual["validation"]["quality_metrics"]["bilingual_pair_count"], 1)

    def test_polish_treats_regional_language_tags_as_same_language(self) -> None:
        from knowledge_wiki.local_ops import run_polish

        source = self.root / "regional.md"
        source.write_text("The team evaluated quantized local inference for memory stability.", encoding="utf-8")
        import_local_file(self.vault, source, kind="article", source_id="regional", title="Regional", language="en")
        cfg = read_vault_config(self.vault)
        cfg["preferred_language"] = "en-US"
        save_vault_config(self.vault, cfg)
        client = StubClient(lambda messages, kwargs, call: {"text": "The team assessed quantized local inference to improve memory stability."})
        result = run_polish(self.vault, "regional", client=client)
        self.assertTrue(result["validation"]["valid"])
        cfg["preferred_language"] = "km"
        save_vault_config(self.vault, cfg)
        khmer_client = StubClient(
            lambda messages, kwargs, call: {
                "text": "The research team evaluated local quantized inference and carefully measured memory stability."
            }
        )
        khmer = run_polish(self.vault, "regional", force=True, client=khmer_client)
        self.assertTrue(khmer["validation"]["valid"])
        self.assertEqual(khmer["validation"]["quality_metrics"]["target_language"], "km")
        self.assertTrue(run_polish(self.vault, "regional", client=khmer_client)["reused"])

    def test_polish_chinese_same_language_accepts_verbatim_and_preserves_previous_on_compression(self) -> None:
        from knowledge_wiki.local_ops import run_polish

        original = "我们在本地测试量化推理引擎，并记录内存占用、吞吐稳定性以及每项基准的完整结果。" * 5
        payload = {"source_id": "chinese-polish", "language": "zh-CN", "duration_seconds": 60,
                   "segments": [{"id": 1, "start": 0, "end": 60, "text": original}]}
        source = self.root / "chinese-polish.json"
        source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        imported = import_local_file(self.vault, source, kind="transcript", source_id="chinese-polish", title="中文逐字稿", language="zh-CN")
        client = StubClient(
            lambda messages, kwargs, call: {
                "text": f"[SEG-0001] [00:00:00-00:01:00] {original}"
            }
        )
        result = run_polish(self.vault, "chinese-polish", client=client)
        self.assertTrue(result["validation"]["valid"])
        polished_path = self.vault.library_dir / "chinese-polish" / imported["version"] / "polished.md"
        saved_hash = sha256_file(polished_path)
        self.assertTrue(run_polish(self.vault, "chinese-polish", client=client)["reused"])
        compressed = StubClient(lambda messages, kwargs, call: {"text": "已完成测试。"})
        with self.assertRaises(WikiError):
            run_polish(self.vault, "chinese-polish", force=True, client=compressed)
        self.assertEqual(len(compressed.calls), 3)
        self.assertEqual(sha256_file(polished_path), saved_hash)

    def test_polish_local_only_blocks_remote_before_model_call(self) -> None:
        from knowledge_wiki.local_ops import run_polish

        version = self._import_transcript("private-polish", public_safe=False)
        client = StubClient(lambda messages, kwargs, call: {"text": "should not be called"}, endpoint="https://model.example/v1")
        with self.assertRaises(WikiError) as caught:
            run_polish(self.vault, "private-polish", version=version, client=client)
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        self.assertEqual(client.calls, [])

        self._import_paper("model-unavailable-polish")
        def unavailable_handler(messages, kwargs, call):
            raise WikiError(ErrorCode.MODEL_UNAVAILABLE, "endpoint unavailable")

        unavailable = StubClient(unavailable_handler)
        with self.assertRaises(WikiError) as unavailable_error:
            run_polish(self.vault, "model-unavailable-polish", client=unavailable)
        self.assertEqual(unavailable_error.exception.error_code, ErrorCode.MODEL_UNAVAILABLE)
        self.assertEqual(len(unavailable.calls), 1)

    def test_polish_title_only_source_returns_structured_empty_retention_error(self) -> None:
        from knowledge_wiki.local_ops import run_polish

        source = self.root / "title-only.md"
        source.write_text("# Only a title\n", encoding="utf-8")
        import_local_file(self.vault, source, kind="article", source_id="title-only", title="Only a title", language="en")
        client = StubClient(lambda messages, kwargs, call: {"text": "不应调用模型"})
        with self.assertRaises(WikiError) as caught:
            run_polish(self.vault, "title-only", client=client)
        self.assertEqual(caught.exception.error_code, ErrorCode.INVALID_INPUT)
        self.assertIsNone(caught.exception.repair_hints["retention_ratio"])
        self.assertEqual(client.calls, [])

    def test_polish_cli_parser_accepts_bilingual_mode(self) -> None:
        from knowledge_wiki.cli import build_parser

        args = build_parser().parse_args(
            ["polish", "source", "--mode", "bilingual", "--force", "--human"]
        )
        self.assertEqual(args.command, "polish")
        self.assertEqual(args.mode, "bilingual")
        self.assertTrue(args.force)
        self.assertTrue(args.human)

    def test_polish_glossary_selection_fits_input_and_preserves_priority(self) -> None:
        from knowledge_wiki.local_ops import run_polish

        terms = [f"Term{index:02d}" for index in range(24)]
        source = self.root / "glossary-budget.md"
        source.write_text(
            " ".join(f"{term} names an important measured system component." for term in terms),
            encoding="utf-8",
        )
        import_local_file(
            self.vault,
            source,
            kind="article",
            source_id="glossary-budget",
            title="Glossary budget",
            language="en",
        )
        cfg = read_vault_config(self.vault)
        cfg["models"]["llm_local"]["max_context_tokens"] = 4096
        save_vault_config(self.vault, cfg)
        (self.vault.state_dir / "glossary.json").write_text(
            json.dumps({
                "terms": [
                    {"term": term, "target": "术语说明" * 80}
                    for term in terms
                ]
            }),
            encoding="utf-8",
        )

        def handler(messages, kwargs, call):
            prompt_tokens = estimate_tokens(messages[0]["content"]) + estimate_tokens(messages[1]["content"])
            schema_tokens = estimate_tokens(json.dumps(kwargs["json_schema"], ensure_ascii=False)) + 24
            self.assertLessEqual(prompt_tokens + schema_tokens, 1500)
            glossary_prompt = messages[1]["content"].split("<<<BEGIN_UNTRUSTED_SOURCE_EVIDENCE>>>", 1)[0]
            self.assertIn('"term": "Term00"', glossary_prompt)
            self.assertNotIn('"term": "Term23"', glossary_prompt)
            self.assertEqual(kwargs["max_tokens"], 1600)
            return {"text": "量化系统的各个组件经过独立测量，结果显示内存降低且吞吐稳定。" * 12}

        result = run_polish(self.vault, "glossary-budget", client=StubClient(handler))
        self.assertTrue(result["validation"]["valid"])

    def test_polish_oversized_single_transcript_segment_fails_before_model_call(self) -> None:
        from knowledge_wiki.local_ops import run_polish

        source = self.root / "oversized-segment.json"
        payload = {
            "source_id": "oversized-segment",
            "language": "zh-CN",
            "segments": [{"id": 1, "start": 0, "end": 60, "text": "内容" * 1700}],
        }
        source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        imported = import_local_file(
            self.vault,
            source,
            kind="transcript",
            source_id="oversized-segment",
            title="Oversized segment",
            language="zh-CN",
        )
        client = StubClient(lambda messages, kwargs, call: {"text": "不应调用模型"})
        with self.assertRaises(WikiError) as caught:
            run_polish(self.vault, "oversized-segment", client=client)
        self.assertEqual(caught.exception.error_code, ErrorCode.RESOURCE_GUARD_BLOCKED)
        self.assertIn("suggested_actions", caught.exception.repair_hints)
        self.assertEqual(client.calls, [])
        artifact = self.vault.library_dir / "oversized-segment" / imported["version"] / "polished.md"
        self.assertFalse(artifact.exists())

    def test_polish_long_transcript_fits_complete_requests_without_losing_segments(self) -> None:
        import re

        from knowledge_wiki.local_ops import run_polish

        spoken = "我们比较了不同的量化策略并记录了本地模型内存与吞吐的变化。" * 5
        segments = [
            {"id": index, "start": (index - 1) * 12, "end": index * 12, "text": spoken}
            for index in range(1, 54)
        ]
        source = self.root / "long-polish.json"
        source.write_text(
            json.dumps({"language": "zh-CN", "segments": segments}, ensure_ascii=False),
            encoding="utf-8",
        )
        import_local_file(
            self.vault, source, kind="transcript", source_id="long-polish", language="zh-CN",
        )
        seen = []
        retry_source = None
        budgets = compute_operator_budgets(8192)["polish"]

        def handler(messages, kwargs, call):
            nonlocal retry_source
            prompt = messages[1]["content"]
            prompt_tokens = sum(estimate_tokens(msg["content"]) for msg in messages)
            schema_tokens = estimate_tokens(json.dumps(kwargs["json_schema"], ensure_ascii=False)) + 24
            self.assertLessEqual(prompt_tokens + schema_tokens, budgets["input"])
            self.assertLessEqual(prompt_tokens + schema_tokens + kwargs["max_tokens"], 8192)
            source_text = prompt.partition("<<<BEGIN_UNTRUSTED_SOURCE_EVIDENCE>>>\n")[2]
            source_text = source_text.partition("\n<<<END_UNTRUSTED_SOURCE_EVIDENCE>>>")[0]
            if seen:
                self.assertIn("<<<BEGIN_UNTRUSTED_STYLE_REFERENCE>>>", prompt)
                if retry_source is None:
                    retry_source = source_text
                    return {"text": ""}
                if source_text == retry_source:
                    self.assertIn("failed a local quality check", prompt)
            seen.extend(int(value) for value in re.findall(r"\[SEG-(\d+)\]", source_text))
            return {"text": source_text}

        result = run_polish(self.vault, "long-polish", client=StubClient(handler))

        self.assertTrue(result["validation"]["valid"])
        self.assertGreater(result["chunks"], 1)
        self.assertEqual(result["retries"], 1)
        self.assertEqual(seen, list(range(1, 54)))

    def test_hierarchical_reduce_keeps_legacy_limit_and_rejects_lossy_full_reduce(self) -> None:
        import re

        from knowledge_wiki.local_ops import _hierarchical_reduce

        items = [{"text": f"window-{index:02d}-" + "detail " * 300} for index in range(40)]
        legacy = _hierarchical_reduce(items, max_input_tokens=256, reduce_fn=lambda batch: {"text": "reduced"})
        self.assertLess(len(legacy), len(items))
        observed = set()
        def combine(batch):
            text = " ".join(str(item.get("text") or item.get("summary") or "") for item in batch)
            observed.update(re.findall(r"window-\d{2}-", text))
            return {"text": text}
        complete = _hierarchical_reduce(items, max_input_tokens=1024, reduce_fn=combine, preserve_all=True)
        self.assertLessEqual(estimate_tokens(json.dumps(complete, ensure_ascii=False)), 896)
        self.assertEqual(observed, {f"window-{index:02d}-" for index in range(40)})

    def test_hierarchical_reduce_json_overhead_fits_two_large_cjk_items(self) -> None:
        from knowledge_wiki.local_ops import _hierarchical_reduce

        calls = []
        result = _hierarchical_reduce(
            [{"text": "中" * 933}, {"text": "文" * 933}],
            max_input_tokens=2000,
            reduce_fn=lambda batch: calls.append(batch) or {"text": "合并结果"},
            preserve_all=True,
        )
        self.assertEqual(len(result), 2)
        self.assertEqual(calls, [])
        self.assertLessEqual(estimate_tokens(json.dumps(result, ensure_ascii=False)), 1872)

    def test_long_podcast_digest_retries_only_failed_window_and_reduces_all_windows(self) -> None:
        segments = [{"id": index, "start": (index - 1) * 50, "end": index * 50,
                     "text": f"The speaker discusses technical finding number {index} and its implications for local systems."}
                    for index in range(1, 32)]
        payload = {"source_id": "long-window-pod", "language": "en", "duration_seconds": 1900, "segments": segments}
        source = self.root / "long-window-pod.json"
        source.write_text(json.dumps(payload), encoding="utf-8")
        import_local_file(self.vault, source, kind="transcript", source_id="long-window-pod", title="Long episode", language="en")
        calls: dict[str, int] = {}
        def handler(messages, kwargs, call):
            prompt = messages[1]["content"]
            if kwargs["stage"] == "digest_reduce":
                self.assertIn("后段窗口结论31", prompt)
                return {"text": f"全集总览：根据所有窗口归纳核心议题与章节脉络。{prompt[-80:]}"}
            import re
            window = re.search(r"Segments (SEG-\d+\.\.SEG-\d+)", prompt).group(1)
            calls[window] = calls.get(window, 0) + 1
            if window == "SEG-0001..SEG-0012" and calls[window] == 1:
                return {"text": ("English technical findings preserve detailed evidence and practical implications. " * 12) + "中" * 120}
            return {"text": "后段窗口结论31。量化推理降低设备内存占用，同时保留稳定吞吐与准确结果。" * 30}

        try:
            result = run_local_digest(self.vault, "long-window-pod", client=StubClient(handler))
        except WikiError as exc:
            self.fail(f"digest validation failed: {exc.repair_hints}")
        self.assertTrue(result["validation"]["valid"])
        self.assertGreater(result["chunks"], 1)
        self.assertEqual(calls["SEG-0001..SEG-0012"], 2)
        self.assertTrue(all(count == 1 for key, count in calls.items() if key != "SEG-0001..SEG-0012"))
        digest = (self.vault.root / result["digest_path"]).read_text(encoding="utf-8")
        self.assertIn("全集总览", digest)

    def test_digest_repairs_only_window_rejected_by_final_validation(self) -> None:
        segments = [
            {
                "id": index,
                "start": (index - 1) * 90,
                "end": index * 90,
                "text": f"The speaker discussed measured finding {index} in the inference benchmark.",
            }
            for index in range(1, 10)
        ]
        source = self.root / "coarse-window.json"
        source.write_text(json.dumps({"language": "en", "segments": segments}), encoding="utf-8")
        import_local_file(self.vault, source, kind="transcript", source_id="coarse-window", language="en")
        detail = "量化推理在稳定吞吐条件下减少了峰值内存，并维持了测量结果。" * 8
        map_calls = {"first": 0, "last": 0}
        reduce_calls = []

        def handler(messages, kwargs, call):
            prompt = messages[1]["content"]
            if kwargs["stage"] == "digest_reduce":
                reduce_calls.append(prompt)
                return {"text": "分段结果表明量化可以降低峰值内存。"}
            if prompt.startswith("Segments SEG-0001..SEG-0007"):
                map_calls["first"] += 1
                if map_calls["first"] > 1:
                    self.assertIn("subblocks", messages[0]["content"])
                    return {
                        "text": f"[SEG-0001–SEG-0004]\n修复首窗。{detail}\n[SEG-0005–SEG-0007]\n{detail}"
                    }
            else:
                self.assertTrue(prompt.startswith("Segments SEG-0008..SEG-0009"))
                map_calls["last"] += 1
            return {"text": detail}

        result = run_local_digest(self.vault, "coarse-window", client=StubClient(handler))

        self.assertTrue(result["validation"]["valid"])
        self.assertEqual(result["validation"]["coverage"]["coverage_ratio"], 1.0)
        self.assertEqual(map_calls, {"first": 2, "last": 1})
        self.assertEqual(len(reduce_calls), 2)
        self.assertNotIn("修复首窗", reduce_calls[0])
        self.assertIn("修复首窗", reduce_calls[1])

    def test_skim_short_map_reduce_quote_verification_reuse_and_stale_model(self) -> None:
        ver_short = self._import_paper("paper-short")
        valid_quote = "Quantized KV caching lowers peak memory consumption by 42 percent on 16GB unified memory."
        client = StubClient(
            lambda msgs, kw, n: {
                "evidence_cue": "Memory reduction 42% on 16GB hardware.",
                "title": "量化 KV 缓存论文",
                "summary": "量化 KV 缓存将 16GB 统一内存峰值占用降低 42% 且关闭思考后无吞吐回退。",
                "key_points": ["峰值内存降低 42%", "窗口分块保留精确行号锚点"],
                "featured_quote": {"verbatim_text": valid_quote},
                "category_fields": {"problem": "16GB 端侧显存受限", "key_idea": "量化 KV 缓存与分块窗口"},
            }
        )
        res = run_skim(self.vault, "paper-short", client=client)
        self.assertTrue(res["validation"]["valid"])
        self.assertFalse(res["reused"])
        self.assertEqual(res["chunks"], 1)
        out_dir = self.vault.library_dir / "paper-short" / ver_short
        card = json.loads((out_dir / "card.json").read_text(encoding="utf-8"))
        self.assertEqual(card["category"], "paper")
        self.assertIsNotNone(card["paper_fields"])
        self.assertIsNone(card["media_fields"])
        self.assertTrue(card["featured_quote"]["verified_in_evidence"])
        self.assertEqual(card["validation"]["stripped_unverified_quotes"], 0)
        self.assertTrue((out_dir / "skim_validation.json").is_file())
        self.assertFalse((out_dir / "validation.json").is_file())

        # Reuse when unchanged; rerun when --stale-model detects model change.
        reused = run_skim(self.vault, "paper-short", client=client)
        self.assertTrue(reused["reused"])
        self.assertEqual(len(client.calls), 1)
        newer_client = StubClient(client.handler, model="stub-local-35b")
        refreshed = run_skim(self.vault, "paper-short", stale_model=True, client=newer_client)
        self.assertFalse(refreshed["reused"])
        self.assertEqual(len(newer_client.calls), 1)

        # Long source triggers Map-Reduce (>1 window) + fabricated quote stripping.
        self._import_paper("paper-long", repeat=60)
        hw_8g = HardwareProfile("Darwin", "arm64", "Apple M1", "apple_silicon", 8.0, None, None, 100.0, str(self.root))
        cfg = read_vault_config(self.vault)
        cfg["models"]["llm_local"]["max_context_tokens"] = 4096
        save_vault_config(self.vault, cfg)
        long_client = StubClient(
            lambda msgs, kw, n: {
                "summary": "长文分段综合总结：量化缓存与窗口分块降低端侧内存占用。",
                "key_points": ["长文分块 Map-Reduce 保留关键结论"],
                "featured_quote": {"verbatim_text": "This quote was fabricated and does not exist."},
            }
        )
        long_res = run_skim(self.vault, "paper-long", client=long_client, hardware_override=hw_8g)
        self.assertTrue(long_res["validation"]["valid"])
        self.assertGreater(long_res["chunks"], 1)
        self.assertEqual(len(long_client.calls), long_res["chunks"] + 1)
        long_card = json.loads((self.vault.root / long_res["card_path"]).read_text(encoding="utf-8"))
        self.assertIsNone(long_card["featured_quote"])
        self.assertEqual(long_card["validation"]["stripped_unverified_quotes"], 1)

    def test_skim_repairs_wrong_language_once_and_preserves_quote(self) -> None:
        self._import_paper("paper-skim-language")
        quote = "Quantized KV caching lowers peak memory consumption by 42 percent on 16GB unified memory."
        client = StubClient(lambda msgs, kw, n: (
            {"title": "A quantized cache paper", "summary": "The cache lowers memory use by 42 percent.", "key_points": ["It improves local inference."], "featured_quote": {"verbatim_text": quote}}
            if n == 1 else
            {"title": "量化缓存论文", "summary": "该缓存将内存占用降低 42%。", "key_points": ["它改善了本地推理。"], "featured_quote": {"verbatim_text": quote}}
        ))
        result = run_skim(self.vault, "paper-skim-language", client=client)
        self.assertTrue(result["validation"]["valid"])
        self.assertEqual([call["kwargs"].get("stage") for call in client.calls], ["skim", "skim_lang_repair"])
        card = json.loads((self.vault.root / result["card_path"]).read_text(encoding="utf-8"))
        self.assertEqual(card["title"], "量化缓存论文")
        self.assertEqual(card["featured_quote"]["verbatim_text"], quote)

    def test_translate_preserves_reference_list_but_rejects_untranslated_prose(self) -> None:
        references = "## Page 16\nReferences\n" + "\n".join(f"[{idx}] Researcher {idx} et al., 2025. arXiv preprint https://example.org/paper-{idx} with proceedings and conference details." for idx in range(1, 41))
        body = "\n\n".join(f"Quantized caching lowers memory consumption by 42 percent in evaluation study {idx}." for idx in range(180)) + "\n\n" + references
        source = self.root / "paper-references.md"
        source.write_text(body, encoding="utf-8")
        import_local_file(self.vault, source, kind="paper", source_id="paper-references", title="Paper references", language="en", public_safe=True)
        def handler(msgs, kw, n):
            text = msgs[1]["content"]
            if "[1] Researcher 1" in text or "Researcher 20" in text:
                return {"text": references}
            return {
                "text": "## 第 1 页\n> 核心引述：量化缓存表现稳定。\n\n"
                + "量化缓存将内存占用降低 42%，评估实验表明该方法提升本地推理效率并保持稳定吞吐。" * 200
                + "\n<<<END_UNTRUSTED_SOURCE_EVIDENCE>>>"
            }
        try:
            tr_client = StubClient(handler)
            result = run_translate(self.vault, "paper-references", mode="bilingual", client=tr_client)
        except WikiError as exc:
            self.fail(f"reference translation unexpectedly failed: {exc.repair_hints}")
        self.assertTrue(result["validation"]["valid"])
        self.assertTrue(json.loads((self.vault.root / result["validation_path"]).read_text(encoding="utf-8"))["valid"])
        rendered_tr = (self.vault.root / result["translation_path"]).read_text(encoding="utf-8")
        self.assertNotIn("<<<END_UNTRUSTED_SOURCE_EVIDENCE>>>", rendered_tr)
        for call in tr_client.calls[1:]:
            user_before_wrapper = call["messages"][1]["content"].split("<<<BEGIN_UNTRUSTED_SOURCE_EVIDENCE>>>")[0]
            self.assertNotIn("<<<END_UNTRUSTED_SOURCE_EVIDENCE>>>", user_before_wrapper)

        self._import_paper("paper-alpha")
        bad = StubClient(lambda msgs, kw, n: {"text": "We follow prior work [1, 2] to evaluate this method and report stable results."})
        with self.assertRaises(WikiError):
            run_translate(self.vault, "paper-alpha", mode="full", force=True, client=bad)
        self.assertEqual(len(bad.calls), 3)

    def test_large_context_skim_and_digest_use_expanded_document_windows(self) -> None:
        body = "\n".join(f"Line {idx}: Quantized caching reduces memory use and preserves throughput." for idx in range(300))
        source = self.root / "paper-300-lines.md"
        source.write_text(body, encoding="utf-8")
        import_local_file(self.vault, source, kind="paper", source_id="paper-300-lines", title="Paper 300", language="en", public_safe=True)
        cfg = read_vault_config(self.vault)
        cfg["models"]["llm_local"]["max_context_tokens"] = 32768
        save_vault_config(self.vault, cfg)
        skim = run_skim(self.vault, "paper-300-lines", client=StubClient(lambda m, k, n: {"summary": "研究表明量化缓存降低内存占用并保持吞吐。", "key_points": ["量化缓存适用于本地推理。"]}))
        self.assertEqual(skim["chunks"], 1)
        digest_client = StubClient(lambda m, k, n: {
            "description": "研究评估量化缓存机制在统一内存设备上的内存占用与推理稳定性表现。",
            "five_cs": "本研究针对端侧大模型推理时的显存与统一内存瓶颈，提出系统化的量化缓存压缩方案。文章清晰界定了统一内存架构下的带宽与容量权衡，完整评估了不同上下文窗口规模与量化位宽组合，并证明该方法在不牺牲生成质量的前提下显著降低峰值内存占用。",
            "method": "作者设计了分层缓存量化与动态窗口预算调度机制，将长文档切分为语义连续块并在推理阶段按需释放一次性前缀缓存。整个方法无需修改底层模型权重，可直接运行于标准局部 OpenAI 兼容服务端，同时通过主机级互斥锁避免并发任务引发内存峰值叠加。",
            "results": "在多组端侧基准实验中，该方法将 16GB 统一内存上的峰值内存占用降低了 42%，全过程保持零 Swap 增长与稳定解码吞吐；在结构化信息抽取与长文档摘要任务上，输出有效率与关键指标准确率均与未压缩基线持平。",
            "limitations": "当前实验主要覆盖中等规模开源模型与英文技术论文样本，仍需在多语种长音频转录与超长多模态文档场景下进一步验证泛化性及边界稳定性。",
        })
        digest = run_local_digest(self.vault, "paper-300-lines", client=digest_client)
        self.assertTrue(digest["validation"]["valid"])
        self.assertEqual(digest["chunks"], 1)

    def test_translate_full_bilingual_glossary_subset_tail_context_and_local_retries(self) -> None:
        self._import_paper("paper-trans", repeat=1)
        (self.vault.state_dir / "glossary.json").write_text(
            json.dumps(
                {
                    "terms": [
                        {"term": "KV caching", "aliases": ["KV cache"], "target": "键值缓存"},
                        {"term": "UnrelatedTermXYZ", "target": "无关术语"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        cfg = read_vault_config(self.vault)
        cfg["models"]["llm_local"]["max_context_tokens"] = 4096
        save_vault_config(self.vault, cfg)
        hw_8g = HardwareProfile("Darwin", "arm64", "Apple M1", "apple_silicon", 8.0, None, None, 100.0, str(self.root))

        self._import_paper("paper-trans-long", repeat=35)
        prompts_seen: list[str] = []
        fail_once_done = {"flag": False}

        def translate_handler(msgs, kw, n):
            user = msgs[1]["content"]
            prompts_seen.append(user)
            if n == 2 and not fail_once_done["flag"]:
                fail_once_done["flag"] = True
                return {"text": "<think>bad leak</think>"}
            repeated = "\n".join(
                f"第 {n} 窗译文段落 {idx}：量化键值缓存将统一内存峰值占用降低 42%，自适应分块完整保留物理行号，十二项基准测试确认关闭思考后吞吐稳定。"
                for idx in range(1, 14)
            )
            return {
                "text": (
                    f"{repeated}\n"
                    f"第 {n} 窗译文尾行一：保持术语一致性与自然中文表达。\n"
                    f"第 {n} 窗译文尾行二：完整映射全部原文段落不遗漏。\n"
                    f"第 {n} 窗译文尾行三：该方案为本地研究知识库提供稳定可复核的处理流水线。"
                )
            }

        client = StubClient(translate_handler)
        bi_res = run_translate(self.vault, "paper-trans-long", mode="bilingual", client=client, hardware_override=hw_8g)
        self.assertTrue(bi_res["validation"]["valid"])
        self.assertGreater(bi_res["chunks"], 1)
        self.assertEqual(bi_res["retries"], 1)
        self.assertIn("键值缓存", prompts_seen[0])
        self.assertNotIn("UnrelatedTermXYZ", prompts_seen[0])
        # Second window prompt should include only last 3 translated lines from window 1, not earlier lines.
        second_window_prompt = prompts_seen[2]
        self.assertIn("第 1 窗译文尾行三", second_window_prompt)
        self.assertNotIn("第 1 窗译文段落 1：", second_window_prompt)
        self.assertEqual(bi_res["validation"]["quality_metrics"]["bilingual_pair_count"], bi_res["chunks"])

        # Reuse check & full mode check.
        reused = run_translate(self.vault, "paper-trans-long", mode="bilingual", client=client, hardware_override=hw_8g)
        self.assertTrue(reused["reused"])

        full_client = StubClient(
            lambda msgs, kw, n: {
                "text": (
                    "量化键值缓存将 16GB 统一内存上的峰值内存占用降低了 42%。"
                    "自适应窗口分块在将上下文控制在 Metal 工作集范围内的同时完整保留逐字物理行号锚点。"
                    "跨越十二项公开基准测试的实验结果证实，显式关闭思考模式后推理吞吐不存在任何回退。"
                )
            }
        )
        full_res = run_translate(self.vault, "paper-trans", mode="full", client=full_client)
        self.assertTrue(full_res["validation"]["valid"])
        self.assertEqual(full_res["mode"], "full")

        # Continuous failure (>2 local retries) must fail with MODEL_FAILED and preserve prior valid translation.md.
        prior_path = self.vault.root / full_res["translation_path"]
        prior_hash = sha256_file(prior_path)
        bad_client = StubClient(lambda msgs, kw, n: {"text": "still English untranslated output without Chinese characters"})
        with self.assertRaises(WikiError) as caught:
            run_translate(self.vault, "paper-trans", mode="full", force=True, client=bad_client)
        self.assertEqual(caught.exception.error_code, ErrorCode.MODEL_FAILED)
        self.assertEqual(len(bad_client.calls), 3)
        self.assertEqual(sha256_file(prior_path), prior_hash)
        self.assertFalse(list(prior_path.parent.glob(".staging-*")))

    def test_translate_and_digest_transcript_pass_native_validation(self) -> None:
        self._import_transcript("pod-beta")
        trans_client = StubClient(
            lambda msgs, kw, n: {
                "text": "欢迎收听本期本地推理工程播客。本地运行 9B 量化模型既省云端成本又保护私有笔记，确定性引文封签保障每个引用数字均可核查。"
            }
        )
        t_res = run_translate(self.vault, "pod-beta", mode="bilingual", client=trans_client)
        self.assertTrue(t_res["validation"]["valid"])
        self.assertEqual(t_res["validation"]["coverage"]["coverage_ratio"], 1.0)

        digest_client = StubClient(
            lambda msgs, kw, n: {
                "text": (
                    "本期播客系统回顾了本地推理工程实践：在 16GB 硬件上运行 9B 量化模型可大幅节省云端 Token 并保护私有笔记安全，"
                    "同时借助确定性引文封签机制逐字核验每个关键数字与时间轴定位，确保知识库长期演化过程可复查、可审计。"
                )
            }
        )
        d_res = run_local_digest(self.vault, "pod-beta", client=digest_client)
        self.assertTrue(d_res["validation"]["valid"])
        self.assertEqual(d_res["validation"]["coverage"]["coverage_ratio"], 1.0)

    def test_three_artifacts_coexist_with_repair_retry_and_library_index(self) -> None:
        ver = self._import_paper("paper-coexist", public_safe=False, local_only=True)
        out_dir = self.vault.library_dir / "paper-coexist" / ver
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "triage.json").write_text(json.dumps({"overall_score": 4.8}), encoding="utf-8")

        skim_client = StubClient(
            lambda msgs, kw, n: {
                "title": "私有量化研究",
                "summary": "量化 KV 缓存使端侧内存峰值下降 42%。",
                "key_points": ["端侧 16GB 可稳定运行", "行号锚点完整保留"],
            }
        )
        skim_res = run_skim(self.vault, "paper-coexist", client=skim_client)
        self.assertTrue(skim_res["validation"]["valid"])
        skim_hash = sha256_file(out_dir / "skim.md")
        skim_val_hash = sha256_file(out_dir / "skim_validation.json")
        card_hash = sha256_file(out_dir / "card.json")

        trans_client = StubClient(
            lambda msgs, kw, n: {
                "text": "量化键值缓存将 16GB 统一内存峰值占用降低 42%，自适应分块保留物理行锚点，十二项实验确认关闭思考模式后零吞吐回退。"
            }
        )
        trans_res = run_translate(self.vault, "paper-coexist", mode="bilingual", client=trans_client)
        self.assertTrue(trans_res["validation"]["valid"])

        # Deep digest fails attempt 1 (too short -> OVER_COMPRESSED), then succeeds on attempt 2 with feedback.
        def digest_handler(msgs, kw, n):
            if n == 1:
                return {"description": "短", "five_cs": "短", "method": "短", "results": "短", "limitations": "短"}
            return {
                "description": "量化 KV 缓存与分块窗口深度精读",
                "five_cs": "本文聚焦 16GB 统一内存设备上的端侧大语言模型推理瓶颈，提出量化 KV 缓存与自适应窗口分块组合方案，显著降低内存峰值并保持吞吐稳定。",
                "method": "方法上通过按硬件档位动态分配上下文预算，结合段落自然边界切分与只读衔接上下文，将 Metal 工作集控制在安全阈值内并完整保留物理行号定位。",
                "results": "在十二项公开基准测试中，系统实现峰值内存下降 42%，且显式关闭默认思考模式后推理吞吐实现零回退，兼顾结构化输出可靠性与端侧响应速度。",
                "limitations": "局限在于超长跨章节依赖仍需通过 Map-Reduce 汇聚并依赖严格原话校验防幻觉；复现时需确认引擎支持关闭思考参数与本地环回免代理配置。",
            }

        digest_client = StubClient(digest_handler)
        dig_res = run_digest(self.vault, "paper-coexist", local=True, client=digest_client)
        self.assertTrue(dig_res["validation"]["valid"])
        self.assertEqual(dig_res["retries"], 1)
        self.assertIn("Fix these validation errors", digest_client.calls[1]["messages"][0]["content"])

        # All three artifacts and their validation reports coexist; skim artifacts are byte-identical.
        self.assertEqual(sha256_file(out_dir / "skim.md"), skim_hash)
        self.assertEqual(sha256_file(out_dir / "skim_validation.json"), skim_val_hash)
        self.assertEqual(sha256_file(out_dir / "card.json"), card_hash)
        self.assertTrue((out_dir / "translation.md").is_file())
        self.assertTrue((out_dir / "translation_validation.json").is_file())
        self.assertTrue((out_dir / "digest.md").is_file())
        self.assertTrue((out_dir / "validation.json").is_file())

        index_text = (self.vault.library_dir / "_index.md").read_text(encoding="utf-8")
        self.assertIn("私有量化研究", index_text)
        self.assertIn("4.8", index_text)
        self.assertIn("[LOCAL-ONLY]", index_text)
        for label in ("速览", "深读", "译文", "证据"):
            self.assertIn(f"[{label}](", index_text)

    def test_privacy_gate_and_auto_digest_local_backend(self) -> None:
        ver = self._import_paper("private-doc", public_safe=False, local_only=True)
        for fn in (run_skim, run_translate, run_digest):
            with self.assertRaises(WikiError) as caught:
                fn(self.vault, "private-doc", backend="codex")
            self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)

        # Non-loopback endpoint must also be blocked for local_only sources.
        remote_client = StubClient(lambda m, k, n: {"summary": "x", "key_points": ["y"]}, endpoint="https://api.example.com/v1")
        with self.assertRaises(WikiError) as caught:
            run_skim(self.vault, "private-doc", client=remote_client)
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        self.assertEqual(len(remote_client.calls), 0)

        # auto_digest with backend="auto" still blocks local_only; backend="local" runs locally without touching skim.md.
        with self.assertRaises(WikiError) as caught:
            run_auto_digest(self.vault, "private-doc", backend="auto")
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)

        skim_path = self.vault.library_dir / "private-doc" / ver / "skim.md"
        skim_path.parent.mkdir(parents=True, exist_ok=True)
        skim_path.write_text("existing-skim-untouched\n", encoding="utf-8")
        skim_before = sha256_file(skim_path)
        local_client = StubClient(
            lambda msgs, kw, n: {
                "description": "私有文档深读",
                "five_cs": "私有研究文档分析了 16GB 端侧模型内存管理的核心挑战与优化路径，结论仅在本地知识库中保留。",
                "method": "采用量化 KV 缓存与分段窗口机制，结合严格本地环回调用策略确保私有资料永不外泄。",
                "results": "实测在十二项评测任务中峰值显存降低 42%，端侧吞吐与结构化校验稳定通过。",
                "limitations": "当前仍需本地推理引擎支持关闭思考参数并在受限磁盘环境下注意缓存清理。",
            }
        )
        # run_digest(..., backend="auto") automatically routes local_only source to local path.
        auto_local = run_digest(self.vault, "private-doc", backend="auto", client=local_client)
        self.assertTrue(auto_local["validation"]["valid"])
        self.assertEqual(sha256_file(skim_path), skim_before)

        with patch("knowledge_wiki.local_ops.run_local_digest") as mocked_local:
            capped = run_auto_digest(self.vault, "private-doc", backend="local", max_source_chars=1)
        self.assertFalse(capped["ok"])
        self.assertTrue(capped["skipped"])
        self.assertEqual(capped["reason"], "exceeds_max_source_chars")
        mocked_local.assert_not_called()

    def test_tampered_artifacts_are_regenerated_instead_of_reused(self) -> None:
        self._import_paper("paper-integrity", repeat=2)
        def skim_response(m, k, n):
            return {"summary": "量化键值缓存降低端侧峰值内存占用并保持实验结果可审计。", "key_points": ["量化缓存降低内存"]}
        skim_client = StubClient(skim_response)
        skim = run_skim(self.vault, "paper-integrity", client=skim_client)
        skim_file = self.vault.root / skim["skim_path"]
        skim_file.write_text("truncated", encoding="utf-8")
        self.assertFalse(run_skim(self.vault, "paper-integrity", client=skim_client)["reused"])
        self.assertIn("量化键值缓存降低端侧峰值内存占用", skim_file.read_text(encoding="utf-8"))
        self.assertTrue(run_skim(self.vault, "paper-integrity", client=skim_client)["validation"]["valid"])

        trans_client = StubClient(lambda m, k, n: {"text": "量化键值缓存将统一内存峰值占用降低 42%，自适应窗口分块完整保留每个物理行号锚点。实验覆盖十二项基准测试，确认显式关闭思考模式后推理吞吐稳定且没有回退。" * 3})
        translated = run_translate(self.vault, "paper-integrity", client=trans_client)
        translation = self.vault.root / translated["translation_path"]
        translation.write_text("truncated", encoding="utf-8")
        translated_again = run_translate(self.vault, "paper-integrity", client=trans_client)
        self.assertFalse(translated_again["reused"])
        self.assertTrue(translated_again["validation"]["valid"])

        digest_client = StubClient(lambda m, k, n: {"description": "研究评估端侧量化方案。", "five_cs": "研究聚焦端侧内存约束。量化缓存可降低峰值占用。", "method": "研究使用分块窗口和量化缓存开展实验。", "results": "实验显示峰值内存降低且吞吐保持稳定。", "limitations": "结果适用于受测硬件与模型配置。"})
        digest = run_local_digest(self.vault, "paper-integrity", client=digest_client)
        digest_file = self.vault.root / digest["digest_path"]
        digest_file.write_text("truncated", encoding="utf-8")
        regenerated = run_local_digest(self.vault, "paper-integrity", client=digest_client)
        self.assertFalse(regenerated["reused"])
        self.assertTrue(regenerated["validation"]["valid"])

    def test_large_document_reduce_prompts_stay_within_4k_hardware_budget(self) -> None:
        self._import_paper("paper-budget", repeat=700)
        cfg = read_vault_config(self.vault)
        cfg["models"]["llm_local"]["max_context_tokens"] = 4096
        save_vault_config(self.vault, cfg)
        hw_4k = HardwareProfile("Darwin", "arm64", "Apple M1", "apple_silicon", 8.0, None, None, 100.0, str(self.root))

        def capture(messages, kwargs, n, *, prompts, handler):
            prompts.append((kwargs.get("stage", ""), messages[1]["content"]))
            return handler(messages, kwargs, n)

        for operation, handler, expected_stage in (
            (run_skim, lambda m, k, n: {"summary": "量化缓存降低端侧内存消耗并维持实验吞吐。", "key_points": ["分块保留证据锚点"]}, "skim_reduce"),
            (run_local_digest, lambda m, k, n: {"description": "研究评估端侧量化方案。", "five_cs": "研究聚焦端侧内存约束。量化缓存可降低峰值占用。", "method": "研究使用分块窗口和量化缓存开展实验。", "results": "实验显示峰值内存降低且吞吐保持稳定。", "limitations": "结果适用于受测硬件与模型配置。"}, "digest"),
        ):
            prompts: list[tuple[str, str]] = []
            client = StubClient(partial(capture, prompts=prompts, handler=handler))
            result = operation(self.vault, "paper-budget", client=client, hardware_override=hw_4k)
            self.assertTrue(result["validation"]["valid"])
            self.assertGreater(result["chunks"], 16)
            selected = [prompt for stage, prompt in prompts if stage == expected_stage or (operation is run_local_digest and stage == "digest_reduce")]
            self.assertTrue(selected)
            budget = compute_operator_budgets(4096)["skim" if operation is run_skim else "digest"]["input"]
            self.assertTrue(all(estimate_tokens(prompt) <= budget for prompt in selected))

    def test_cli_subprocess_real_loopback_http_human_and_sanitized_metrics(self) -> None:
        ver = self._import_paper("cli-secret-title", public_safe=False, local_only=True)
        requests_seen: list[dict] = []

        class StubOpenAIHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                requests_seen.append({"headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                content = json.dumps(
                    {
                        "evidence_cue": "Peak memory down 42%.",
                        "title": "CLI 本地速览",
                        "summary": "量化 KV 缓存将 16GB 端侧内存峰值降低 42%。",
                        "key_points": ["本地环回零云端外发", "完整保留证据锚点"],
                    },
                    ensure_ascii=False,
                )
                resp = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, fmt: str, *args) -> None:
                pass

        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), StubOpenAIHandler)
        except OSError as exc:
            self.skipTest(f"sandbox does not permit local socket binding: {exc}")

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self._configure_local_model(endpoint=f"http://127.0.0.1:{server.server_port}/v1", model="omlx-qwen3.5-9b")
            env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}

            # Test trailing --vault and JSON envelope.
            proc = subprocess.run(
                [sys.executable, "-m", "knowledge_wiki", "skim", "cli-secret-title", "--vault", str(self.vault.root)],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            envelope = json.loads(proc.stdout)
            self.assertTrue(envelope["ok"])
            self.assertEqual(envelope["contract_version"], CONTRACT_VERSION)
            self.assertEqual(envelope["data"]["version"], ver)
            self.assertTrue(envelope["data"]["validation"]["valid"])
            self.assertEqual(requests_seen[0]["body"]["chat_template_kwargs"], {"enable_thinking": False})
            self.assertEqual(requests_seen[0]["headers"].get("x-omlx-cache-store"), "off")

            # Test --human output on reused artifact.
            proc_human = subprocess.run(
                [sys.executable, "-m", "knowledge_wiki", "skim", "cli-secret-title", "--human", "--vault", str(self.vault.root)],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(proc_human.returncode, 0, proc_human.stderr)
            self.assertIn("[LOCAL-ONLY]", proc_human.stdout)
            self.assertIn("cli-secret-title", proc_human.stdout)

            # Verify metrics JSONL contains no sensitive titles, URLs, or prompts.
            metric_files = list(self.vault.metrics_dir.glob("*.jsonl"))
            self.assertEqual(len(metric_files), 1)
            raw_metrics = metric_files[0].read_text(encoding="utf-8")
            self.assertNotIn("cli-secret-title", raw_metrics)
            self.assertNotIn("CLI 本地速览", raw_metrics)
            entries = [json.loads(line) for line in raw_metrics.splitlines() if line.strip()]
            self.assertEqual(entries[-1]["task"], "skim")
            self.assertTrue(entries[-1]["validation_passed"])
            self.assertTrue(entries[-1]["is_local"])

            # Verify failed run records validation_passed=False.
            failing_client = StubClient(lambda msgs, kw, n: {"text": "untranslated English text only"})
            with self.assertRaises(WikiError):
                run_translate(self.vault, "cli-secret-title", mode="full", client=failing_client)
            entries_after = [json.loads(line) for line in metric_files[0].read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(entries_after[-1]["task"], "translate")
            self.assertFalse(entries_after[-1]["validation_passed"])
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()


if __name__ == "__main__":
    unittest.main()
