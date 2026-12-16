"""M1 tests for library digest validation (source links, broken links, segment coverage)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from knowledge_wiki.asr import format_timestamp
from knowledge_wiki.capture import import_local_file
from knowledge_wiki.digest import validate_digest
from knowledge_wiki.errors import ErrorCode
from knowledge_wiki.vault import init_vault, load_vault

SRC_DIR = Path(__file__).resolve().parents[1] / "src"

SAMPLE_VTT = """WEBVTT

00:00:00.000 --> 00:01:00.000
Segment one introduces the memory architecture and local inference motivation.

00:01:00.000 --> 00:02:00.000
Segment two compares Qwen3-ASR and SenseVoice-Small on long technical podcasts.

00:02:00.000 --> 00:03:00.000
Segment three explains verifiable rewards for Dreaming conflict detection.
"""


class TestM1DigestValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.vault_dir = self.tmp_path / "vault"
        init_vault(self.vault_dir, attachments_dir=self.tmp_path / "attachments")
        self.vault = load_vault(self.vault_dir)

        vtt_file = self.tmp_path / "ep.vtt"
        vtt_file.write_text(SAMPLE_VTT, encoding="utf-8")
        self.imported = import_local_file(
            self.vault,
            vtt_file,
            kind="transcript",
            source_id="ep-demo",
            title="Demo Episode",
            language="en",
        )
        self.version = self.imported["version"]
        self.evidence_rel_no_ext = self.imported["evidence_path"][:-3]
        self.digest_path = self.vault_dir / "library" / "ep-demo" / self.version / "digest.md"
        self.digest_path.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_valid_transcript_digest_passes_and_writes_validation_json(self) -> None:
        self.digest_path.write_text(
            "\n".join(
                [
                    "# Demo Episode 中文整理稿",
                    "",
                    f"来源：[[{self.evidence_rel_no_ext}|原始转录]]",
                    "",
                    "## 00:00:00 - 00:01:00 ｜ 架构与动机",
                    "[SEG-0001] 介绍本地记忆架构与本地推理动机。",
                    "",
                    "## 00:01:00 - 00:02:00 ｜ ASR 对比",
                    "[SEG-0002] 对比 Qwen3-ASR 与 SenseVoice-Small 在长技术播客上的表现。",
                    "",
                    "## 00:02:00 - 00:03:00 ｜ Dreaming 可验证奖励",
                    "[SEG-0003] 解释用于 Dreaming 冲突检测的可验证奖励机制。",
                ]
            ),
            encoding="utf-8",
        )
        report = validate_digest(self.vault, "ep-demo", self.digest_path)
        self.assertTrue(report["valid"])
        self.assertEqual(report["coverage"]["coverage_ratio"], 1.0)
        self.assertEqual(report["missing_segments"], [])
        self.assertTrue((self.digest_path.parent / "validation.json").is_file())

    def test_missing_trailing_segment_returns_actionable_repair_hints(self) -> None:
        self.digest_path.write_text(
            "\n".join(
                [
                    "# Demo Episode",
                    f"来源：[[{self.evidence_rel_no_ext}|原始转录]]",
                    "## 00:00:00 - 00:02:00 ｜ 前两段",
                    "仅覆盖前两段，漏掉了第三段。",
                ]
            ),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_DIR)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "knowledge_wiki",
                "--vault",
                str(self.vault_dir),
                "validate-digest",
                "ep-demo",
                f"library/ep-demo/{self.version}/digest.md",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error_code"], ErrorCode.MISSING_SEGMENT)
        missing = payload["partial_artifacts"]["missing_segments"]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["id"], 3)

    def test_broken_link_and_missing_evidence_link_fail(self) -> None:
        self.digest_path.write_text(
            "\n".join(
                [
                    "# Demo Episode",
                    "关联：[[wiki/does-not-exist|缺失页]]",
                    "[SEG-0001 - SEG-0003] 覆盖全段但没有链接回原始证据。",
                ]
            ),
            encoding="utf-8",
        )
        report = validate_digest(self.vault, "ep-demo", self.digest_path)
        self.assertFalse(report["valid"])
        error_codes = {err["error_code"] for err in report["errors"]}
        self.assertIn(ErrorCode.BROKEN_LINK, error_codes)
        self.assertIn("[[wiki/does-not-exist]]", report["broken_links"])

    def _import_synthetic_transcript(
        self,
        source_id: str,
        *,
        num_segments: int,
        seg_duration_sec: float,
        line_factory,
        language: str,
    ) -> tuple[str, Path, str]:
        """Create and import a synthetic VTT transcript and return (version, digest_path, evidence_rel_no_ext)."""
        cues = ["WEBVTT", ""]
        for idx in range(num_segments):
            start_s = idx * seg_duration_sec
            end_s = (idx + 1) * seg_duration_sec
            cues.append(f"{format_timestamp(start_s)}.000 --> {format_timestamp(end_s)}.000")
            cues.append(line_factory(idx + 1))
            cues.append("")
        vtt_path = self.tmp_path / f"{source_id}.vtt"
        vtt_path.write_text("\n".join(cues), encoding="utf-8")
        imported = import_local_file(
            self.vault,
            vtt_path,
            kind="transcript",
            source_id=source_id,
            title=source_id,
            language=language,
        )
        version = imported["version"]
        digest_path = self.vault_dir / "library" / source_id / version / "digest.md"
        digest_path.parent.mkdir(parents=True, exist_ok=True)
        return version, digest_path, imported["evidence_path"][:-3]

    def test_long_english_over_compressed_summary_fails(self) -> None:
        # 18 minutes = 36 segments * 30s, ~180 chars/seg -> ~6,480 source chars.
        _, digest_path, ev = self._import_synthetic_transcript(
            "ep-long-compressed",
            num_segments=36,
            seg_duration_sec=30.0,
            language="en",
            line_factory=lambda i: (
                f"In segment {i} the host explains memory hierarchy design, local inference batching, "
                f"quantization trade-offs, cache eviction metrics, and concrete evaluation numbers in detail."
            ),
        )
        # Compress 18 minutes into ~3% Chinese summary across 3-minute sections.
        sections = [
            "# 长播客过度压缩示例",
            f"来源：[[{ev}|原始转录]]",
            "",
        ]
        for b in range(6):
            t0 = format_timestamp(b * 180)
            t1 = format_timestamp((b + 1) * 180)
            sections.append(f"## {t0} - {t1} ｜ 第 {b + 1} 部分")
            sections.append(f"[SEG-{b * 6 + 1:04d} - SEG-{(b + 1) * 6:04d}] 简短概括这一部分讨论了推理与内存优化。")
            sections.append("")
        digest_path.write_text("\n".join(sections), encoding="utf-8")

        report = validate_digest(self.vault, "ep-long-compressed", digest_path)
        self.assertFalse(report["valid"])
        error_codes = {e["error_code"] for e in report["errors"]}
        self.assertIn(ErrorCode.OVER_COMPRESSED, error_codes)
        qm = report["quality_metrics"]
        self.assertIsNotNone(qm)
        self.assertFalse(qm["source_is_cjk"])
        self.assertFalse(qm["is_short_clip"])
        self.assertLess(qm["retention_ratio"], 0.05)

    def test_padded_trailing_takeaways_and_compressed_second_half_fail(self) -> None:
        # 12 minutes = 24 segments * 30s, ~200 chars/seg -> ~4,800 source chars.
        _, digest_path, ev = self._import_synthetic_transcript(
            "ep-half-compressed",
            num_segments=24,
            seg_duration_sec=30.0,
            language="en",
            line_factory=lambda i: (
                f"Segment {i} discusses distributed KV-cache compression, benchmark latency at batch 32, "
                f"ablation results across three hardware tiers, and production failure modes observed in real clusters."
            ),
        )
        # Case A: Padded trailing non-chronological section ("要点展开") with no SEG markers
        # cannot hide a compressed chronological body.
        padded_trailing = "\n".join(
            [
                "# 尾部注水示例",
                f"来源：[[{ev}|原始转录]]",
                "",
                "## 00:00:00 - 00:04:00 ｜ 第一节",
                "简略总结第一节。",
                "",
                "## 00:04:00 - 00:08:00 ｜ 第二节",
                "简略总结第二节。",
                "",
                "## 00:08:00 - 00:12:00 ｜ 第三节",
                "简略总结第三节。",
                "",
                "## 要点展开",
                "这是脱离时间轴与段落映射的大量总结与个人评论。" * 120,
            ]
        )
        digest_path.write_text(padded_trailing, encoding="utf-8")
        report_padded = validate_digest(self.vault, "ep-half-compressed", digest_path)
        self.assertFalse(report_padded["valid"])
        self.assertIn(ErrorCode.OVER_COMPRESSED, {e["error_code"] for e in report_padded["errors"]})
        self.assertLess(report_padded["quality_metrics"]["digest_body_chars"], 100)

        # Case B: Detailed first half + compressed second half -> global retention passes,
        # but local per-block density catches the compressed second half in under_detailed_blocks.
        detailed_chinese = (
            "在这一阶段中，主讲人详细拆解了分布式键值缓存压缩方案在批大小为三十二时的吞吐与延迟表现，"
            "逐一对比了三种不同硬件层级上的消融实验数据，并举例说明生产集群中出现的内存碎片、尾延迟抖动、"
            "换出策略失效以及回退保护机制如何影响端到端服务质量与推理成本。"
        ) * 3
        half_compressed = "\n".join(
            [
                "# 前详后略示例",
                f"来源：[[{ev}|原始转录]]",
                "",
                "## 00:00:00 - 00:06:00 ｜ 上半场详述",
                f"[SEG-0001 - SEG-0012] {detailed_chinese}",
                "",
                "## 00:06:00 - 00:12:00 ｜ 下半场略写",
                "[SEG-0013 - SEG-0024] 后半段继续讨论了一些实验和结论，这里简短带过。",
            ]
        )
        digest_path.write_text(half_compressed, encoding="utf-8")
        report_half = validate_digest(self.vault, "ep-half-compressed", digest_path)
        self.assertFalse(report_half["valid"])
        self.assertIn(ErrorCode.OVER_COMPRESSED, {e["error_code"] for e in report_half["errors"]})
        under = report_half["quality_metrics"]["under_detailed_blocks"]
        self.assertEqual(len(under), 1)
        self.assertIn("下半场略写", under[0]["label"])

    def test_monolithic_coarse_block_over_10_minutes_fails(self) -> None:
        # 16 minutes = 32 segments * 30s (> 900s total).
        _, digest_path, ev = self._import_synthetic_transcript(
            "ep-coarse-block",
            num_segments=32,
            seg_duration_sec=30.0,
            language="en",
            line_factory=lambda i: (
                f"Segment {i} walks through compiler passes, tensor layout lowering, memory planning, "
                f"and scheduling heuristics with concrete numbers and trade-offs."
            ),
        )
        long_chinese_prose = (
            "主讲人系统讲解了编译器各阶段的设计、张量排布降级、内存规划策略以及调度启发式规则，"
            "并结合具体基准测试数字与工程取舍说明了不同场景下的性能表现与边界条件。"
        ) * 28
        digest_path.write_text(
            "\n".join(
                [
                    "# 单一大块示例",
                    f"来源：[[{ev}|原始转录]]",
                    "",
                    "## 按时间整理",
                    f"[SEG-0001 - SEG-0032] {long_chinese_prose}",
                ]
            ),
            encoding="utf-8",
        )
        report = validate_digest(self.vault, "ep-coarse-block", digest_path)
        self.assertFalse(report["valid"])
        self.assertIn(ErrorCode.OVER_COMPRESSED, {e["error_code"] for e in report["errors"]})
        coarse = report["quality_metrics"]["coarse_blocks"]
        self.assertEqual(len(coarse), 1)
        self.assertGreater(coarse[0]["duration_seconds"], 600.0)

    def test_verbatim_untranslated_english_paste_fails(self) -> None:
        en_line = (
            "The guest explains that verifiable rewards allow local models to check citations "
            "deterministically against immutable source evidence without hallucinating numbers."
        )
        _, digest_path, ev = self._import_synthetic_transcript(
            "ep-untranslated",
            num_segments=10,
            seg_duration_sec=30.0,
            language="en",
            line_factory=lambda i: f"Part {i}: {en_line}",
        )
        lines = [
            "# Untranslated Paste",
            f"来源：[[{ev}|原始转录]]",
            "",
            "## 00:00:00 - 00:05:00 ｜ Full Raw Paste",
        ]
        for i in range(1, 11):
            lines.append(f"[SEG-{i:04d}] Part {i}: {en_line}")
        digest_path.write_text("\n".join(lines), encoding="utf-8")

        report = validate_digest(self.vault, "ep-untranslated", digest_path)
        self.assertFalse(report["valid"])
        self.assertIn(ErrorCode.UNTRANSLATED_DIGEST, {e["error_code"] for e in report["errors"]})
        self.assertLess(report["quality_metrics"]["cjk_ratio"], 0.25)

    def test_short_clip_passes_and_flags_is_short_clip(self) -> None:
        # 21-second Short (~270 chars across 3 segments of 7s each).
        _, digest_path, ev = self._import_synthetic_transcript(
            "ep-short-clip",
            num_segments=3,
            seg_duration_sec=7.0,
            language="en",
            line_factory=lambda i: (
                f"Clip beat {i}: quick tip on keeping local prompts deterministic and checking outputs cleanly."
            ),
        )
        digest_path.write_text(
            "\n".join(
                [
                    "# 短视频整理稿",
                    f"来源：[[{ev}|原始转录]]",
                    "",
                    "## 00:00:00 - 00:00:21 ｜ 核心提示",
                    "[SEG-0001 - SEG-0003] 简明介绍了保持本地提示词确定性以及清晰校验输出结果的三条实用技巧。",
                ]
            ),
            encoding="utf-8",
        )
        report = validate_digest(self.vault, "ep-short-clip", digest_path)
        self.assertTrue(report["valid"], report["errors"])
        qm = report["quality_metrics"]
        self.assertTrue(qm["is_short_clip"])
        self.assertEqual(qm["duration_seconds"], 21.0)

    def test_long_english_proper_chunked_chinese_manuscript_passes_cleanly(self) -> None:
        # 18 minutes = 36 segments * 30s (~160 chars/seg -> ~5,760 source chars).
        _, digest_path, ev = self._import_synthetic_transcript(
            "ep-long-good",
            num_segments=36,
            seg_duration_sec=30.0,
            language="en",
            line_factory=lambda i: (
                f"Segment {i} details how local retrieval pipelines index evidence lines, verify exact quotes, "
                f"and handle version drift across repeated research iterations."
            ),
        )
        # 6 sections of 3 minutes each, ~300 Chinese chars per section (~32% retention >= 26%).
        section_prose = (
            "本小节按时间顺序完整梳理了本地检索流水线如何对原始证据建立行号索引、如何逐字校验引文以及在研究迭代中处理版本漂移。"
            "主讲人先指出直接全量压缩会导致第二半程论证链与关键实验条件丢失，接着结合具体数据说明分窗阅读与增量写作的收益，"
            "并强调在面对含混转录或边界条件时应显式标注限制而非臆造结论，最后给出团队在生产复现中总结出的工程约束与排查步骤，"
            "确保后续审稿人能够顺着时间戳和段落编号快速回查对应原句并核实每个数字和案例的适用范围。"
            "此外，讨论还补充了不同硬件内存带宽对批处理延迟曲线的实际影响、缓存淘汰策略在长上下文场景下的边界条件，以及跨版本引文偏移时如何保留可审计记录。"
        )
        lines = [
            "---",
            "title: 长播客规范整理稿",
            "---",
            "# 长播客规范整理稿",
            f"来源：[[{ev}|原始转录]]",
            "",
            "## 摘要与要点",
            "- 完整保留了本地检索、引文校验与版本漂移处理的论证链。",
            "",
        ]
        for b in range(6):
            t0 = format_timestamp(b * 180)
            t1 = format_timestamp((b + 1) * 180)
            lines.append(f"## {t0} - {t1} ｜ 第 {b + 1} 阶段")
            lines.append(f"[SEG-{b * 6 + 1:04d} - SEG-{(b + 1) * 6:04d}] {section_prose}")
            lines.append("")
        digest_path.write_text("\n".join(lines), encoding="utf-8")

        report = validate_digest(self.vault, "ep-long-good", digest_path)
        self.assertTrue(report["valid"], report["errors"])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["coverage"]["coverage_ratio"], 1.0)
        qm = report["quality_metrics"]
        self.assertEqual(qm["block_count"], 6)
        self.assertGreaterEqual(qm["retention_ratio"], 0.26)
        self.assertLessEqual(qm["max_block_duration_seconds"], 300.0)
        self.assertEqual(qm["coarse_blocks"], [])
        self.assertEqual(qm["under_detailed_blocks"], [])

    def test_chinese_transcript_thresholds_reject_over_compressed_and_accept_faithful(self) -> None:
        # 6 minutes Chinese transcript = 12 segments * 30s, ~80 Chinese chars/seg -> ~960 source chars.
        _, digest_path, ev = self._import_synthetic_transcript(
            "ep-zh-source",
            num_segments=12,
            seg_duration_sec=30.0,
            language="zh",
            line_factory=lambda i: (
                f"第{i}段讨论了中文播客转录的术语校对、说话人切分、长音频分段策略，以及在知识库中保留原始论证链和关键实验数据的具体工程做法。"
            ),
        )
        # Over-compressed Chinese digest (< 38% retention).
        digest_path.write_text(
            "\n".join(
                [
                    "# 中文播客过度压缩",
                    f"来源：[[{ev}|原始转录]]",
                    "",
                    "## 00:00:00 - 00:03:00 ｜ 上半段",
                    "[SEG-0001 - SEG-0006] 讨论了转录术语校对与切分。",
                    "",
                    "## 00:03:00 - 00:06:00 ｜ 下半段",
                    "[SEG-0007 - SEG-0012] 讨论了长音频分段与数据保留。",
                ]
            ),
            encoding="utf-8",
        )
        bad_report = validate_digest(self.vault, "ep-zh-source", digest_path)
        self.assertFalse(bad_report["valid"])
        self.assertIn(ErrorCode.OVER_COMPRESSED, {e["error_code"] for e in bad_report["errors"]})
        self.assertTrue(bad_report["quality_metrics"]["source_is_cjk"])
        self.assertEqual(bad_report["quality_metrics"]["source_language"], "zh")

        # Faithful Chinese digest (>= 50% retention).
        faithful_half = (
            "在这一阶段中，嘉宾逐条说明了中文播客在本地转录后的术语校对流程、说话人边界切分方法、"
            "长音频按三百秒窗口分片拼接时间戳的工程细节，以及为什么整理稿必须完整保留原始论证链、"
            "具体数字、适用条件和反例，避免把长访谈压缩成空泛提纲导致后续入库和事实核查失去依据。"
            "同时补充了面对专业名词和口语停顿时的润色原则与边界标注规范。"
        ) * 2
        digest_path.write_text(
            "\n".join(
                [
                    "# 中文播客忠实整理稿",
                    f"来源：[[{ev}|原始转录]]",
                    "",
                    "## 00:00:00 - 00:03:00 ｜ 上半段详述",
                    f"[SEG-0001 - SEG-0006] {faithful_half}",
                    "",
                    "## 00:03:00 - 00:06:00 ｜ 下半段详述",
                    f"[SEG-0007 - SEG-0012] {faithful_half}",
                ]
            ),
            encoding="utf-8",
        )
        good_report = validate_digest(self.vault, "ep-zh-source", digest_path)
        self.assertTrue(good_report["valid"], good_report["errors"])
        self.assertEqual(good_report["warnings"], [])
        self.assertGreaterEqual(good_report["quality_metrics"]["retention_ratio"], 0.50)

    def test_calibrated_en_to_zh_deep_digest_passes_at_realistic_density_and_rejects_over_compressed(self) -> None:
        # 12 minutes = 24 segments * 30s, ~200 chars/seg -> ~4,800 English source chars.
        _, digest_path, ev = self._import_synthetic_transcript(
            "ep-en-calibrated",
            num_segments=24,
            seg_duration_sec=30.0,
            language="en",
            line_factory=lambda i: (
                f"Segment {i} explains how server-side tool loops, response state IDs, context compaction, "
                f"and Kubernetes fleet scheduling interact under production latency and hardware constraints."
            ),
        )
        # ~15% EN->ZH deep digest (~360 Chinese chars per 2,400-char half = ~720 Chinese chars total) should pass cleanly.
        rich_block = (
            "主讲人系统演示了如何将客户端 harness 与模型服务端推理层解耦：客户端继续负责本地文件读写与命令执行，"
            "服务端通过 Responses API 和 WebSocket 增量传递上下文并承接网页搜索、文件检索及自动上下文压缩。"
            "同时结合现场延迟与硬件内存边界（128 GB 环境对比大型 GPU 集群），说明服务端状态持久化、多 Agent "
            "在 Kubernetes 下的队列隔离、可观测性 trace 标识以及失败恢复边界为何决定系统能否规模化落地。"
            "最后强调不能把演示体验泛化为通用性能结论，应逐项核查首 token 耗时、工具调用准确率与回滚点设计。"
        ) * 2
        digest_path.write_text(
            "\n".join(
                [
                    "# 英文技术演讲中文深读",
                    f"来源：[[{ev}|原始转录]]",
                    "",
                    "## 00:00:00 - 00:06:00 ｜ 客户端与服务端回路",
                    f"[SEG-0001 - SEG-0012] {rich_block}",
                    "",
                    "## 00:06:00 - 00:12:00 ｜ 规模化与性能边界",
                    f"[SEG-0013 - SEG-0024] {rich_block}",
                ]
            ),
            encoding="utf-8",
        )
        ok_report = validate_digest(self.vault, "ep-en-calibrated", digest_path)
        self.assertTrue(ok_report["valid"], ok_report["errors"])
        self.assertGreaterEqual(ok_report["quality_metrics"]["retention_ratio"], 0.12)
        self.assertEqual(ok_report["quality_metrics"]["under_detailed_blocks"], [])

    def test_six_section_podcast_template_validates_cleanly_and_isolates_overview_citations(self) -> None:
        # 12 minutes = 24 segments * 30s, ~200 chars/seg -> ~4,800 English source chars.
        _, digest_path, ev = self._import_synthetic_transcript(
            "ep-podcast-6sec",
            num_segments=24,
            seg_duration_sec=30.0,
            language="en",
            line_factory=lambda i: (
                f"Segment {i} discusses why engineering teams keep their own agent harness while taking ownership "
                f"of inference routing, context compaction, and production latency observability."
            ),
        )
        host_turn_1 = (
            "**主持人（Alice）**：欢迎来到本期节目。过去半年很多团队都在重做自己的 Agent 框架，"
            "但我看你一直建议保留现有 harness，把重心放到可控推理层，这背后的判断依据是什么？ [SEG-0001 - SEG-0004]"
        )
        guest_turn_1 = (
            "**嘉宾（Bob）**：我们自己在线上跑过两套完全不同的架构，最后发现真正拖慢迭代的从来不是客户端编排代码，"
            "而是模型推理层的状态管理和工具回路。我们把客户端留给本地文件读写和命令执行，让服务端承接检索、网页抓取与自动上下文压缩后，"
            "不仅跨端行为完全一致，而且在 128 GB 本地环境对比大型 GPU 集群压测时，首 token 延迟和故障恢复路径都变得可量化、可回滚。"
            "另外我们在 Kubernetes 队列隔离和 trace 埋点上也踩过坑，稍后我会结合具体数字展开说明。 [SEG-0005 - SEG-0012]"
        )
        host_turn_2 = (
            "**主持人（Alice）**：听起来架构解耦带来了很明显的运维收益。那在规模化落地时，"
            "你们遇到过哪些最容易被演示效果掩盖的性能边界和失败模式？ [SEG-0013 - SEG-0016]"
        )
        guest_turn_2 = (
            "**嘉宾（Bob）**：最大的误区是把单机演示的流畅度直接外推到多租户生产环境。我们上线初期就遇到过长上下文缓存抖动、"
            "工具调用重试风暴以及错误吞没导致的静默降级。后来我们定了三条硬约束：第一，所有长程上下文必须显式记录版本与压缩锚点；"
            "第二，对每次工具失败保留可审计的回滚点，绝不把临时状态写进长期知识库；第三，压测必须同时盯住尾延迟、吞吐和单位成本，"
            "这样才不会在流量上来后被迫推倒重来。 [SEG-0017 - SEG-0024]"
        )
        front_sections = [
            "# 保留 Agent Harness，掌控自己的推理层",
            "",
            "## 节目介绍",
            "- **节目 / 频道**：AI Engineer Podcast",
            "- **平台与时间**：YouTube · 2026-12-13 · 时长 `00:12:00`",
            f"- **原始证据**：[[{ev}|原始证据]]",
            "- **附加资料**：节目官方仓库见官网说明 〔来自 Shownotes 补充〕",
            "",
            "## 人物介绍",
            "- **主持人（Alice）**：节目主播，负责工程实践访谈。",
            "- **嘉宾（Bob）**：推理基础设施负责人 〔根据上下文推断〕。",
            "",
            "## 摘要",
            "本期围绕客户端 harness 与服务端推理层解耦展开，结合线上压测与运维边界讨论可控推理架构落地 [SEG-0001 - SEG-0024]。",
            "",
            "## 内容总结",
            "| 时间段 | 主题 | 核心内容 | 锚点 |",
            "|---|---|---|---|",
            "| 00:00:00 - 00:06:00 | 架构解耦动机 | 客户端专注本地执行，服务端统一推理回路 | [SEG-0001 - SEG-0012] |",
            "| 00:06:00 - 00:12:00 | 规模化边界与失败模式 | 缓存抖动、重试风暴与可审计回滚约束 | [SEG-0013 - SEG-0024] |",
            "",
            "- **解耦原则**：不重造 harness，优先掌控推理状态与观测链路 [SEG-0005 - SEG-0012]。",
            "",
            "## 核心 Takeaway",
            "1. **优先掌控推理状态而非重写编排层**：适用于多端共用工具回路的工程团队 [SEG-0005 - SEG-0012]。",
            "2. **压测必须覆盖尾延迟与回滚点**：避免把单机 demo 流畅度误判为生产能力 [SEG-0017 - SEG-0024]。",
            "",
        ]
        full_lines = [
            *front_sections,
            "## 逐字精炼稿",
            "",
            "### 00:00:00 - 00:06:00 ｜ 为什么要保留 Harness 并掌控推理层",
            "",
            host_turn_1,
            "",
            guest_turn_1,
            "",
            "### 00:06:00 - 00:12:00 ｜ 规模化落地的性能边界与工程约束",
            "",
            host_turn_2,
            "",
            guest_turn_2,
        ]
        digest_path.write_text("\n".join(full_lines), encoding="utf-8")

        report = validate_digest(self.vault, "ep-podcast-6sec", digest_path)
        self.assertTrue(report["valid"], report["errors"])
        self.assertEqual(report["coverage"]["coverage_ratio"], 1.0)
        qm = report["quality_metrics"]
        self.assertEqual(qm["block_count"], 2)
        self.assertEqual(qm["under_detailed_blocks"], [])
        self.assertEqual(qm["coarse_blocks"], [])
        self.assertGreaterEqual(qm["retention_ratio"], 0.12)

        # Removing 逐字精炼稿 must fail coverage even though front overview sections cite SEG ranges.
        digest_path.write_text("\n".join(front_sections), encoding="utf-8")
        no_body_report = validate_digest(self.vault, "ep-podcast-6sec", digest_path)
        self.assertFalse(no_body_report["valid"])
        self.assertIn(ErrorCode.MISSING_SEGMENT, {e["error_code"] for e in no_body_report["errors"]})
        self.assertEqual(no_body_report["coverage"]["covered_segments"], 0)


if __name__ == "__main__":
    unittest.main()
