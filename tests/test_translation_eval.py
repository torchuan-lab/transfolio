"""Offline acceptance for standalone translation across all captured source kinds."""

from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from knowledge_wiki.capture import import_local_file
from knowledge_wiki.digest import validate_digest, validate_translation
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.mcp_server import MCP_PROFILES, KnowledgeWikiMcpServer
from knowledge_wiki.vault import init_vault, load_vault


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "digest_real"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))["files"]
INPUTS = {"paper": "attention.md", "article": "sorting.md", "transcript": "podcasting.srt"}
TRANSLATED_LINES = {
    "paper": (
        "这套机器翻译架构以注意力为基础，由编码器和自回归解码器组成。",
        "多个注意力头在学习得到的投影上运算。位置编码在注意力运算之外提供序列顺序信息。",
        "实验在 WMT 2014 英译德任务上得到 28.4 BLEU，在英译法任务上得到 41.8 BLEU。基础配置和大型配置的每个堆栈均使用六层。",
        "论文比较了不同翻译系统，并报告训练开销。完整自注意力的成本随输入长度呈二次增长。作者讨论了以受限邻域处理长序列的可能性。",
    ),
    "article": (
        "Python 的列表方法会就地排序，内置排序函数则生成新列表。可以通过键函数提取用于比较的字段。",
        "利用稳定性按多个字段排序时，先按次要字段排序，再按主要字段排序。第二轮中主键相同的项会保留首轮建立的顺序。",
        "可以按索引取出元组的元素，按属性名取得记录的字段。需要用原始位置等规则打破平局时，可采用装饰、排序再去装饰的方法。",
        "排序键需要支持兼容的比较操作。排序前先处理 None 和 NaN。进行依赖区域设置的文本排序时，需要显式转换文本键。",
    ),
}
TRANSCRIPT = (
    "[SEG-0001] 这是二零二六年十一月十三日的 Podcasting 2.0 第二百七十八期，主题是十亿个词元。\n\n"
    "[SEG-0002] 大家好，我们停更了一周。"
)


class TranslationEval(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root = self.scratch / "vault"
        init_vault(root, preferred_language="zh-CN")
        self.vault = load_vault(root)
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("offline replay used DNS")))

    def capture(self, kind, *, source_id=None, path=None):
        name = INPUTS[kind]
        return import_local_file(
            self.vault, path or FIXTURES / name, kind=kind, source_id=source_id or kind,
            title=kind.title(), original_url=MANIFEST[name]["origin"], language="en",
        )

    def evidence_file(self, source):
        return self.vault.root / source["evidence_path"]

    def evidence_blocks(self, source):
        source_text = (FIXTURES / INPUTS[source["kind"]]).read_text(encoding="utf-8")
        lines = self.evidence_file(source).read_text(encoding="utf-8").splitlines()
        prose = source_text.split("\n```", 1)[0].splitlines()[2:]
        return [(lines.index(line) + 1, line) for line in prose if line.strip()]

    def document_body(self, source, *, style="full", locators="portable"):
        blocks = []
        for (line, original), translated in zip(
            self.evidence_blocks(source), TRANSLATED_LINES[source["kind"]], strict=True,
        ):
            locator = f"`evidence.md#L{line}`"
            if locators == "linked":
                locator = f"[L{line}](../../../{source['evidence_path']}#L{line})"
            if style == "quoted":
                translated = f"> {original}\n\n{translated}"
            elif style == "labeled":
                translated = f"**Original:** {original}\n\n**Translation:** {translated}"
            elif style == "sections":
                translated = f"### 原文\n\n{original}\n\n### 译文\n\n{translated}"
            blocks.append(f"{locator}\n\n{translated}")
        return "\n\n".join(blocks)

    def manuscript(self, source, body, *, mode="full", link="markdown", target="zh-CN"):
        kind, source_id, version = (source[key] for key in ("kind", "source_id", "version"))
        relative = "../../../" + source["evidence_path"]
        evidence_backlinks = {
            "markdown": f"[原始证据]({relative})",
            "wikilink": f"[[{source['evidence_path'].removesuffix('.md')}|原始证据]]",
            "anchored": f"[原始证据]({relative}#L13)",
            "missing": "",
        }
        return f"""---
type: {kind}-translation
translation_mode: {mode}
title: "译文"
description: "供核查的完整译文"
resource: "{MANIFEST[INPUTS[kind]]['origin']}"
tags: [translation, research]
timestamp: "2026-12-04T00:00:00Z"
source_id: {source_id}
source_version: "{version}"
source_language: en
target_language: {target}
sources:
  - id: {source_id}
    version: "{version}"
    path: "{relative}"
generated: "digest-skill/v3.0"
verified: "folio-validate-translation:pending"
status: ready
---

{evidence_backlinks[link]}

{body}
"""

    def draft(self, source, text):
        path = self.vault.library_dir / source["source_id"] / source["version"] / "translation.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def validate(self, source, text, **kwargs):
        return validate_translation(self.vault, source["source_id"], self.draft(source, text), **kwargs)

    def assert_error(self, report, code):
        self.assertFalse(report["valid"], report)
        errors = [error for error in report["errors"] if error["error_code"] == code]
        self.assertTrue(errors, report)
        return errors[0]

    def assert_api_error(self, code, source, path, **kwargs):
        with self.assertRaises(WikiError) as caught:
            validate_translation(self.vault, source, path, **kwargs)
        self.assertEqual(caught.exception.error_code, code, caught.exception)

    def cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "knowledge_wiki", "--vault", str(self.vault.root),
             "validate-translation", *map(str, args)],
            capture_output=True, text=True, timeout=10,
        )
        return result.returncode, json.loads(result.stdout)

    def test_frontmatter_and_two_portable_evidence_link_styles(self):
        for name, entry in MANIFEST.items():
            self.assertEqual(sha256((FIXTURES / name).read_bytes()).hexdigest(), entry["sha256"])
        source = self.capture("paper")
        body = self.document_body(source)
        for link in ("markdown", "wikilink"):
            with self.subTest(link=link):
                report = self.validate(source, self.manuscript(source, body, link=link))
                self.assertTrue(report["valid"], report)
                self.assertTrue(report["links_to_evidence"])
                self.assertEqual(report["mode"], "full")

    def test_frontmatter_rejects_missing_fields_and_invalid_values(self):
        source = self.capture("paper")
        text = self.manuscript(source, self.document_body(source))
        for field in ("type", "title", "description", "resource", "tags", "timestamp", "source_id",
                      "source_version", "source_language", "target_language", "generated", "verified", "status"):
            with self.subTest(missing=field):
                report = self.validate(source, re.sub(rf"(?m)^{field}:.*\n", "", text))
                self.assert_error(report, ErrorCode.INVALID_INPUT)
        replacements = {
            "paper-translation": "paper-digest",
            "tags: [translation, research]": "tags: translation",
            "2026-12-04T00:00:00Z": "next Monday",
            "source_id: paper": "source_id: different-source",
            "source_version: ": "source_version: wrong-",
            "source_language: en": "source_language: not a language",
            "target_language: zh-CN": "target_language: null",
            "  - id: paper": "  - id: different-source",
            "  version:": "  another_version:",
        }
        for old, new in replacements.items():
            with self.subTest(invalid=old):
                self.assertIn(old, text)
                self.assert_error(self.validate(source, text.replace(old, new)), ErrorCode.INVALID_INPUT)
        invalid_tags = text.replace("tags: [translation, research]", "tags:\n  - ")
        self.assert_error(self.validate(source, invalid_tags), ErrorCode.INVALID_INPUT)
        self.assert_error(self.validate(source, text.split("---", 2)[-1]), ErrorCode.INVALID_INPUT)

    def test_mode_default_and_disagreement(self):
        source = self.capture("paper")
        text = self.manuscript(source, self.document_body(source))
        for mode_line in ("", "translation_mode: summary\n"):
            with self.subTest(mode_line=mode_line):
                report = self.validate(source, text.replace("translation_mode: full\n", mode_line))
                self.assertEqual(report["mode"], "full")
                self.assert_error(report, ErrorCode.INVALID_INPUT)
        report = self.validate(source, text, mode="bilingual")
        self.assert_error(report, ErrorCode.INVALID_INPUT)
        self.assert_api_error(ErrorCode.INVALID_INPUT, "paper", self.draft(source, text), mode="summary")

    def test_frontmatter_duplicate_does_not_validate(self):
        source = self.capture("paper")
        text = self.manuscript(source, self.document_body(source)).replace("title:", "type: paper-translation\ntitle:")
        report = self.validate(source, text)
        self.assert_error(report, ErrorCode.INVALID_INPUT)

    def test_backlink_must_pin_evidence_without_a_fragment(self):
        source = self.capture("paper")
        body = self.document_body(source)
        for link in ("anchored", "missing"):
            with self.subTest(link=link):
                report = self.validate(source, self.manuscript(source, body, link=link))
                error = self.assert_error(report, ErrorCode.BROKEN_LINK)
                self.assertIn("evidence.md", json.dumps(error["repair_hints"]))
        bad_links = "\n[exiting the Vault](../../../../outside.md)\n[[missing|Missing]]"
        self.assert_error(self.validate(source, self.manuscript(source, body + bad_links)), ErrorCode.BROKEN_LINK)

    def test_full_document_floor_and_physical_line_alignment(self):
        for kind in ("paper", "article"):
            source = self.capture(kind)
            for locators in ("portable", "linked"):
                with self.subTest(kind=kind, locators=locators):
                    good = self.document_body(source, locators=locators)
                    report = self.validate(source, self.manuscript(source, good))
                    self.assertTrue(report["valid"], report)
            with self.subTest(kind=kind, problem="truncated tail"):
                blocks = self.document_body(source).split("\n\n")
                report = self.validate(source, self.manuscript(source, "\n\n".join(blocks[:-2])))
                self.assert_error(report, ErrorCode.INVALID_INPUT)
            with self.subTest(kind=kind, problem="an empty anchor"):
                report = self.validate(source, self.manuscript(source, "\n\n".join(blocks[:-1])))
                self.assert_error(report, ErrorCode.INVALID_INPUT)
            with self.subTest(kind=kind, problem="locators outside the evidence"):
                bad = re.sub(r"evidence\.md#L\d+", "evidence.md#L9001", self.document_body(source))
                self.assert_error(self.validate(source, self.manuscript(source, bad)), ErrorCode.INVALID_INPUT)
            with self.subTest(kind=kind, problem="undersized translation"):
                short = re.sub(r"(?m)^[^\s`].+$", "短。", self.document_body(source))
                self.assert_error(self.validate(source, self.manuscript(source, short)), ErrorCode.OVER_COMPRESSED)

    def test_transcript_requires_every_effective_segment(self):
        source = self.capture("transcript")
        for body in (
            TRANSCRIPT,
            "## 00:00:00 - 00:00:06\n\n十亿个词元是本期节目的主题。\n\n"
            "## 00:00:06 - 00:00:12\n\n大家好，我们停更了一周。",
            "00:00:00.500 --> 00:00:06.349 十亿个词元是本期主题。\n\n"
            "00:00:06.349 大家好，我们停更了一周。",
        ):
            with self.subTest(body=body):
                report = self.validate(source, self.manuscript(source, body))
                self.assertTrue(report["valid"], report)
                self.assertEqual(report["coverage"]["coverage_ratio"], 1)
                self.assertEqual(report["coverage"]["total_segments"], 2)
        first_segment = TRANSCRIPT.split("\n\n")[0]
        for body in (first_segment, f"{first_segment}\n\n[SEG-0002]"):
            with self.subTest(body=body):
                report = self.validate(source, self.manuscript(source, body))
                self.assert_error(report, ErrorCode.MISSING_SEGMENT)
                self.assertEqual([segment["id"] for segment in report["missing_segments"]], [2])

        for locator in (
            "00:00:06.349 --> 00:00:12.009",
            "- [00:00:06,349 – 00:00:11,640]：",
            "`00:00:06.349`:",
            "[SEG-0002] 00:00:06.349 --> 00:00:12.009",
        ):
            with self.subTest(locator=locator):
                body = f"{first_segment}\n\n{locator}"
                report = self.validate(source, self.manuscript(source, body))
                self.assert_error(report, ErrorCode.MISSING_SEGMENT)
                self.assertEqual([segment["id"] for segment in report["missing_segments"]], [2])

                complete = self.validate(source, self.manuscript(source, body + " 大家好，我们停更了一周。"))
                self.assertTrue(complete["valid"], complete)
                self.assertEqual(complete["coverage"]["covered_segments"], 2)

        transcript = self.evidence_file(source).with_name("transcript.json")
        data = json.loads(transcript.read_text(encoding="utf-8"))
        data["segments"].append({"id": 3, "start": 12, "end": 13, "text": "  "})
        transcript.write_text(json.dumps(data), encoding="utf-8")
        report = self.validate(source, self.manuscript(source, TRANSCRIPT))
        self.assertTrue(report["valid"], report)
        self.assertEqual(report["coverage"]["total_segments"], 2)

    def test_transcript_requires_companion_segment_data(self):
        source = self.capture("transcript")
        self.evidence_file(source).with_name("transcript.json").unlink()
        report = self.validate(source, self.manuscript(source, TRANSCRIPT))
        self.assert_error(report, ErrorCode.SOURCE_UNAVAILABLE)

    def test_bilingual_excludes_paired_original_and_rejects_paste(self):
        source = self.capture("paper")
        for style in ("quoted", "labeled", "sections"):
            with self.subTest(style=style):
                body = self.document_body(source, style=style)
                report = self.validate(source, self.manuscript(source, body, mode="bilingual"))
                self.assertTrue(report["valid"], report)
                self.assertFalse(any(ErrorCode.UNTRANSLATED_DIGEST in warning for warning in report["warnings"]))
        for prefix in ("", "> ", "**Original:** "):
            with self.subTest(raw_prefix=prefix):
                body = "\n\n".join(
                    f"`evidence.md#L{line}`\n\n{prefix}{original}"
                    for line, original in self.evidence_blocks(source)
                )
                report = self.validate(source, self.manuscript(source, body, mode="bilingual"))
                self.assert_error(report, ErrorCode.UNTRANSLATED_DIGEST)

    def test_bilingual_flags_source_text_without_a_target_pair(self):
        source = self.capture("paper")
        translated = self.document_body(source, style="quoted")
        originals = [original for _, original in self.evidence_blocks(source)]
        for appendix in (
            "\n".join("> " + original for original in originals),
            "### Original\n\n" + "\n".join(originals),
        ):
            with self.subTest(appendix=appendix):
                body = f"{translated}\n\n## 附录\n\n{appendix}"
                report = self.validate(source, self.manuscript(source, body, mode="bilingual"))
                self.assert_error(report, ErrorCode.UNTRANSLATED_DIGEST)

    def test_same_script_target_cannot_validate_a_verbatim_source_paste(self):
        source = self.capture("paper")
        blocks = self.evidence_blocks(source)
        paste = "\n\n".join(f"`evidence.md#L{line}`\n\n{original}" for line, original in blocks)
        report = self.validate(source, self.manuscript(source, paste, target="fr"))
        self.assert_error(report, ErrorCode.UNTRANSLATED_DIGEST)

        french = (
            "L'architecture de traduction automatique repose sur l'attention. Elle combine un encodeur et un "
            "décodeur autorégressif.",
            "Plusieurs têtes d'attention agissent sur des projections apprises. Les encodages positionnels "
            "indiquent l'ordre de la séquence en dehors du calcul de l'attention.",
            "Sur les tâches du WMT 2014, les expériences obtiennent 28,4 BLEU de l'anglais vers l'allemand et "
            "41,8 de l'anglais vers le français. Chaque pile compte six couches dans les deux configurations.",
            "L'article compare les systèmes de traduction et donne leur coût d'entraînement. Le coût de "
            "l'auto-attention complète est quadratique. Un voisinage restreint permettrait de traiter de "
            "longues séquences.",
        )
        body = "\n\n".join(
            f"`evidence.md#L{line}`\n\n{translation}"
            for (line, _), translation in zip(blocks, french, strict=True)
        )
        report = self.validate(source, self.manuscript(source, body, target="fr"))
        self.assertTrue(report["valid"], report)

    def test_glossary_code_formula_and_urls_do_not_pollute_language_ratio(self):
        source = self.capture("article")
        glossary = self.vault.state_dir / "glossary.json"
        glossary.write_text(json.dumps({"whitelist": ["DecorateSortUndecorate"]}), encoding="utf-8")
        non_prose = (
            "\n\n```python\n" + "example_code = 'leave this unchanged'\n" * 50
            + "[not a link](missing.md)\n```\n"
            + "\nhttps://example.org/" + "long-url" * 100 + "\n"
            + "\n$$ \\text{" + "long_formula" * 50 + "} = 0 $$\n"
            + "\n`original_inline_identifier` " * 50
            + "\n" + "DecorateSortUndecorate " * 50
        )
        body = self.document_body(source) + non_prose
        text = self.manuscript(source, body)
        report = self.validate(source, text)
        self.assertTrue(report["valid"], report)
        written = self.vault.root / report["translation_path"]
        self.assertEqual(written.read_text(encoding="utf-8"), text)
        glossary.unlink()
        self.assert_error(self.validate(source, text), ErrorCode.UNTRANSLATED_DIGEST)

    def test_cli_and_mcp_mode_version_report_and_profiles(self):
        source = self.capture("paper")
        text = self.manuscript(source, self.document_body(source, style="quoted"), mode="bilingual")
        path = self.draft(source, text)
        relpath = path.relative_to(self.vault.root)
        for options in ((), ("--mode", "bilingual", "--version", source["version"])):
            with self.subTest(options=options):
                code, response = self.cli("paper", relpath, *options)
                self.assertEqual(code, 0, response)
                self.assertEqual(response["data"]["mode"], "bilingual")

        call = {"source_id": "paper", "translation_path": str(relpath), "mode": "bilingual",
                "version": source["version"], "vault": str(self.vault.root)}
        tool_name = "wiki_validate_translation"
        for profile in ("bridge", "reader", "full"):
            with self.subTest(profile=profile):
                server = KnowledgeWikiMcpServer(default_vault=self.vault.root, profile=profile)
                schema = server.handle_message({"id": 1, "method": "tools/list"})["result"]["tools"]
                self.assertEqual(tool_name in MCP_PROFILES[profile], profile == "full")
                self.assertEqual(tool_name in {tool["name"] for tool in schema}, profile == "full")
                reply = server.call_tool(tool_name, call)
                result = json.loads(reply["content"][0]["text"])
                if profile == "full":
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(result["data"]["mode"], "bilingual")
                else:
                    self.assertFalse(result["ok"], result)
                    self.assertEqual(result["repair_hints"]["cli_alternative"], "folio validate-translation")

        full = KnowledgeWikiMcpServer(default_vault=self.vault.root, profile="full")
        failed = full.call_tool(tool_name, {"source_id": "paper"})
        self.assertEqual(json.loads(failed["content"][0]["text"])["error_code"], ErrorCode.INVALID_INPUT)

        self.draft(source, self.manuscript(source, "", mode="bilingual", link="missing"))
        code, response = self.cli("paper", relpath, "--mode", "bilingual")
        self.assertEqual(code, 2)
        failed = full.call_tool(tool_name, call)
        for result in (response, json.loads(failed["content"][0]["text"])):
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_code"], ErrorCode.BROKEN_LINK)
            self.assertTrue(result["repair_hints"]["validation_path"].endswith("/translation_validation.json"))
            self.assertFalse(result["partial_artifacts"]["valid"])

    def test_report_write_isolated_from_digest_and_vault(self):
        source = self.capture("paper")
        text = self.manuscript(source, self.document_body(source))
        translation = self.draft(source, text)
        digest = translation.with_name("digest.md")
        digest.write_text(f"[原始证据](../../../{source['evidence_path']})\n\n{self.document_body(source)}\n",
                          encoding="utf-8")
        digest_report = validate_digest(self.vault, "paper", digest)
        self.assertTrue(digest_report["valid"], digest_report)
        head = self.vault.git_head()

        def snapshot():
            return {
                path.relative_to(self.vault.root): path.read_bytes()
                for directory in (self.vault.library_dir, self.vault.sources_dir, self.vault.wiki_dir)
                for path in directory.rglob("*") if path.is_file()
            }

        before = snapshot()
        report = validate_translation(self.vault, "paper", translation)
        self.assertTrue(report["valid"], report)
        report_path = translation.with_name("translation_validation.json")
        relative = report_path.relative_to(self.vault.root)
        self.assertEqual(report["validation_path"], relative.as_posix())
        self.assertEqual(report["translation_sha256"], sha256(translation.read_bytes()).hexdigest())
        self.assertEqual(report["evidence_sha256"], sha256(self.evidence_file(source).read_bytes()).hexdigest())
        after = snapshot()
        self.assertTrue(json.loads(after.pop(relative))["valid"])
        self.assertEqual(before, after)
        self.assertEqual(self.vault.git_head(), head)

        translation.write_text(text.replace("description:", "caption:"), encoding="utf-8")
        failed = validate_translation(self.vault, "paper", translation)
        self.assert_error(failed, ErrorCode.INVALID_INPUT)
        self.assertFalse(json.loads(report_path.read_text(encoding="utf-8"))["valid"])
        self.assertEqual(self.vault.git_head(), head)

    def test_report_cannot_write_through_a_symlink(self):
        source = self.capture("paper")
        translation = self.draft(source, self.manuscript(source, self.document_body(source)))
        digest_report = translation.with_name("validation.json")
        digest_report.write_bytes(b'{"valid": true}\n')
        translation.with_name("translation_validation.json").symlink_to(digest_report)
        self.assert_api_error(ErrorCode.SCOPE_VIOLATION, "paper", translation)
        self.assertEqual(digest_report.read_bytes(), b'{"valid": true}\n')

    def test_rejects_unavailable_sources_and_wrong_input_path(self):
        source = self.capture("paper")
        text = self.manuscript(source, self.document_body(source))
        translation = self.draft(source, text)
        self.assert_api_error(ErrorCode.SOURCE_NOT_FOUND, "absent", translation)
        missing = self.vault.library_dir / "paper" / "other-version" / "translation.md"
        self.assert_api_error(ErrorCode.SOURCE_UNAVAILABLE, "paper", missing, version="other-version")
        digest = translation.with_name("digest.md")
        digest.write_text(text, encoding="utf-8")
        self.assert_api_error(ErrorCode.SCOPE_VIOLATION, "paper", digest)
        translation.unlink()
        self.assert_api_error(ErrorCode.INVALID_INPUT, "paper", translation)


if __name__ == "__main__":
    unittest.main()
