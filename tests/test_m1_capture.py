"""M1 tests for arXiv capture, RSS/Apple Podcasts capture, ASR adapter, and manual import."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from knowledge_wiki.asr import (
    TranscriptDocument,
    TranscriptSegment,
    parse_json3,
    parse_vtt_or_srt,
)
from knowledge_wiki.capture import capture_url, import_local_file
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.vault import init_vault, load_vault

SRC_DIR = Path(__file__).resolve().parents[1] / "src"

SAMPLE_ARXIV_ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2505.17612v1</id>
    <updated>2025-05-25T10:00:00Z</updated>
    <published>2025-05-23T10:00:00Z</published>
    <title>Agent Distillation for Local Small Language Models</title>
    <summary>We distill tool-use trajectories into 7B-9B local models with verifiable feedback.</summary>
    <author><name>Jane Doe</name></author>
    <author><name>John Smith</name></author>
    <link title="pdf" href="http://arxiv.org/pdf/2505.17612v1" rel="related" type="application/pdf"/>
    <category term="cs.CL"/>
    <category term="cs.AI"/>
  </entry>
</feed>
"""

SAMPLE_ARXIV_HTML = b"""<!DOCTYPE html>
<html><head><title>Paper</title><style>body{}</style></head>
<body>
<nav>Ignore Navigation</nav>
<article>
  <h1>1 Introduction</h1>
  <p>Small language models benefit dramatically from scaffold-model co-design and verifiable rewards.</p>
  <h2>2 Experiments</h2>
  <p>Under batch size 32, 4-bit quantization preserves 98.4 percent of pass-at-1 accuracy.</p>
  <p>However, at batch size 1 without chunking, contexts above 16k tokens degrade recall.</p>
</article>
</body></html>
"""

SAMPLE_VTT = """WEBVTT

00:00:01.000 --> 00:00:08.500
[S01]: Welcome to On-Device AI Weekly. Today we examine 9B model compression.

00:00:08.500 --> 00:00:18.000
[S02]: In our benchmarks, 4-bit quantization held steady only when batch size was at least 32.
"""

SAMPLE_RSS_WITH_TRANSCRIPT = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:podcast="https://podcastindex.org/namespace/1.0">
  <channel>
    <title>On-Device AI Weekly</title>
    <item>
      <title>Episode 42: Local 9B Quantization Tradeoffs</title>
      <guid>ep-42-guid</guid>
      <link>https://podcast.example.com/ep42</link>
      <pubDate>Tue, 01 Dec 2026 08:00:00 GMT</pubDate>
      <itunes:duration>00:00:18</itunes:duration>
      <description>Deep dive into quantization and KV cache.</description>
      <enclosure url="https://cdn.example.com/ep42.mp3" type="audio/mpeg" length="12345"/>
      <podcast:transcript url="https://cdn.example.com/ep42.vtt" type="text/vtt" language="en"/>
    </item>
  </channel>
</rss>
"""

SAMPLE_RSS_NO_TRANSCRIPT = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>Systems Cast</title>
    <item>
      <title>Episode 7: Hybrid Attention</title>
      <guid>sys-ep-7</guid>
      <link>https://systems.example.com/ep7</link>
      <pubDate>Tue, 01 Dec 2026 09:00:00 GMT</pubDate>
      <itunes:duration>20</itunes:duration>
      <enclosure url="https://cdn.example.com/ep7.mp3" type="audio/mpeg" length="4096"/>
    </item>
  </channel>
</rss>
"""

SAMPLE_APPLE_LOOKUP = json.dumps(
    {
        "resultCount": 2,
        "results": [
            {
                "wrapperType": "track",
                "collectionId": 123456,
                "collectionName": "Systems Cast",
                "feedUrl": "https://systems.example.com/rss.xml",
            },
            {
                "wrapperType": "podcastEpisode",
                "trackId": 999888,
                "trackName": "Episode 7: Hybrid Attention",
                "episodeGuid": "sys-ep-7",
                "episodeUrl": "https://cdn.example.com/ep7.mp3",
            },
        ],
    }
).encode("utf-8")


class _FakeASRAdapter:
    name = "fake-qwen3-asr"

    def transcribe(
        self,
        audio_path: Path,
        *,
        language: str = "auto",
        duration_seconds: float | None = None,
    ) -> TranscriptDocument:
        assert audio_path.is_file()
        return TranscriptDocument(
            backend=self.name,
            model="Qwen3-ASR-1.7B",
            language=language if language != "auto" else "en",
            duration_seconds=duration_seconds,
            segments=[
                TranscriptSegment(id=1, start=0.0, end=10.0, text="Gated DeltaNet compresses recurrent state.", speaker="S01"),
                TranscriptSegment(id=2, start=10.0, end=20.0, text="Every fourth layer keeps full attention.", speaker="S01"),
            ],
        )


class TestM1Capture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.vault_dir = self.tmp_path / "vault"
        self.attach_dir = self.tmp_path / "attachments"
        init_vault(self.vault_dir, attachments_dir=self.attach_dir)
        self.vault = load_vault(self.vault_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_arxiv_capture_dedup_and_pdf_attachment(self) -> None:
        responses = {
            "https://export.arxiv.org/api/query?id_list=2505.17612": SAMPLE_ARXIV_ATOM,
            "https://arxiv.org/html/2505.17612v1": SAMPLE_ARXIV_HTML,
            "http://arxiv.org/pdf/2505.17612v1": b"%PDF-1.4 fake pdf bytes",
        }

        def fake_fetch(url: str, timeout: int) -> bytes:
            if url not in responses:
                raise RuntimeError(f"Unexpected URL: {url}")
            return responses[url]

        res1 = capture_url(
            self.vault,
            "https://arxiv.org/abs/2505.17612",
            download_media=True,
            fetcher=fake_fetch,
        )
        self.assertEqual(res1["adapter"], "arxiv")
        self.assertEqual(res1["source_id"], "arxiv-2505.17612")
        self.assertFalse(res1["reused"])
        self.assertTrue(res1["public_safe"])
        ev_file = self.vault_dir / res1["evidence_path"]
        self.assertTrue(ev_file.is_file())
        ev_text = ev_file.read_text(encoding="utf-8")
        self.assertIn("batch size 32", ev_text)
        self.assertNotIn("Ignore Navigation", ev_text)
        self.assertTrue((self.attach_dir / "arxiv" / "2505.17612v1.pdf").is_file())

        # Repeat capture with identical content must reuse existing version.
        res2 = capture_url(
            self.vault,
            "https://arxiv.org/abs/2505.17612",
            fetcher=fake_fetch,
        )
        self.assertTrue(res2["reused"])
        self.assertEqual(res1["version"], res2["version"])
        self.assertEqual(res1["sha256"], res2["sha256"])

    def test_arxiv_falls_back_to_official_abs_meta_when_atom_api_fails(self) -> None:
        abs_html = (
            '<html><head>'
            '<meta name="citation_title" content="Fallback Paper Title" />'
            '<meta name="citation_author" content="Doe, Jane" />'
            '<meta name="citation_date" content="2025/05/23" />'
            '<meta name="citation_online_date" content="2025/06/01" />'
            '<meta name="citation_arxiv_id" content="2505.99999" />'
            '<meta name="citation_pdf_url" content="https://arxiv.org/pdf/2505.99999" />'
            '<meta name="citation_abstract" content="Abstract recovered from official /abs/ metadata." />'
            '</head><body><a href="/abs/2505.99999v2">[v2]</a> (cs.CL)</body></html>'
        ).encode("utf-8")

        def fake_fetch(url: str, timeout: int) -> bytes:
            if "export.arxiv.org" in url:
                raise RuntimeError("HTTP Error 403: Forbidden")
            if url == "https://arxiv.org/abs/2505.99999":
                return abs_html
            if url == "https://arxiv.org/html/2505.99999v2":
                return SAMPLE_ARXIV_HTML
            raise RuntimeError(f"Unexpected URL: {url}")

        res = capture_url(self.vault, "https://arxiv.org/abs/2505.99999", fetcher=fake_fetch)
        self.assertEqual(res["source_id"], "arxiv-2505.99999")
        self.assertEqual(res["title"], "Fallback Paper Title")
        self.assertTrue(any("official /abs/ page" in w for w in res["warnings"]))
        ev_text = (self.vault_dir / res["evidence_path"]).read_text(encoding="utf-8")
        self.assertIn("Abstract recovered from official /abs/ metadata.", ev_text)
        self.assertIn("batch size 32", ev_text)

    def test_rss_podcast_capture_with_publisher_vtt(self) -> None:
        responses = {
            "https://podcast.example.com/rss.xml": SAMPLE_RSS_WITH_TRANSCRIPT,
            "https://cdn.example.com/ep42.vtt": SAMPLE_VTT.encode("utf-8"),
        }

        def fake_fetch(url: str, timeout: int) -> bytes:
            return responses[url]

        res = capture_url(self.vault, "https://podcast.example.com/rss.xml", fetcher=fake_fetch)
        self.assertEqual(res["adapter"], "rss-podcast")
        self.assertEqual(res["kind"], "transcript")
        self.assertTrue(res["source_id"].startswith("rss-"))
        self.assertIsNotNone(res["transcript_path"])
        ev_text = (self.vault_dir / res["evidence_path"]).read_text(encoding="utf-8")
        self.assertIn("[SEG-0001] [00:00:01 - 00:00:08] [S01]", ev_text)
        self.assertIn("batch size was at least 32", ev_text)

    def test_apple_podcast_resumable_failure_then_asr_success(self) -> None:
        responses = {
            "https://itunes.apple.com/lookup?id=123456&entity=podcastEpisode&limit=200&country=us": SAMPLE_APPLE_LOOKUP,
            "https://systems.example.com/rss.xml": SAMPLE_RSS_NO_TRANSCRIPT,
            "https://cdn.example.com/ep7.mp3": b"ID3-fake-mp3-audio",
        }

        def fake_fetch(url: str, timeout: int) -> bytes:
            return responses[url]

        apple_url = "https://podcasts.apple.com/us/podcast/systems-cast/id123456?i=999888"

        # Without ASR backend, capture fails with structured stage + repair_hints and persists partial status.
        with self.assertRaises(WikiError) as ctx:
            capture_url(self.vault, apple_url, download_media=True, fetcher=fake_fetch)
        self.assertEqual(ctx.exception.error_code, ErrorCode.ASR_UNAVAILABLE)
        self.assertEqual(ctx.exception.stage, "transcribe")
        self.assertEqual(ctx.exception.partial_artifacts["source_id"], "apple-123456-999888")
        reg = json.loads((self.vault.source_registry_dir / "apple-123456-999888.json").read_text(encoding="utf-8"))
        self.assertEqual(reg["status"], "partial_transcribe")

        # Retrying with an ASR adapter succeeds and reuses the downloaded audio file.
        res = capture_url(
            self.vault,
            apple_url,
            asr_adapter=_FakeASRAdapter(),
            fetcher=fake_fetch,
        )
        self.assertEqual(res["source_id"], "apple-123456-999888")
        self.assertEqual(res["kind"], "transcript")
        reg_after = json.loads((self.vault.source_registry_dir / "apple-123456-999888.json").read_text(encoding="utf-8"))
        self.assertEqual(reg_after["status"], "ready")

    def test_unsupported_url_returns_structured_fallback(self) -> None:
        with self.assertRaises(WikiError) as ctx:
            capture_url(self.vault, "ftp://unknown-platform.example.org/post/123")
        self.assertEqual(ctx.exception.error_code, ErrorCode.ADAPTER_UNSUPPORTED)
        self.assertIn("fallback_command", ctx.exception.repair_hints)

    def test_manual_import_vtt_and_json3_via_cli(self) -> None:
        vtt_file = self.tmp_path / "lecture.vtt"
        vtt_file.write_text(SAMPLE_VTT, encoding="utf-8")

        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_DIR)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "knowledge_wiki",
                "--vault",
                str(self.vault_dir),
                "import",
                str(vtt_file),
                "--kind",
                "transcript",
                "--title",
                "Local Lecture",
                "--lang",
                "en",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["source_id"], "import-lecture")
        self.assertFalse(payload["data"]["public_safe"])
        self.assertTrue((self.vault_dir / payload["data"]["transcript_path"]).is_file())

        # Also verify JSON3 parser directly.
        json3_text = json.dumps(
            {
                "events": [
                    {"tStartMs": 1000, "dDurationMs": 3000, "segs": [{"utf8": "Hello "}, {"utf8": "world"}]},
                    {"tStartMs": 4500, "dDurationMs": 2000, "segs": [{"utf8": "Second line"}]},
                ]
            }
        )
        doc = parse_json3(json3_text, language="en")
        self.assertEqual(len(doc.segments), 2)
        self.assertEqual(doc.segments[0].text, "Hello world")

        # Verify VTT parser handles speaker prefix.
        vtt_doc = parse_vtt_or_srt(SAMPLE_VTT, language="en")
        self.assertEqual(vtt_doc.segments[0].speaker, "S01")

    def test_import_local_markdown_creates_new_version_on_edit(self) -> None:
        note = self.tmp_path / "draft.md"
        note.write_text("# Notes\n\nVersion 1 claim.", encoding="utf-8")
        r1 = import_local_file(self.vault, note, kind="article", source_id="custom-doc")
        note.write_text("# Notes\n\nVersion 2 updated claim.", encoding="utf-8")
        r2 = import_local_file(self.vault, note, kind="article", source_id="custom-doc")
        self.assertNotEqual(r1["version"], r2["version"])
        reg = json.loads((self.vault.source_registry_dir / "custom-doc.json").read_text(encoding="utf-8"))
        self.assertEqual(len(reg["versions"]), 2)
        self.assertEqual(reg["current_version"], r2["version"])

    def test_capture_progress_callback_and_cli_quiet_mode(self) -> None:
        # 1. Python API progress_fn emits all three stages without altering result payload.
        messages: list[str] = []

        def fake_fetcher(url: str, _timeout: int) -> bytes:
            if "export.arxiv.org" in url:
                return SAMPLE_ARXIV_ATOM
            if "/html/" in url:
                return SAMPLE_ARXIV_HTML
            raise RuntimeError(f"Unexpected URL: {url}")

        res = capture_url(
            self.vault,
            "https://arxiv.org/abs/2505.17612",
            fetcher=fake_fetcher,
            progress_fn=messages.append,
        )
        self.assertEqual(res["source_id"], "arxiv-2505.17612")
        self.assertEqual(len(messages), 3)
        self.assertIn("[1/3] Routing via arxiv:", messages[0])
        self.assertIn("[2/3] Fetching and extracting evidence...", messages[1])
        self.assertIn(f"[3/3] Saved {res['source_id']}@{res['version']} (new)", messages[2])

        # 2. CLI local PDF capture emits stage progress on stderr while keeping stdout clean JSON,
        # and TRANSFOLIO_QUIET=1 silences stderr progress.
        pdf_file = self.tmp_path / "sample.pdf"
        pdf_file.write_bytes(
            b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
            b"2 0 obj\n<< /Length 44 >>\nstream\nBT (Deterministic progress test text) Tj ET\nendstream\nendobj\n"
            b"%%EOF\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_DIR)
        env.pop("TRANSFOLIO_QUIET", None)
        proc = subprocess.run(
            [sys.executable, "-m", "knowledge_wiki", "--vault", str(self.vault_dir), "capture", str(pdf_file)],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertIn("[transfolio] [1/3] Routing via local-pdf:", proc.stderr)
        self.assertIn("[transfolio] [3/3] Saved ", proc.stderr)

        env_quiet = dict(env)
        env_quiet["TRANSFOLIO_QUIET"] = "1"
        proc_quiet = subprocess.run(
            [sys.executable, "-m", "knowledge_wiki", "--vault", str(self.vault_dir), "capture", str(pdf_file)],
            capture_output=True,
            text=True,
            env=env_quiet,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc_quiet.returncode, 0, proc_quiet.stderr)
        payload_quiet = json.loads(proc_quiet.stdout)
        self.assertTrue(payload_quiet["ok"])
        self.assertEqual(proc_quiet.stderr.strip(), "")


if __name__ == "__main__":
    unittest.main()
