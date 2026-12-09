"""M2 evidence contracts and reusable local-vault test data."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from knowledge_wiki.capture import import_local_file
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.evidence import (
    parse_frontmatter,
    validate_topic_id,
    verify_candidate_markdown,
)
from knowledge_wiki.vault import init_vault, load_vault

PAPER_QUOTE = "Quantization retained 98.4 percent of accuracy at batch size 32."
TRANSCRIPT_QUOTE = "The throughput result applies to the 32-item batch."
SECOND_SEGMENT = "These measurements used a single device."
TRANSCRIPT = f"""WEBVTT

00:00:01.000 --> 00:00:08.000
[S01]: {TRANSCRIPT_QUOTE}

00:00:08.000 --> 00:00:18.000
[S02]: {SECOND_SEGMENT}
"""


class WikiFixture(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "vault"
        init_vault(self.root)
        self.vault = load_vault(self.root)
        self.paper = self.import_source(
            "old-paper.md", PAPER_QUOTE.replace("of accuracy", "of\n  accuracy"), "paper", "arxiv-2505.17612",
        )
        self.transcript = self.import_source("interview.vtt", TRANSCRIPT, "transcript", "episode-42")

    def import_source(self, filename: str, text: str, kind: str, source_id: str) -> dict:
        path = self.write(filename, text)
        return import_local_file(self.vault, path, kind=kind, source_id=source_id)

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def candidate(self, claims: str = "量化结果需要核对测试条件 [S1] [S2]。") -> str:
        return (
            '---\ntitle: "量化技术"\nsummary: 两份来源的测试条件\ntags: [inference, quantization]\n---\n\n'
            f"{claims}\n\n## 来源与引文\n"
            f'- [S1] `{self.paper["source_id"]}` (`{self.paper["version"]}`): "{PAPER_QUOTE}" | condition: batch_size=32\n'
            f'- [S2] `{self.transcript["source_id"]}`: "{TRANSCRIPT_QUOTE}" (lines 12-12)\n'
        )

    def check_error(self, code: str, fn, *args, **kwargs) -> WikiError:
        with self.assertRaises(WikiError) as error:
            fn(*args, **kwargs)
        self.assertEqual(error.exception.error_code, code)
        return error.exception


class TestM2Evidence(WikiFixture):
    def verify(self, markdown: str) -> list[dict]:
        return verify_candidate_markdown(self.vault, "quantization", markdown, [self.paper, self.transcript])

    def test_topic_ids_and_frontmatter(self) -> None:
        for name in ["a", "a-01", "x" * 80]:
            self.assertEqual(validate_topic_id(name), name)
        for name in ["", "x" * 81, "_index", "Upper", "a/b", "../a", "a--b", "a\n"]:
            with self.subTest(name=name):
                self.check_error(ErrorCode.SCOPE_VIOLATION, validate_topic_id, name)
        header, body = parse_frontmatter(
            "---\r\ntitle: '模型''测试'\r\nsummary: Check: details\r\ntags:\r\n  - one\r\n- two\r\n---\r\n# Body\r\n",
        )
        self.assertEqual(header, {
            "title": "模型'测试", "summary": "Check: details", "tags": ["one", "two"],
            "type": "synthesis", "status": "active", "description": "Check: details",
        })
        self.assertEqual(body, "# Body\n")
        inline, _ = parse_frontmatter('---\ntitle: Test\nsummary: Detail\ntags: ["x,y", z]\n---\n')
        self.assertEqual(inline["tags"], ["x,y", "z"])
        error = self.check_error(ErrorCode.INVALID_INPUT, parse_frontmatter, "---\ntitle: T\n---\n")
        self.assertEqual(error.repair_hints["missing_fields"], ["summary", "tags"])

    def test_verbatim_and_wrapped_quotes_have_physical_line_numbers(self) -> None:
        first, second = self.verify(self.candidate())
        paper_lines = (self.root / self.paper["evidence_path"]).read_text().splitlines()
        self.assertEqual(first["source_sha256"], self.paper["sha256"])
        self.assertEqual(first["evidence_path"], self.paper["evidence_path"])
        self.assertIn("98.4 percent", paper_lines[first["line_start"] - 1])
        self.assertEqual(first["line_end"], first["line_start"] + 1)
        self.assertNotIn("timestamp_start", first)
        self.assertEqual(second["line_start"], second["line_end"])
        self.assertEqual(second["segment_ids"], ["SEG-0001"])
        self.assertEqual(second["timestamp_start"], "00:00:01")
        self.assertEqual(second["timestamp_end"], "00:00:08")
        self.assertEqual(second["speaker"], "S01")

    def test_quote_can_span_consecutive_transcript_segments(self) -> None:
        result = self.verify(self.candidate().replace(TRANSCRIPT_QUOTE, f"{TRANSCRIPT_QUOTE} {SECOND_SEGMENT}"))[1]
        self.assertEqual(result["segment_ids"], ["SEG-0001", "SEG-0002"])
        self.assertEqual((result["timestamp_start"], result["timestamp_end"]), ("00:00:01", "00:00:18"))
        self.assertEqual(result["line_end"], result["line_start"] + 1)
        self.assertNotIn("speaker", result)

    def test_altered_numbers_words_punctuation_and_short_excerpts_fail_with_hints(self) -> None:
        for quote in (
            PAPER_QUOTE.replace("98.4", "99.4"), PAPER_QUOTE.replace("retained", "saved"),
            PAPER_QUOTE.replace(".", "!"), "A made-up claim about training.", "98.4",
        ):
            with self.subTest(quote=quote):
                draft = self.candidate().replace(PAPER_QUOTE, quote)
                error = self.check_error(ErrorCode.QUOTE_NOT_FOUND, self.verify, draft)
                hints = error.repair_hints
                self.assertEqual(hints["citation_id"], "S1")
                self.assertEqual(hints["source_id"], self.paper["source_id"])
                self.assertEqual(hints["source_path"], self.paper["evidence_path"])
                self.assertEqual(hints["excerpt"], quote)
                self.assertEqual(len(hints["closest_lines"]), 3)
                for item in hints["closest_lines"]:
                    self.assertGreater(item["line"], 0)
                    self.assertTrue(item["preview"])
                if quote.startswith("Quantization"):
                    self.assertIn("98.4 percent", hints["closest_lines"][0]["preview"])

    def test_undefined_duplicate_out_of_scope_and_stale_citations(self) -> None:
        draft = self.candidate()
        error = self.check_error(ErrorCode.QUOTE_NOT_FOUND, self.verify, draft.replace("条件", "条件 [S99]"))
        self.assertEqual(error.repair_hints["undefined_citations"], ["S99"])
        self.check_error(ErrorCode.INVALID_INPUT, self.verify, draft + draft.splitlines()[-1] + "\n")
        self.check_error(ErrorCode.SCOPE_VIOLATION, self.verify, draft.replace(self.paper["source_id"], "foreign"))
        self.check_error(ErrorCode.STALE_BASELINE, self.verify, draft.replace(self.paper["version"], "another"))
        fenced = draft.replace("## 来源与引文", "```markdown\n## 来源与引文") + "```\n"
        self.check_error(ErrorCode.QUOTE_NOT_FOUND, self.verify, fenced)

    def test_wikilinks_require_authorized_targets(self) -> None:
        source_path = self.paper["evidence_path"].removesuffix(".md")
        self.write("wiki/another-topic.md", self.candidate())
        draft = self.candidate(
            f"[[wiki/quantization#Heading|本页]] [[wiki/another-topic.md]] [[{source_path}|论文]] [S1]",
        )
        self.assertEqual(len(self.verify(draft)), 2)
        for target in ["wiki/missing", "wiki/../secret", f"{source_path}-other", "reviews/anything", ""]:
            with self.subTest(target=target):
                link = f"[[{target}]]"
                error = self.check_error(ErrorCode.BROKEN_LINK, self.verify, draft + link)
                self.assertEqual(error.repair_hints["broken_links"], [link])
