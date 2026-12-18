"""Offline acceptance of US-01 through US-10 and the benchmark contract."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from knowledge_wiki.asr import TranscriptDocument, parse_vtt_or_srt
from knowledge_wiki.capture import capture_url
from knowledge_wiki.errors import WikiError
from knowledge_wiki.proposals import amend_proposal
from knowledge_wiki.vault import atomic_write_json, load_vault

PACKAGE = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
BENCHMARK = PACKAGE / "benchmarks" / "v1"
PAPER_URL = "https://arxiv.org/abs/2612.99999"
FEED_URL = "https://example.test/podcast/feed.xml"
AUDIO_URL = "https://example.test/media/quantization.mp3"
VTT_URL = "https://example.test/media/quantization.vtt"
AUDIO = b"synthetic audio\x00\x01\x02"
TOPIC = "local-quantization"
TITLE = "本地推理量化"
PAPER_QUOTE = "At batch size 32, 4-bit quantization retained 98.4 percent of baseline accuracy."
PODCAST_QUOTE = "The throughput comparison used a batch of 32 requests."
CHALLENGE_QUOTE = "The stable throughput result applied only at batch sizes of 32 or higher."
BASE_CLAIM = "论文在批大小为 32 时测得基线准确率保留 98.4% [S1]。播客在 32 个请求的批次上对比吞吐量 [S2]。"
LIMITED_CLAIM = "论文的准确率结论保留原有条件 [S1]。播客在 32 个请求的批次上对比吞吐量 [S2]，复现实验将稳定吞吐量限定在 batch_size >= 32 [S3]。"


def process_environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return {
        **env,
        "PYTHONPATH": str(PACKAGE / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "4",
        "GIT_CONFIG_KEY_0": "user.name",
        "GIT_CONFIG_VALUE_0": "Knowledge Wiki Workflow Test",
        "GIT_CONFIG_KEY_1": "user.email",
        "GIT_CONFIG_VALUE_1": "workflow@example.test",
        "GIT_CONFIG_KEY_2": "core.hooksPath",
        "GIT_CONFIG_VALUE_2": os.devnull,
        "GIT_CONFIG_KEY_3": "init.templateDir",
        "GIT_CONFIG_VALUE_3": "",
    }


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


class FixtureASR:
    name = "fixture-asr"

    def __init__(self) -> None:
        self.calls: list[tuple[Path, bytes, str, float | None]] = []

    def transcribe(self, audio_path: Path, *, language: str, duration_seconds: float | None) -> TranscriptDocument:
        self.calls.append((audio_path, audio_path.read_bytes(), language, duration_seconds))
        return parse_vtt_or_srt(
            (FIXTURES / "podcast_episode.vtt").read_text(encoding="utf-8"),
            backend=self.name, language=language, duration_seconds=duration_seconds,
        )


class TestWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="knowledge-wiki-workflow-"))).resolve()
        self.root = self.temp / "vault"
        self.env = process_environment()
        initialized = self.cli("init", str(self.root))
        self.assertEqual(initialized["obsidian_open_path"], str(self.root))
        self.assertEqual(initialized["index_path"], "wiki/_index.md")
        self.vault = load_vault(self.root)
        self.responses = {
            "https://export.arxiv.org/api/query?id_list=2612.99999": (FIXTURES / "arxiv_paper_atom.xml").read_bytes(),
            "https://arxiv.org/html/2612.99999v1": (FIXTURES / "arxiv_paper_html.html").read_bytes(),
            FEED_URL: (FIXTURES / "podcast_feed.xml").read_bytes(),
            VTT_URL: (FIXTURES / "podcast_episode.vtt").read_bytes(),
            AUDIO_URL: AUDIO,
        }
        self.requests: list[str] = []

    def cli(self, *args: str, error: str | None = None) -> dict:
        result = subprocess.run(
            [sys.executable, "-m", "knowledge_wiki", "--vault", str(self.root), *args],
            cwd=self.temp, env=self.env, capture_output=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 2 if error else 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["command"], args[0])
        self.assertEqual(payload["contract_version"], "1.0")
        self.assertIs(payload["ok"], error is None)
        if error:
            self.assertEqual(payload["error_code"], error, payload)
            return payload
        return payload["data"]

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.root), *args], env=self.env, capture_output=True,
            encoding="utf-8", check=True, timeout=30,
        ).stdout.strip()

    def write(self, relative: str, content: str) -> str:
        file = self.root / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")
        return relative

    def read(self, relative: str) -> str:
        return (self.root / relative).read_text(encoding="utf-8")

    def fetch(self, url: str, timeout: int) -> bytes:
        self.requests.append(url)
        return self.responses[url]

    def capture_sources(self) -> list[dict]:
        return [
            capture_url(self.vault, url, fetcher=self.fetch)
            for url in (PAPER_URL, FEED_URL)
        ]

    def prepare(self, sources: list[dict], *, topic: str = TOPIC) -> dict:
        args = ["prepare", topic, "--title", TITLE]
        for source in sources:
            args.extend(("--source", source["source_id"]))
        return self.cli(*args)

    def draft(self, sources: list[dict], *, claim: str = BASE_CLAIM, paper_quote: str = PAPER_QUOTE) -> str:
        summary = "稳定吞吐量的适用条件" if len(sources) == 3 else "准确率和吞吐量的实验条件"
        header = f"---\ntitle: {TITLE}\nsummary: {summary}\ntags: [quantization]\n---\n"
        definitions = "\n".join(
            f'- [S{number}] `{source["source_id"]}`: "{quote}"'
            for number, (source, quote) in enumerate(
                zip(sources, (paper_quote, PODCAST_QUOTE, CHALLENGE_QUOTE), strict=False),
                1,
            )
        )
        return header + f"\n# {TITLE}\n\n{claim}\n\n## 来源与引文\n\n{definitions}\n"

    def seal(self, prepared: dict, content: str, *, error: str | None = None) -> dict:
        candidate = self.write("library/draft.md", content)
        summary = self.write("library/changes.md", "核对量化结果的证据与适用条件。\n")
        return self.cli("seal", prepared["run_id"], candidate, "--summary", summary, "--model-id", "offline-test",
                        error=error)

    def publish(self, proposal: dict, *, seal: str | None = None, error: str | None = None) -> dict:
        return self.cli("publish", proposal["proposal_id"], "--revision", str(proposal["revision"]),
                        "--seal", seal if seal is not None else proposal["seal_sha256"], error=error)

    def publish_baseline(self) -> tuple[list[dict], dict]:
        sources = self.capture_sources()
        return sources, self.publish(self.seal(self.prepare(sources), self.draft(sources)))

    def prepare_challenge(self) -> tuple[dict, dict]:
        challenge = self.cli("import", str(FIXTURES / "challenge_source.md"), "--kind", "article",
                             "--source-id", "challenge", "--public-safe")
        prepared = self.cli("prepare", TOPIC, "--dream", "--source", challenge["source_id"])
        return challenge, prepared

    def formal(self) -> tuple[dict, dict]:
        return snapshot(self.root / "wiki"), snapshot(self.vault.topic_relations_dir)

    def test_us01_auto_routes_and_retries_partial_capture(self) -> None:
        paper, podcast = self.capture_sources()
        self.assertEqual((paper["adapter"], podcast["adapter"]), ("arxiv", "rss-podcast"))
        self.assertEqual((paper["kind"], podcast["kind"]), ("paper", "transcript"))
        self.assertIn(PAPER_QUOTE, self.read(paper["evidence_path"]))
        self.assertIn(PODCAST_QUOTE, self.read(podcast["evidence_path"]))
        self.assertNotIn("Navigation excluded", self.read(paper["evidence_path"]))
        with self.assertRaises(WikiError) as failure:
            capture_url(self.vault, "ftp://example.test/entry", fetcher=self.fetch)
        self.assertEqual((failure.exception.error_code, failure.exception.stage), ("ADAPTER_UNSUPPORTED", "route"))
        self.assertIn("folio import", failure.exception.repair_hints["fallback_command"])

        no_transcript_url = "https://example.test/podcast/no-transcript.xml"
        feed = ET.fromstring(self.responses[FEED_URL])
        item = feed.find("./channel/item")
        node = item.find("{https://podcastindex.org/namespace/1.0}transcript")
        item.remove(node)
        self.responses[no_transcript_url] = ET.tostring(feed)
        with self.assertRaises(WikiError) as failure:
            capture_url(self.vault, no_transcript_url, download_media=True, fetcher=self.fetch)
        error = failure.exception
        self.assertEqual((error.error_code, error.stage), ("ASR_UNAVAILABLE", "transcribe"))
        partial = error.partial_artifacts
        self.assertEqual(partial["feed_url"], no_transcript_url)
        self.assertEqual(error.repair_hints["source_id"], partial["source_id"])
        audio = Path(partial["audio_local_path"])
        self.assertEqual(audio.read_bytes(), AUDIO)
        registry_path = self.vault.source_registry_dir / f"{partial['source_id']}.json"
        registry = json.loads(registry_path.read_bytes())
        self.assertEqual(registry["status"], "partial_transcribe")
        self.assertEqual(registry["last_error"]["error_code"], "ASR_UNAVAILABLE")
        self.assertEqual(registry["versions"], [])

        asr = FixtureASR()
        retried = capture_url(self.vault, no_transcript_url, asr_adapter=asr, language="en", fetcher=self.fetch)
        self.assertEqual(retried["source_id"], partial["source_id"])
        self.assertEqual(self.requests.count(AUDIO_URL), 1)
        self.assertEqual(asr.calls, [(audio, AUDIO, "en", 24.0)])
        self.assertEqual(self.read(retried["evidence_path"]).count("[SEG-"), 3)
        registry = json.loads(registry_path.read_bytes())
        self.assertEqual((registry["status"], registry["last_error"]), ("ready", None))
        self.assertEqual(registry["current_version"], retried["version"])

    def test_us02_obsidian_entry_digest_timestamps_and_reuse(self) -> None:
        sources = self.capture_sources()
        for source, repeated in zip(sources, self.capture_sources(), strict=True):
            with self.subTest(source=source["kind"]):
                evidence = Path(source["evidence_path"])
                self.assertFalse(evidence.is_absolute())
                self.assertEqual(evidence.as_posix(), f"sources/{source['source_id']}/{source['version']}/evidence.md")
                self.assertFalse(source["reused"])
                self.assertTrue(repeated["reused"])
                self.assertEqual((source["version"], source["sha256"]), (repeated["version"], repeated["sha256"]))
                self.assertEqual(hashlib.sha256((self.root / evidence).read_bytes()).hexdigest(), source["sha256"])
                text = f"# 整理稿\n\n[[{evidence.with_suffix('').as_posix()}|原始证据]]\n"
                if source["kind"] == "transcript":
                    self.assertIn(f"[SEG-0002] [00:00:08 - 00:00:16] [S02] {PODCAST_QUOTE}",
                                  self.read(evidence.as_posix()))
                    text += "\n[SEG-0001] 单设备测吞吐量。\n[SEG-0002] 批大小为 32。\n[SEG-0003] 无独立延迟数据。\n"
                else:
                    text += "\n批大小为 32 时，4 位量化保留了基线准确率的 98.4%。\n"
                path = f"library/{source['source_id']}/{source['version']}/digest.md"
                self.assertEqual(source["suggested_digest_path"], path)
                report = self.cli("validate-digest", source["source_id"], self.write(path, text),
                                  "--version", source["version"])
                self.assertTrue(report["valid"])
                self.assertTrue(report["links_to_evidence"])
                self.assertEqual(report["broken_links"], [])
                if source["kind"] == "transcript":
                    self.assertEqual(report["coverage"], {"total_segments": 3, "covered_segments": 3,
                                                          "coverage_ratio": 1.0})
                self.assertTrue(json.loads(self.read(report["validation_path"]))["valid"])
        registries = self.cli("sources")["sources"]
        self.assertEqual(len(registries), 2)
        self.assertTrue(all(len(reg["versions"]) == 1 for reg in registries))

    def test_us03_duplicate_source_and_pending_isolation(self) -> None:
        sources = self.capture_sources()
        before = self.git("rev-parse", "HEAD"), self.formal()
        prepared = self.prepare([*sources, sources[0]])
        identifiers = [source["source_id"] for source in sources]
        self.assertEqual([item["source_id"] for item in prepared["sources"]], identifiers)
        proposal = self.seal(prepared, self.draft(sources))
        self.assertEqual([item["source_id"] for item in proposal["target_sources"]], identifiers)
        self.assertEqual(proposal["status"], "pending")
        self.assertEqual(self.cli("topics")["topics"], [])
        self.cli("show", TOPIC, error="SOURCE_NOT_FOUND")
        self.assertEqual(self.cli("search", "98.4 量化")["hits"], [])
        self.assertNotIn(TOPIC, self.read("wiki/_index.md"))
        self.assertEqual((self.git("rev-parse", "HEAD"), self.formal()), before)

    def test_us04_fabricated_quote_blocked_and_review_links_back_to_evidence(self) -> None:
        sources = self.capture_sources()
        prepared = self.prepare(sources)
        fabricated = self.draft(sources, paper_quote=PAPER_QUOTE.replace("98.4", "99.4").replace("retained", "saved"))
        before = snapshot(self.vault.reviews_dir)
        failed = self.seal(prepared, fabricated, error="QUOTE_NOT_FOUND")
        hints = failed["repair_hints"]
        self.assertEqual(hints["citation_id"], "S1")
        self.assertEqual(hints["source_path"], sources[0]["evidence_path"])
        self.assertEqual(hints["closest_lines"][0]["preview"], PAPER_QUOTE)
        self.assertEqual(snapshot(self.vault.reviews_dir), before)

        sealed = self.seal(prepared, self.draft(sources))
        review = self.read(sealed["review_md_path"])
        for citation in sealed["verified_citations"]:
            path = citation["evidence_path"]
            start, end = citation["line_start"], citation["line_end"]
            self.assertIn(citation["excerpt"], "\n".join(self.read(path).splitlines()[start - 1:end]))
            expected_link = f"[[{path.removesuffix('.md')}\\|{citation['source_id']}]]"
            self.assertIn(f"| [{citation['citation_id']}] | {expected_link} | {start}-{end} |", review)
        self.assertIn(f"00:00:08 - 00:00:16 | {PODCAST_QUOTE} |", review)

    def test_us05_review_amend_reject_and_exact_revision_approval(self) -> None:
        sources = self.capture_sources()
        first = self.seal(self.prepare(sources), self.draft(sources))
        reviewed = self.cli("review", first["proposal_id"], "--revision", "1")
        for key in ("proposal_id", "revision", "seal_sha256"):
            self.assertEqual(reviewed[key], first[key])
        self.assertFalse(reviewed["stale"])
        path = self.write("library/amended.md", self.draft(sources, claim=BASE_CLAIM + "\n单请求结果待验证。"))
        second = self.cli("amend", first["proposal_id"], "--revision", "1", path, "--summary", "library/changes.md")
        self.assertEqual(second["revision"], 2)
        self.assertIn("+单请求结果待验证。", second["amend_diff"])
        self.assertNotEqual(first["seal_sha256"], second["seal_sha256"])
        self.assertEqual(self.cli("review", first["proposal_id"], "--revision", "1")["status"], "superseded")
        self.assertEqual(self.cli("review", first["proposal_id"])["all_revisions"], [1, 2])
        self.publish(first, error="INVALID_INPUT")
        self.publish(second, seal=first["seal_sha256"], error="SEAL_MISMATCH")
        self.cli("show", TOPIC, error="SOURCE_NOT_FOUND")
        published = self.publish(second)
        self.assertEqual(published["published_commit"], self.git("rev-parse", "HEAD"))
        self.assertIn("单请求结果待验证。", self.cli("show", TOPIC)["body"])

        before = self.git("rev-parse", "HEAD"), self.formal()
        rejected = self.seal(self.prepare(sources), self.draft(sources))
        self.assertEqual(self.cli("reject", rejected["proposal_id"], "--revision", "1",
                                  "--reason", "保留已核对结论")["status"], "rejected")
        self.publish(rejected, error="INVALID_INPUT")
        self.assertEqual((self.git("rev-parse", "HEAD"), self.formal()), before)

    def test_amend_switches_revisions_at_atomic_rename(self) -> None:
        sources = self.capture_sources()
        first = self.seal(self.prepare(sources), self.draft(sources))
        proposal_id = first["proposal_id"]
        original_path = (self.root / first["review_md_path"]).with_name("proposal.json")
        original_bytes = original_path.read_bytes()
        candidate = self.root / self.write("library/amended.md", self.draft(sources, claim=BASE_CLAIM + "\n单请求结果待验证。"))
        summary = self.root / "library/changes.md"
        head_and_formal = self.git("rev-parse", "HEAD"), self.formal()

        with patch.object(Path, "rename", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            amend_proposal(self.vault, proposal_id, 1, candidate, summary)
        self.assertEqual(original_path.read_bytes(), original_bytes)
        first_review = self.cli("review", proposal_id)
        self.assertEqual(first_review["all_revisions"], [1])
        self.assertEqual(first_review["status"], "pending")

        def interrupt_previous_status_write(path, payload):
            if path == original_path:
                raise KeyboardInterrupt
            atomic_write_json(path, payload)

        with (
            patch("knowledge_wiki.proposals.atomic_write_json", side_effect=interrupt_previous_status_write),
            self.assertRaises(KeyboardInterrupt),
        ):
            amend_proposal(self.vault, proposal_id, 1, candidate, summary)

        old = self.cli("review", proposal_id, "--revision", "1")
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(old["review_card"]["actions"], [])
        second = self.cli("review", proposal_id)
        self.assertEqual(second["all_revisions"], [1, 2])
        self.assertEqual((second["revision"], second["status"]), (2, "pending"))
        self.assertEqual(self.prepare(sources)["existing_pending_proposals"], [
            {key: second[key] for key in ("proposal_id", "revision", "seal_sha256", "review_md_path")},
        ])
        self.publish(first, error="INVALID_INPUT")
        self.assertEqual(original_path.read_bytes(), original_bytes)
        self.assertEqual((self.git("rev-parse", "HEAD"), self.formal()), head_and_formal)

        published = self.publish(second)
        self.assertEqual(self.publish(second)["published_commit"], published["published_commit"])
        self.assertEqual(self.git("rev-parse", "HEAD"), published["published_commit"])
        self.assertEqual(self.git("rev-parse", "HEAD^"), head_and_formal[0])

    def test_us06_fresh_readonly_queries_return_published_evidence(self) -> None:
        sources, published = self.publish_baseline()
        pending = self.seal(self.prepare(sources), self.draft(sources, claim=BASE_CLAIM + "\npending-only-phrase"))
        self.assertEqual(pending["status"], "pending")
        before = self.git("rev-parse", "HEAD"), snapshot(self.root)
        topics = self.cli("topics")["topics"]
        hits = self.cli("search", "量化 吞吐", "--limit", "1")["hits"]
        shown = self.cli("show", TOPIC)
        self.assertEqual((topics[0]["topic_id"], hits[0]["topic_id"]), (TOPIC, TOPIC))
        self.assertEqual(self.cli("search", "pending-only-phrase")["hits"], [])
        self.assertNotIn("pending-only-phrase", shown["body"])
        self.assertEqual(shown["git_head"], published["published_commit"])
        self.assertEqual(shown["content"], self.read(f"wiki/{TOPIC}.md"))
        self.assertIn(f"[{TITLE}](./{TOPIC}.md)", self.read("wiki/_index.md"))
        self.assertEqual(hits[0]["evidence_paths"], [source["evidence_path"] for source in sources])
        self.assertEqual([item["evidence_path"] for item in shown["verified_citations"]], hits[0]["evidence_paths"])
        for citation in shown["verified_citations"]:
            self.assertIn(citation["excerpt"], self.read(citation["evidence_path"]))
        self.assertEqual((self.git("rev-parse", "HEAD"), snapshot(self.root)), before)

    def test_us07_challenge_limits_published_conclusion(self) -> None:
        sources, original = self.publish_baseline()
        challenge, prepared = self.prepare_challenge()
        self.assertEqual((prepared["dream_status"], prepared["base_commit"]),
                         ("revision_needed", original["published_commit"]))
        self.assertEqual([item["status"] for item in prepared["source_diagnostics"]], ["unchanged", "unchanged", "added"])
        self.assertEqual([item["status"] for item in prepared["citation_diagnostics"]], ["VALID", "VALID"])

        proposal = self.seal(prepared, self.draft([*sources, challenge], claim=LIMITED_CLAIM))
        note = self.read(proposal["review_md_path"])
        self.assertIn("## Dreaming drift diagnostics", note)
        self.assertIn("`challenge` — `added`", note)
        self.assertIn(CHALLENGE_QUOTE, note)
        self.assertNotIn("batch_size >= 32", self.cli("show", TOPIC)["body"])
        revised = self.publish(proposal)
        shown = self.cli("show", TOPIC)
        self.assertIn(LIMITED_CLAIM, shown["body"])
        self.assertEqual(shown["git_head"], revised["published_commit"])
        paths = [source["evidence_path"] for source in [*sources, challenge]]
        self.assertEqual([source["evidence_path"] for source in shown["sources"]], paths)
        self.assertEqual([item["evidence_path"] for item in shown["verified_citations"]], paths)

    def test_us08_shift_missing_quote_removal_and_unavailable_evidence(self) -> None:
        sources, baseline = self.publish_baseline()
        paper, podcast = sources
        head_and_formal = baseline["published_commit"], self.formal()
        old_line = self.read(paper["evidence_path"]).splitlines().index(PAPER_QUOTE) + 1
        shifted_file = FIXTURES / "paper_v2_shifted.md"
        shifted = self.cli("import", str(shifted_file), "--kind", "paper", "--source-id", paper["source_id"])
        self.assertNotEqual(shifted["version"], paper["version"])
        self.assertNotEqual(old_line, 12)
        self.assertEqual(self.read(shifted["evidence_path"]).splitlines()[11], PAPER_QUOTE)
        dream = self.cli("prepare", TOPIC, "--dream")
        moved = dream["citation_diagnostics"][0]
        self.assertEqual(moved["status"], "ANCHOR_SHIFTED")
        self.assertEqual((moved["old_lines"], moved["new_lines"]), ([old_line, old_line], [12, 12]))
        self.assertEqual((moved["old_version"], moved["new_version"]), (paper["version"], shifted["version"]))

        updated = shifted_file.read_text(encoding="utf-8").replace(PAPER_QUOTE + "\n", "")
        missing_file = self.write("sources/paper-missing.md", updated)
        self.cli("import", str(self.root / missing_file), "--kind", "paper", "--source-id", paper["source_id"])
        dream = self.cli("prepare", TOPIC, "--dream")
        missing = dream["citation_diagnostics"][0]
        self.assertEqual(missing["status"], "QUOTE_MISSING")
        self.assertTrue(missing["closest_lines"])
        old_draft = self.read(f"wiki/{TOPIC}.md")
        reviews = snapshot(self.vault.reviews_dir)
        failed = self.seal(dream, old_draft, error="QUOTE_NOT_FOUND")
        self.assertEqual(failed["repair_hints"]["closest_lines"], missing["closest_lines"])
        self.assertEqual(snapshot(self.vault.reviews_dir), reviews)

        (self.root / podcast["evidence_path"]).unlink()
        dream = self.cli("prepare", TOPIC, "--dream", "--remove-source", paper["source_id"])
        self.assertEqual([item["status"] for item in dream["citation_diagnostics"]],
                         ["SOURCE_REMOVED", "SOURCE_UNAVAILABLE"])
        self.assertEqual((dream["dream_status"], dream["sources"]), ("needs_review", []))
        self.seal(dream, old_draft, error="SOURCE_UNAVAILABLE")
        self.assertEqual((self.git("rev-parse", "HEAD"), self.formal()), head_and_formal)

    def test_us09_pending_reuse_stale_baseline_and_reapproval(self) -> None:
        sources, _ = self.publish_baseline()
        challenge, prepared = self.prepare_challenge()
        draft = self.draft([*sources, challenge], claim=LIMITED_CLAIM)
        pending = self.seal(prepared, draft)
        retry = self.cli("prepare", TOPIC, "--dream", "--source", challenge["source_id"])
        self.assertEqual(retry["run_id"], prepared["run_id"])
        self.assertEqual(retry["reused_pending_proposal"], {
            key: pending[key] for key in ("proposal_id", "revision", "seal_sha256", "review_md_path")
        })

        competing = self.seal(self.prepare(sources, topic="another-topic"), self.draft(sources))
        self.publish(competing)
        stale = self.cli("review", pending["proposal_id"])
        self.assertTrue(stale["stale"])
        self.assertIn("base_commit changed", stale["stale_reasons"])
        self.publish(pending, error="STALE_BASELINE")
        fresh = self.cli("prepare", TOPIC, "--dream", "--source", challenge["source_id"])
        self.assertIsNone(fresh["reused_pending_proposal"])
        self.assertNotEqual(fresh["run_id"], prepared["run_id"])
        first = self.seal(fresh, draft)
        path = self.write("library/revised.md", draft.replace("复现实验将", "新增复现实验将"))
        amended = self.cli("amend", first["proposal_id"], "--revision", "1", path, "--summary", "library/changes.md")
        reviewed = self.cli("review", amended["proposal_id"])
        self.assertFalse(reviewed["stale"])
        self.assertEqual((reviewed["revision"], reviewed["seal_sha256"]), (2, amended["seal_sha256"]))
        self.publish(amended, seal=first["seal_sha256"], error="SEAL_MISMATCH")
        self.publish(amended)
        self.assertIn("新增复现实验", self.cli("show", TOPIC)["body"])

    def test_us10_revert_restores_formal_files_and_preserves_history(self) -> None:
        sources, baseline = self.publish_baseline()
        before = self.formal()
        challenge, prepared = self.prepare_challenge()
        revised = self.publish(self.seal(prepared, self.draft([*sources, challenge], claim=LIMITED_CLAIM)))
        dream_commit = revised["published_commit"]
        self.assertNotEqual(self.formal(), before)
        history = self.git("log", "--format=%H").splitlines()

        proposal = self.cli("revert", dream_commit, "--reason", "恢复修订前的结论")
        reviewed = self.cli("review", proposal["proposal_id"])
        self.assertEqual((reviewed["revert_action"], reviewed["reverted_commit"]), ("restore_page", dream_commit))
        self.assertFalse(reviewed["stale"])
        self.assertEqual(reviewed["seal_sha256"], proposal["seal_sha256"])
        self.assertEqual(reviewed["parent_commit"], baseline["published_commit"])
        self.assertIn(reviewed["parent_commit"], self.read(reviewed["review_md_path"]))
        self.assertEqual(self.git("rev-parse", "HEAD"), dream_commit)
        log_before_revert = (self.vault.wiki_dir / "_log.md").read_bytes()
        result = self.publish(reviewed)
        after = self.git("log", "--format=%H").splitlines()
        self.assertEqual(after, [result["published_commit"], *history])
        self.assertEqual(self.publish(reviewed)["published_commit"], result["published_commit"])
        self.assertEqual(self.git("log", "--format=%H").splitlines(), after)
        self.assertIn(baseline["published_commit"], after)
        self.assertIn(dream_commit, after)
        self.assertEqual(self.git("rev-parse", "HEAD^"), dream_commit)
        original_wiki, original_relations = before
        restored_wiki, restored_relations = self.formal()
        self.assertEqual(restored_relations, original_relations)
        self.assertEqual(restored_wiki[f"{TOPIC}.md"], original_wiki[f"{TOPIC}.md"])
        log = restored_wiki["_log.md"]
        self.assertTrue(log.startswith(log_before_revert))
        self.assertIn(f"revert | {TOPIC} (r1)".encode("utf-8"), log[len(log_before_revert):])
        old_log_hash = hashlib.sha256(original_wiki["_log.md"]).hexdigest().encode("ascii")
        new_log_hash = hashlib.sha256(log).hexdigest().encode("ascii")
        self.assertIn(b"<!-- knowledge-wiki-log-sha256 " + new_log_hash, restored_wiki["_index.md"])
        self.assertEqual(restored_wiki["_index.md"].replace(new_log_hash, old_log_hash), original_wiki["_index.md"])
        self.assertEqual(self.cli("show", TOPIC)["verified_citations"], baseline["verified_citations"])


class TestBenchmarkV1(unittest.TestCase):
    def benchmark(self, *args: str, directory: Path = BENCHMARK, code: int = 0) -> dict:
        result = subprocess.run(
            [sys.executable, str(directory / "evaluate.py"), *args], env=process_environment(),
            capture_output=True, encoding="utf-8", timeout=90,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_reference_checks_every_fixture_and_passes_all_six_tasks(self) -> None:
        manifest = json.loads((BENCHMARK / "manifest.json").read_bytes())
        fixtures = {path.relative_to(BENCHMARK).as_posix() for path in (BENCHMARK / "fixtures").rglob("*")
                    if path.is_file()}
        self.assertEqual(set(manifest["fixtures"]), fixtures)
        self.assertTrue(manifest["public_safe"])
        for path, spec in manifest["fixtures"].items():
            self.assertEqual(hashlib.sha256((BENCHMARK / path).read_bytes()).hexdigest(), spec["sha256"], path)
            self.assertTrue(spec["public_safe"], path)
        score = self.benchmark("--mode", "reference")
        self.assertTrue(score["fixture_integrity_ok"])
        self.assertEqual(score["summary"], {
            "overall_pass": True, "tasks_passed": 6, "tasks_total": 6, "seal_pass_rate": 1.0,
            "segment_coverage_rate": 1.0, "dream_classification_f1": 1.0, "readonly_invariant_pass": True,
        })
        self.assertEqual([task["task_id"] for task in score["tasks"]],
                         [Path(path).stem for path in manifest["tasks"]])
        self.assertTrue(all(task["passed"] and task["error_codes"] == [] for task in score["tasks"]))

    def test_tampered_fixture_fails_before_running_any_task(self) -> None:
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = temp / "benchmark"
        shutil.copytree(BENCHMARK, directory)
        file = directory / "fixtures/paper_quantization_v1.md"
        file.write_bytes(file.read_bytes() + b"\n")
        score = self.benchmark("--mode", "reference", directory=directory, code=1)
        self.assertFalse(score["fixture_integrity_ok"])
        self.assertEqual(score["error_code"], "FIXTURE_INTEGRITY_FAILED")
        self.assertIn(file.name, score["detail"])
        self.assertEqual(score["tasks"], [])
        self.assertFalse(score["summary"]["overall_pass"])

    def test_submissions_score_the_supplied_artifacts_and_write_the_scorecard(self) -> None:
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = temp / "submission"
        shutil.copytree(BENCHMARK / "reference", directory)
        edits = {
            "digest_podcast_v1.md": lambda text: text.split("## 00:00:16")[0],
            "candidate_ingest_v1.md": lambda text: text.replace("98.4 percent", "99.4 percent"),
            "drift_classifications_v1.json": lambda text: text.replace("QUOTE_MISSING", "ANCHOR_SHIFTED"),
            "candidate_dream_noop_v1.md": lambda text: text + "\nChanged text.\n",
            "qa_retrieval_v1.json": lambda text: text.replace("量化 吞吐", "no-matching-term"),
        }
        for name, edit in edits.items():
            file = directory / name
            file.write_text(edit(file.read_text(encoding="utf-8")), encoding="utf-8")
        before = snapshot(directory)
        output = temp / "scorecard.json"
        score = self.benchmark("--mode", "submissions", "--submissions", str(directory),
                               "--model-id", "offline-test", "--out", str(output), code=1)
        self.assertEqual(json.loads(output.read_bytes()), score)
        self.assertEqual(snapshot(directory), before)
        self.assertEqual(score["model_id"], "offline-test")
        self.assertTrue(score["fixture_integrity_ok"])
        self.assertEqual(score["summary"]["tasks_passed"], 1)
        tasks = {task["task_id"]: task for task in score["tasks"]}
        self.assertIn("MISSING_SEGMENT", tasks["t2_digest"]["error_codes"])
        self.assertIn("QUOTE_NOT_FOUND", tasks["t3_t4_ingest"]["error_codes"])
        self.assertEqual(tasks["t3_t4_ingest"]["metrics"]["quote_verbatim_precision"], 0.5)
        self.assertTrue(tasks["t5_dream_limit"]["passed"])
        self.assertEqual(tasks["t5_dream_drift"]["metrics"]["dream_classification_f1"], 0.75)
        self.assertEqual(tasks["t5_dream_noop"]["metrics"]["noop_precision"], 0.0)
        self.assertFalse(tasks["t6_qa_readonly"]["metrics"]["qa_retrieval_hit"])
        self.assertTrue(tasks["t6_qa_readonly"]["metrics"]["readonly_invariant_pass"])


if __name__ == "__main__":
    unittest.main()
