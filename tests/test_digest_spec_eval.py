"""Offline acceptance for the ten digest v3 functional domains."""

import json
import re
import shlex
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from knowledge_wiki.auto_digest import (
    ClaudeDigestRunner,
    CodexDigestRunner,
    CustomCommandDigestRunner,
    _build_digest_prompt,
    configure_auto_digest,
    find_pending_digest_sources,
    read_auto_digest_config,
    resolve_digest_runner,
    run_auto_digest,
)
from knowledge_wiki.capture import import_local_file
from knowledge_wiki.cli import main
from knowledge_wiki.digest import validate_digest
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.mcp_server import KnowledgeWikiMcpServer
from knowledge_wiki.vault import (
    init_vault,
    load_vault,
    read_glossary,
    read_link_style,
    write_preferred_language,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "digest_real"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text())["files"]
INPUTS = {"paper": "attention.md", "article": "sorting.md", "transcript": "podcasting.srt"}

PAPER = """## 5Cs
这是一项机器翻译架构研究。背景是循环网络和卷积网络。用两个语料验证翻译质量，多头机制是主要贡献，论文用图说明编码与解码。
## 方法
编码器并行处理序列，解码器逐步产生目标文本。每个堆栈使用六层。多头注意力分别在学习到的投影空间中运算，位置编码向模型提供顺序。
## 实验结果
在 WMT 2014 英德任务上报告 28.4 BLEU，英法任务为 41.8 BLEU。指标只对应论文给定的翻译任务和配置。
## 局限
全自注意力成本随序列长度二次增长。复现时应对齐训练成本与基线，另测局部窗口能否保留长距离关系。
"""
ARTICLE = """## 核心论点
列表原地排序会改变输入，内置排序函数则创建新列表。按多字段排序时可以利用排序的稳定性。
## 论证脉络
先按次要字段排序，再按主要字段排序。主键相同的记录会保留第一次排序排列出的次键顺序。
## 技术细节
元组可按索引取键，记录可按属性取键。装饰、排序、去装饰还能把原始位置作为显式的平局规则。
## 适用边界
键必须支持兼容的比较操作。遇到空值或非数值应先预处理。采用地区相关的字符排序时应显式转换键。
"""
TRANSCRIPT = """## 00:00:00 - 00:00:12 节目开场
[SEG-0001 - SEG-0002] 主持人报出本期是 Podcasting 2.0 第 278 期，主题为十亿词元。节目停更一周后恢复播出。
"""
SKIM = "## 摘要\n节目介绍了选题与背景。\n\n## 导航\n- 00:00 至 00:12 为节目开场。\n"


class DigestSpecEval(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        init_vault(self.scratch / "vault", preferred_language="zh-CN")
        self.vault = load_vault(self.scratch / "vault")
        self.head = self.vault.git_head()
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("offline replay used DNS")))

    def capture(self, kind, *, path=None, source_id=None, language="en"):
        name = INPUTS[kind]
        return import_local_file(
            self.vault, path or FIXTURES / name, kind=kind, source_id=source_id or kind,
            title=kind.title(), original_url=MANIFEST[name]["origin"], language=language, public_safe=True,
        )

    def manuscript(self, capture, body, *, depth="deep", target="zh-CN", wikilink=False):
        kind, source_id, version = (capture[k] for k in ("kind", "source_id", "version"))
        relative = "../../../" + capture["evidence_path"]
        back = f"[[{capture['evidence_path'][:-3]}|证据]]" if wikilink else f"[证据]({relative})"
        return f"""---
type: {kind}-digest
title: "{kind.title()} # digest"
description: "Evidence-linked manuscript"
resource: "https://example.org/{kind}"
tags: [research, digest]
timestamp: "2026-12-04T00:00:00Z"
depth: {depth}
source_language: en
target_language: {target}
sources:
  - id: {source_id}
    version: "{version}"
    path: "{relative}"
generated: "digest-skill/v3.0"
verified: "folio-validate-digest:pending"
status: ready
---

{back}

{body}
"""

    def draft(self, source, text, *, vault=None):
        vault = vault or self.vault
        path = vault.library_dir / source["source_id"] / source["version"] / "digest.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def validate(self, source, text, **kwargs):
        return validate_digest(self.vault, source["source_id"], self.draft(source, text), **kwargs)

    def cli(self, *args):
        stdout = StringIO()
        with redirect_stdout(stdout):
            code = main(["--vault", str(self.vault.root), *map(str, args)])
        return code, json.loads(stdout.getvalue())

    def assert_error(self, report, code, reason=None):
        matches = [error for error in report["errors"] if error["error_code"] == code]
        if reason:
            matches = [error for error in matches if error["repair_hints"].get("reason") == reason]
        self.assertTrue(matches, report)

    def test_01_okf_portable_links_and_fixture_integrity(self):
        self.assertEqual(set(MANIFEST), {p.name for p in FIXTURES.iterdir()} - {"manifest.json"})
        for name, info in MANIFEST.items():
            self.assertEqual(sha256((FIXTURES / name).read_bytes()).hexdigest(), info["sha256"])
        source = self.capture("paper")
        for wikilink in (False, True):
            text = self.manuscript(source, PAPER + "\nevidence.md:L3-L5", wikilink=wikilink)
            report = self.validate(source, text)
            self.assertTrue(report["valid"], report)
        no_link = re.sub(r"(?m)^\[\[.*\]\]$", "", text)
        missing = self.validate(source, no_link)
        self.assert_error(missing, ErrorCode.BROKEN_LINK)
        self.assertIn("../../../sources/", missing["errors"][0]["repair_hints"]["expected_link"])
        self.assert_error(self.validate(source, text + "\n[bad](missing.md)"), ErrorCode.BROKEN_LINK)
        self.assert_error(self.validate(source, text + f"\n[escape]({self.scratch})"), ErrorCode.BROKEN_LINK)
        self.assert_error(self.validate(source, text.replace("tags: [research, digest]", "tags: wrong")),
                          ErrorCode.INVALID_INPUT)
        invalid = text.replace("2026-12-04T00:00:00Z", "last Friday")
        self.assert_error(self.validate(source, invalid), ErrorCode.INVALID_INPUT)
        self.assert_error(self.validate(source, text.replace("description:", "caption:")), ErrorCode.INVALID_INPUT)
        self.assert_error(self.validate(source, text.replace("  - id: paper", "  - id: wrong")),
                          ErrorCode.INVALID_INPUT)
        with self.assertRaises(WikiError) as caught:
            self.validate(source, text.replace("title:", "depth: skim\ntitle:"))
        self.assertEqual(caught.exception.error_code, ErrorCode.INVALID_INPUT)
        config = json.loads(self.vault.config_path.read_text())
        self.vault.config_path.write_text(json.dumps({**config, "link_style": "obsidian_wikilink"}))
        self.assertEqual(read_link_style(self.vault), "obsidian_wikilink")
        self.assertTrue(self.validate(source, no_link)["errors"][0]["repair_hints"]["expected_link"].startswith("[["))

    def test_02_paper_structure_density_and_anchors(self):
        source = self.capture("paper")
        for anchor in ("evidence.md:L3-L5", f"[L3–L5](../../../{source['evidence_path']}#L3-L5)"):
            self.assertTrue(self.validate(source, self.manuscript(source, PAPER + "\n" + anchor))["valid"])
        for body in (PAPER, PAPER + "\nevidence.md:L999", PAPER.replace("局限", "附录") + "\nevidence.md:L3"):
            report = self.validate(source, self.manuscript(source, body))
            self.assert_error(report, ErrorCode.INVALID_INPUT)
        short = "## 5Cs\n短\n## 方法\n短\n## 结果\n短\n## 局限\n短\nevidence.md:L3"
        self.assert_error(self.validate(source, self.manuscript(source, short)), ErrorCode.OVER_COMPRESSED)

    def stress_transcript(self, *, minutes=16, size=800):
        original = self.capture("transcript")
        cue = "The hosts introduce Podcasting 2.0, return from a week off, and announce the new episode. "
        cues = []
        for index in range(16):
            start, end = index * minutes * 60 // 16, (index + 1) * minutes * 60 // 16
            stamp = lambda sec: f"00:{sec // 60:02d}:{sec % 60:02d}.000"
            cues.append(f"{stamp(start)} --> {stamp(end)}\n{(cue * (1 + size // len(cue)))[:size]}\n")
        path = self.scratch / "stress.vtt"
        path.write_text("WEBVTT\n\n" + "\n".join(cues))
        return self.capture("transcript", path=path, source_id=original["source_id"] + "-stress")

    def test_03_transcript_coverage_coarse_and_local_density(self):
        source = self.capture("transcript")
        report = self.validate(source, self.manuscript(source, TRANSCRIPT))
        self.assertTrue(report["valid"], report)
        self.assertEqual(report["coverage"]["coverage_ratio"], 1)
        self.assertTrue(report["quality_metrics"]["is_short_clip"])
        self.assert_error(self.validate(source, self.manuscript(source, "[SEG-0001] 开场介绍。")),
                          ErrorCode.MISSING_SEGMENT)
        source = self.stress_transcript()
        text = self.manuscript(source, "[SEG-0001 - SEG-0016] 恢复播出。")
        report = self.validate(source, text)
        for reason in ("coarse_blocks", "global_over_compressed", "under_detailed_blocks"):
            self.assert_error(report, ErrorCode.OVER_COMPRESSED, reason)
        source = self.stress_transcript(minutes=8)
        report = self.validate(source, self.manuscript(source, "[SEG-0001 - SEG-0016] 恢复播出。"))
        self.assert_error(report, ErrorCode.OVER_COMPRESSED, "coarse_blocks")

    def test_04_article_structure_density_and_anchors(self):
        source = self.capture("article")
        good = ARTICLE + "\nevidence.md:L3-L6"
        report = self.validate(source, self.manuscript(source, good))
        self.assertTrue(report["valid"], report)
        self.assert_error(self.validate(source, self.manuscript(source, good.replace("适用边界", "附录"))),
                          ErrorCode.INVALID_INPUT)
        self.assert_error(self.validate(source, self.manuscript(source, "只写一句话。")), ErrorCode.OVER_COMPRESSED)

    def test_05_language_filter_ignores_code_urls_formula_and_terms(self):
        source = self.stress_transcript(size=100)
        blocks = []
        for start in range(1, 17, 4):
            blocks.append(
                f"## [SEG-{start:04d} - SEG-{start+3:04d}]\n"
                + "主持人报告这是节目停更一周后的回归。开场介绍本期主题与节目编号，并向听众说明往期安排。" * 4
                + "\n" + "PodcastingTwo " * 90 + "\n"
                + "\n```python\n" + "benchmark_synthetic_example = 'many English words'\n" * 80
                + "[spurious](nowhere.md)\n<!-- literal opener in the code sample\n```\n"
                + "https://example.org/" + "long-path" * 80 + "\n"
                + "$$x_{" + "long_formula" * 80 + "}=0$$\n"
            )
        glossary = self.vault.state_dir / "glossary.json"
        glossary.write_text(json.dumps({"whitelist": ["PodcastingTwo"]}))
        text = self.manuscript(source, "\n".join(blocks))
        report = self.validate(source, text)
        self.assertTrue(report["valid"], report)
        english = "\n".join(
            f"## [SEG-{start:04d} - SEG-{start+3:04d}]\n"
            + "The hosts return from a week away and introduce the topic of this episode. " * 3
            for start in range(1, 17, 4)
        )
        self.assert_error(self.validate(source, self.manuscript(source, english)), ErrorCode.UNTRANSLATED_DIGEST)
        write_preferred_language(self.vault, "en-US")
        report = self.validate(source, self.manuscript(source, english, target="en-US"))
        self.assertTrue(report["valid"], report)
        self.assert_error(self.validate(source, self.manuscript(source, "\n".join(blocks), target="en-US")),
                          ErrorCode.UNTRANSLATED_DIGEST)

    def test_06_skim_deep_cli_and_mcp(self):
        source = self.capture("transcript")
        text = self.manuscript(source, SKIM, depth="skim")
        path = self.draft(source, text)
        code, result = self.cli("validate-digest", "transcript", path)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["quality_metrics"]["depth"], "skim")
        code, result = self.cli("validate-digest", "transcript", path, "--depth", "deep")
        self.assertEqual((code, result["error_code"]), (2, ErrorCode.MISSING_SEGMENT))
        for profile in ("full", "bridge", "reader"):
            server = KnowledgeWikiMcpServer(default_vault=self.vault.root, profile=profile)
            response = server.call_tool("wiki_validate_digest", {
                "source_id": "transcript", "digest_path": str(path), "depth": "skim",
            })
            payload = json.loads(response["content"][0]["text"])
            if profile == "full":
                self.assertTrue(payload["ok"], payload)
            else:
                self.assertEqual(payload["repair_hints"]["cli_alternative"], "folio validate-digest")
        report = self.validate(source, self.manuscript(source, "## 摘要\n只有摘要。", depth="skim"))
        self.assert_error(report, ErrorCode.INVALID_INPUT)
        deep = self.validate(source, self.manuscript(source, TRANSCRIPT))
        self.assertTrue(deep["valid"], deep)

    def test_07_unslop_is_nonblocking_and_ignores_fenced_examples(self):
        source = self.capture("transcript")
        clean = self.manuscript(source, SKIM, depth="skim")
        phrase = "值得注意的是，综上所述，这对未来具有深远意义。"
        self.assertEqual(self.validate(source, clean + f"\n```\n{phrase}\n```")["warnings"], [])
        messy = self.validate(source, clean + "\n" + phrase * 2)
        self.assertTrue(messy["valid"], messy)
        self.assertTrue(any("UNSLOP_WARNING" in warning for warning in messy["warnings"]), messy)

    def test_08_context_and_glossary_injection(self):
        source = self.capture("transcript")
        metadata = self.vault.root / source["metadata_path"]
        data = json.loads(metadata.read_text())
        data["details"].update(shownotes="Only in the notes", chapters=[{"title": "Opening"}])
        metadata.write_text(json.dumps(data))
        glossary = self.vault.state_dir / "glossary.json"
        self.assertEqual(read_glossary(self.vault), {})
        for invalid in ("oops", "[]"):
            glossary.write_text(invalid)
            self.assertEqual(read_glossary(self.vault), {})
        glossary.write_text(json.dumps({"terms": {"Model Spelling": "ModelSpelling"}}))
        focus = "Focus on the hosts"
        local_prompt = _build_digest_prompt(
            self.vault, source["source_id"], source["version"], source["evidence_path"],
            f"library/{source['source_id']}/{source['version']}/digest.md",
            kind="transcript", metadata=data, context=focus,
        )
        external_prompt, = self.run_generated(source, TRANSCRIPT, context=focus)
        for prompt in (local_prompt, external_prompt):
            for snippet in ("Only in the notes", "Opening", "zh-CN", "source_language",
                            "〔来自 Shownotes 补充〕", "Quote only from evidence.md"):
                self.assertIn(snippet, prompt)
        for private in ("ModelSpelling", focus):
            self.assertIn(private, local_prompt)
            self.assertNotIn(private, external_prompt)

    def run_generated(self, source, body, *, repair=False, context=None):
        calls = []
        original = self.vault.root / source["evidence_path"]
        original_bytes = original.read_bytes()
        wiki = (self.vault.wiki_dir / "_index.md").read_bytes()
        self_outer = self

        class Runner:
            def run(self, vault, prompt, *, timeout_seconds):
                calls.append(prompt)
                text = self_outer.manuscript(source, body)
                if repair and len(calls) == 1:
                    text = text.replace("[证据]", "[broken]").replace("../../../sources/", "missing/")
                self_outer.draft(source, text, vault=vault)

        outcome = run_auto_digest(self.vault, source["source_id"], runner=Runner(), context=context)
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["attempts"], 2 if repair else 1)
        self.assertTrue((self.vault.root / outcome["digest_path"]).is_file())
        self.assertEqual(original.read_bytes(), original_bytes)
        self.assertEqual((self.vault.wiki_dir / "_index.md").read_bytes(), wiki)
        self.assertEqual(self.vault.git_head(), self.head)
        self.assertEqual(find_pending_digest_sources(self.vault, source_sub_map={source["source_id"]: "test"},
                                                     digest_sub_ids={"test"}), [])
        return calls

    def test_09_routes_retry_and_workspace_boundary(self):
        for kind, body, keyword in (
            ("paper", PAPER + "\nevidence.md:L3", "QALMRI"),
            ("article", ARTICLE + "\nevidence.md:L3", "Thesis"),
            ("transcript", TRANSCRIPT, "Prepared Remarks and Q&A"),
        ):
            source = self.capture(kind)
            calls = self.run_generated(source, body, repair=kind == "article")
            self.assertIn(keyword, calls[0])
            if kind != "transcript":
                self.assertNotIn("[SEG-xxxx]", calls[0])
            if kind == "article":
                self.assertIn("Repair only", calls[1])
        for protected in ("sources/transcript/rogue.md", "wiki/illegal.md", ".git/HEAD"):
            with self.subTest(protected=protected):
                class ViolatingRunner:
                    def __init__(self, protected_path):
                        self.protected_path = protected_path

                    def run(self, vault, prompt, *, timeout_seconds):
                        path = vault.root / self.protected_path
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text("tampered")
                with self.assertRaises(WikiError) as caught:
                    run_auto_digest(self.vault, "transcript", runner=ViolatingRunner(protected))
                self.assertEqual(caught.exception.error_code, "VALIDATION_FAILED")
                self.assertFalse((self.vault.root / protected).read_text() == "tampered"
                                 if (self.vault.root / protected).exists() else False)
                self.assertEqual(self.vault.git_head(), self.head)

    def test_10_skill_router_and_independent_profiles(self):
        root = ROOT / "skills" / "digest"
        router = (root / "SKILL.md").read_text()
        for name, anchors in {
            "paper": ("5Cs", "QALMRI"),
            "article": ("evidence.md", "Thesis"),
            "transcript": (
                "节目介绍", "人物介绍", "内容总结", "核心 Takeaway", "逐字精炼稿",
                "first person", "Prepared Remarks", "Non-GAAP", "〔原转录含混〕",
            ),
        }.items():
            name = f"profiles/{name}.md"
            self.assertIn(name, router)
            profile = (root / name).read_text()
            for token in anchors:
                self.assertIn(token.lower(), profile.lower())
            self.assertNotRegex(profile, r"\bwiki (?:evidence|validate-digest|topics)\b")
        for token in ("folio", "skim", "deep", "quality_metrics", "warnings", "👉 推荐下一步",
                      "〔来自 Shownotes 补充〕", "repair_hints.cli_alternative"):
            self.assertIn(token, router)
        self.assertNotRegex(router, r"\bwiki (?:evidence|validate-digest|topics)\b")

    def test_okf_quoted_and_block_values_and_bad_source_binding(self):
        source = self.capture("paper")
        evidence_path = "../../../" + source["evidence_path"]
        text = self.manuscript(source, PAPER + f"\n[L3](<{evidence_path}#L3>)")
        valid = text.replace("tags: [research, digest]", "tags:\n  - research\n  - 'C#'")
        valid = valid.replace("type: paper-digest", "type: paper-digest  # Comment")
        valid += '\n[website](https://example.org) [jump](#method)\n'
        valid += '\nThe code literal \x60<!--\x60 opens a comment. <!-- [hidden](missing.md) -->\n'
        valid += f'[[{source["evidence_path"]}]]\n'
        report = self.validate(source, valid)
        self.assertTrue(report["valid"], report)
        self.assertEqual(report["quality_metrics"]["line_anchor_count"], 1)
        self.assertEqual(report["links_checked"], 3)
        for old, new, field in (
            ("type: paper-digest", "type: article-digest", "type"),
            ("title: ", "title: [] # ", "title"),
            ("depth: deep", 'depth: "unterminated', "depth"),
            ("depth: deep", "depth: intermediate", "depth"),
            ("tags: [research, digest]", "tags: [research]\n  - digest", "tags"),
            ("tags: [research, digest]", "tags:", "tags"),
            ("  - id: paper", "  - could not parse", "sources"),
            ("  - id: paper", "  - id: paper\n    id: duplicate", "sources"),
            ("    version:", "    revision:", "sources"),
        ):
            with self.subTest(field=field, new=new):
                report = self.validate(source, text.replace(old, new))
                self.assertFalse(report["valid"], report)
                self.assertIn(field, report["errors"][0]["repair_hints"]["invalid_fields"])
        unterminated = text.replace("\n---\n", "\n\n", 1)
        self.assert_error(self.validate(source, unterminated), ErrorCode.INVALID_INPUT)
        invalid_anchor = text + "\nEvidence: evidence.md:L5-L3\n"
        self.assertEqual(self.validate(source, invalid_anchor)["errors"][0]["repair_hints"]["invalid_anchors"], ["L5-L3"])

    def test_timestamp_chapters_require_a_complete_partition(self):
        source = self.stress_transcript(size=100)
        windows = []
        for start in range(1, 17, 4):
            prose = ("主持人介绍节目背景和本期主题。节目更新时需要记录版本，并用可回查的证据支持每个判断。" * 3)
            windows.append(f"[SEG-{start:04d} - SEG-{start+3:04d}] {prose}")
        body = "## 00:00:00 - 00:16:30 正文\n" + "\n".join(windows)
        report = self.validate(source, self.manuscript(source, body))
        self.assertTrue(report["valid"], report)
        self.assertEqual(report["quality_metrics"]["block_count"], 4)
        self.assertEqual(report["quality_metrics"]["max_block_duration_seconds"], 240)
        for heading in ("## [SEG-0001 - SEG-0016] 正文\n", "## 00:00:00 - 00:16:01 正文\n"):
            subchapter = self.validate(source, self.manuscript(source, heading + "\n".join(windows)))
            self.assertTrue(subchapter["valid"], subchapter)
        bad = body.replace("[SEG-0005 - SEG-0008]", "[SEG-0004 - SEG-0008]")
        self.assert_error(self.validate(source, self.manuscript(source, bad)), ErrorCode.OVER_COMPRESSED, "coarse_blocks")
        partial = "## [SEG-0001 - SEG-0016] 正文\n" + windows[0]
        self.assert_error(self.validate(source, self.manuscript(source, partial)), ErrorCode.OVER_COMPRESSED, "coarse_blocks")

    def test_transcript_navigation_and_unknown_segments_cannot_pad_manuscript(self):
        source = self.stress_transcript(size=100)
        body = (
            "## 导航 / Navigation\n### 00:00:00 - 00:16:00 占位\n[SEG-0001 - SEG-0016] 目录。\n"
            "## 00:30:00 - 00:34:00 时间超出来源\n这四分钟并未在证据中出现。\n"
            "## [SEG-0016 - SEG-0001] 倒序\n这一段不能用颠倒的范围算成覆盖。\n"
            "## [SEG-0001] 第一段\n"
            "[SEG-0002 - SEG-0016] 这只是辅助介绍。〔来自 Shownotes 补充〕\n"
            "主持人介绍背景。\n"
            "## [SEG-0999] 无效段落\n" + "正文占位。" * 500
        )
        report = self.validate(source, self.manuscript(source, body))
        self.assert_error(report, ErrorCode.OVER_COMPRESSED, "global_over_compressed")
        self.assertEqual(report["coverage"]["covered_segments"], 1)
        self.assertLess(report["quality_metrics"]["digest_body_chars"], 20)

    def test_transcript_compact_and_unsupported_language(self):
        source = self.stress_transcript(size=100)
        prose = "主持人介绍这一期节目的主题和背景，解释停更一周的原因，再请来宾核对原始记录。" * 2
        body = "\n".join(f"## [SEG-{i:04d} - SEG-{i+3:04d}]\n{prose}节目更新。" for i in range(1, 17, 4))
        glossary = self.vault.state_dir / "glossary.json"
        glossary.write_text(json.dumps({"terms": {"Podcasting Two": "PodcastingTwo"}}))
        report = self.validate(source, self.manuscript(source, body))
        self.assertTrue(report["valid"], report)
        self.assertTrue(any("is compact" in warning for warning in report["warnings"]), report)
        write_preferred_language(self.vault, "mul")
        report = self.validate(source, self.manuscript(source, body, target="mul"))
        self.assertTrue(report["valid"], report)
        self.assertNotIn("target_language_ratio", report["quality_metrics"])

    def test_missing_sources_and_validation_boundaries(self):
        source = self.capture("transcript")
        text = self.manuscript(source, TRANSCRIPT)
        path = self.draft(source, text)
        for sid, target, kwargs, code in (
            ("unknown", path, {}, ErrorCode.SOURCE_NOT_FOUND),
            ("transcript", path, {"version": "absent"}, ErrorCode.SOURCE_UNAVAILABLE),
            ("transcript", path, {"depth": "brief"}, ErrorCode.INVALID_INPUT),
            ("transcript", path.with_name("missing.md"), {}, ErrorCode.INVALID_INPUT),
            ("transcript", self.vault.wiki_dir / "_index.md", {}, ErrorCode.SCOPE_VIOLATION),
            ("transcript", path.with_name("validation.json"), {}, ErrorCode.SCOPE_VIOLATION),
        ):
            with self.subTest(sid=sid, target=target, kwargs=kwargs):
                with self.assertRaises(WikiError) as caught:
                    validate_digest(self.vault, sid, target, **kwargs)
                self.assertEqual(caught.exception.error_code, code)
        self.assertFalse((self.vault.wiki_dir / "validation.json").exists())
        self.assertFalse(path.with_name("validation.json").exists())
        registry = self.vault.source_registry_dir / "transcript.json"
        reg = json.loads(registry.read_text())
        registry.write_text(json.dumps({**reg, "current_version": None}))
        with self.assertRaises(WikiError) as caught:
            validate_digest(self.vault, "transcript", path)
        self.assertEqual(caught.exception.error_code, ErrorCode.SOURCE_NOT_FOUND)
        source_dir = (self.vault.root / source["evidence_path"]).parent
        (source_dir / "metadata.json").unlink()
        (source_dir / "transcript.json").unlink()
        report = self.validate(source, text, version=source["version"])
        self.assert_error(report, ErrorCode.SOURCE_UNAVAILABLE)
        skim = self.validate(source, self.manuscript(source, SKIM, depth="skim"), version=source["version"])
        self.assertTrue(skim["valid"], skim)
        self.assertIsNone(skim["coverage"])

    def test_headless_backends_and_config_validation(self):
        with patch("knowledge_wiki.auto_digest.shutil.which", return_value="/bin/test"):
            self.assertIsInstance(resolve_digest_runner(), CodexDigestRunner)
            claude = resolve_digest_runner("claude")
            self.assertIsInstance(claude, ClaudeDigestRunner)
            with patch.object(claude, "_invoke") as invoke:
                claude.run(self.vault, "prompt", timeout_seconds=3)
                self.assertIn("prompt", invoke.call_args.args[1])
            codex = resolve_digest_runner("codex")
            with patch.object(codex, "_invoke") as invoke:
                codex.run(self.vault, "prompt", timeout_seconds=3)
                self.assertIn("--skip-git-repo-check", invoke.call_args.args[1])
        command = resolve_digest_runner("command", command_template="cat {prompt_file}")
        self.assertIsInstance(command, CustomCommandDigestRunner)
        output = command.run(self.vault, "prompt", timeout_seconds=3)
        self.assertEqual((output["returncode"], output["stdout"], output["stderr"]), (0, "prompt", ""))
        for options in ({"enabled": "true"}, {"backend": "command"}, {"command_template": 5}):
            with self.assertRaises(WikiError):
                configure_auto_digest(self.vault, **options)
        with self.assertRaises(WikiError):
            resolve_digest_runner("invalid")
        with self.assertRaises(WikiError):
            run_auto_digest(self.vault, "unknown")

    def test_headless_unavailable_backends_and_missing_capture(self):
        with patch("knowledge_wiki.auto_digest.shutil.which", side_effect=lambda name: "/bin/test" if name == "claude" else None):
            self.assertIsInstance(resolve_digest_runner("auto"), ClaudeDigestRunner)
        with patch("knowledge_wiki.auto_digest.shutil.which", return_value=None):
            for backend in ("auto", "codex", "claude", "command"):
                with self.subTest(backend=backend), self.assertRaises(WikiError) as caught:
                    resolve_digest_runner(backend)
                self.assertEqual(caught.exception.error_code, ErrorCode.ADAPTER_UNSUPPORTED)
            for runner in (CodexDigestRunner(), ClaudeDigestRunner()):
                with self.assertRaises(WikiError) as caught:
                    runner.run(self.vault, "prompt", timeout_seconds=1)
                self.assertEqual(caught.exception.error_code, ErrorCode.ADAPTER_UNSUPPORTED)

        source = self.capture("paper")
        self.assertEqual(run_auto_digest(self.vault, "paper", max_source_chars=0)["reason"], "exceeds_max_source_chars")
        with self.assertRaises(WikiError) as caught:
            run_auto_digest(self.vault, "paper", version="absent")
        self.assertEqual(caught.exception.error_code, ErrorCode.SOURCE_UNAVAILABLE)
        registry = self.vault.source_registry_dir / "paper.json"
        registry.write_text(json.dumps({"source_id": source["source_id"], "current_version": None}))
        with self.assertRaises(WikiError) as caught:
            run_auto_digest(self.vault, "paper")
        self.assertEqual(caught.exception.error_code, ErrorCode.SOURCE_NOT_FOUND)

        for malformed in ("broken", "[]"):
            self.vault.config_path.write_text(malformed)
            self.assertFalse(read_auto_digest_config(self.vault)["enabled"])
            result = configure_auto_digest(self.vault, max_source_chars=4321)
            self.assertEqual(result["max_source_chars"], 4321)
            self.assertFalse(result["enabled"])

    def test_custom_auto_backend_and_stale_validation_requeued(self):
        source = self.capture("article")
        registry = self.vault.source_registry_dir / "article.json"
        reg = json.loads(registry.read_text())
        reg.pop("kind")
        registry.write_text(json.dumps(reg))
        (self.vault.root / source["metadata_path"]).unlink()
        draft = self.scratch / "fixture with spaces.md"
        draft.write_text(self.manuscript(source, ARTICLE + "\nevidence.md:L3"))
        script = self.scratch / "generate.py"
        script.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "source, version, dest, fixture = sys.argv[1:]\n"
            "assert source == 'article' and version\n"
            "target = Path(dest)\n"
            "target.parent.mkdir(parents=True)\n"
            "target.write_bytes(Path(fixture).read_bytes())\n"
        )
        command = " ".join(shlex.quote(arg) for arg in (sys.executable, str(script), "{source_id}", "{version}",
                                                         "{digest_path}", str(draft)))
        wiki_before = (self.vault.wiki_dir / "_index.md").read_bytes()
        config = json.loads(self.vault.config_path.read_text())
        self.vault.config_path.write_text(json.dumps({**config, "link_style": "obsidian_wikilink"}))
        (self.vault.root / "index.md").write_text("Published index")
        report = run_auto_digest(self.vault, "article", backend="command", command_template=command)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["attempts"], 1)
        self.assertEqual((self.vault.wiki_dir / "_index.md").read_bytes(), wiki_before)
        self.assertEqual((self.vault.root / "index.md").read_text(), "Published index")
        digest = self.vault.root / report["digest_path"]
        pending = lambda: find_pending_digest_sources(self.vault, source_sub_map={"article": "digest"},
                                                       digest_sub_ids={"digest"})
        self.assertEqual(pending(), [])
        digest.write_text(digest.read_text() + "\n# Manual edit after validation\n")
        self.assertEqual([item["source_id"] for item in pending()], ["article"])
        digest.with_name("validation.json").write_text("invalid report")
        (self.vault.source_registry_dir / "unrelated.json").write_text("invalid registry JSON")
        self.assertEqual([item["source_id"] for item in pending()], ["article"])
        self.assertEqual(self.vault.git_head(), self.head)

    def test_headless_staged_digest_is_not_promoted_when_evidence_changes(self):
        source = self.capture("article")
        text = self.manuscript(source, ARTICLE + "\nevidence.md:L3")
        evidence = self.vault.root / source["evidence_path"]
        original = evidence.read_text()
        draft = self.draft

        class ConcurrentChangeRunner:
            def run(self, vault, prompt, *, timeout_seconds):
                evidence.write_text(original + "\nChanged externally during the staged run.\n")
                draft(source, text, vault=vault)

        report = run_auto_digest(self.vault, "article", runner=ConcurrentChangeRunner())
        self.assertFalse(report["ok"], report)
        self.assertEqual(report["attempts"], 2)
        self.assertEqual(report["repair_hints"]["error_code"], ErrorCode.SOURCE_UNAVAILABLE)
        self.assertFalse((self.vault.root / report["digest_path"]).exists())
        self.assertEqual(self.vault.git_head(), self.head)
