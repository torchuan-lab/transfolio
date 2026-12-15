"""Offline unit tests for YouTube, enhanced Podcast (Xiaoyuzhou + RSS discovery), Web Article, and Local PDF adapters."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import URLError

from knowledge_wiki.adapters.base import safe_http_download
from knowledge_wiki.adapters.pdf import extract_pdf_document
from knowledge_wiki.adapters.rss_podcast import (
    _discover_rss_link,
    _parse_rss_episodes,
    _rss_url,
)
from knowledge_wiki.adapters.web_article import web_article_source_id
from knowledge_wiki.adapters.youtube import (
    _pick_ytdlp_subtitles,
    extract_youtube_video_id,
    parse_youtube_xml_captions,
)
from knowledge_wiki.asr import TranscriptDocument, TranscriptSegment
from knowledge_wiki.capture import capture_url, import_local_file
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.vault import init_vault, load_vault, sha256_bytes


def _build_minimal_pdf(text_lines: list[str]) -> bytes:
    """Construct a valid minimal single-page PDF 1.4 containing real Type1 Helvetica text."""
    ops = ["BT", "/F1 12 Tf", "72 720 Td"]
    for idx, line in enumerate(text_lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx > 0:
            ops.append("0 -18 Td")
        ops.append(f"({escaped}) Tj")
    ops.append("ET")
    stream = ("\n".join(ops) + "\n").encode("latin-1")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        b"5 0 obj\n<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"endstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


class _StubASR:
    name = "stub-qwen3-asr"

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
            language=language if language != "auto" else "zh",
            duration_seconds=duration_seconds,
            segments=[
                TranscriptSegment(id=1, start=0.0, end=12.0, text="欢迎收听本期 AI 播客，我们讨论本地小模型推理。"),
                TranscriptSegment(id=2, start=12.0, end=25.0, text="在 9B 规模上，任务边界清晰比参数量更关键。"),
            ],
        )


class _DownloadResponse(BytesIO):
    def __init__(self, body: bytes, *, headers: dict[str, str], status: int = 200):
        super().__init__(body)
        self.headers = headers
        self.status = status
        self.read_sizes = []

    def read1(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return super().read1(size)


class TestExtendedAdapters(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        home = self.root / "home"
        home.mkdir()
        cfg = home / ".gitconfig"
        cfg.write_text("[user]\n\tname = Adapter Tester\n\temail = adapter@example.test\n", encoding="utf-8")
        self._old_env = dict(os.environ)
        os.environ["HOME"] = str(home)
        os.environ["GIT_CONFIG_GLOBAL"] = str(cfg)
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        self.vault_dir = self.root / "vault"
        self.attach_dir = self.root / "attachments"
        init_vault(self.vault_dir, attachments_dir=self.attach_dir)
        self.vault = load_vault(self.vault_dir)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def test_rss_and_discovery_reject_file_urls_before_fetch(self) -> None:
        self.assertEqual(_rss_url("https://pod.example/feed.xml", "file:///etc/hosts"), "")
        self.assertIsNone(_discover_rss_link(
            '<link rel="alternate" type="application/rss+xml" href="file:///etc/hosts">',
            "https://pod.example/",
        ))
        feed = b'''<rss xmlns:podcast="https://podcastindex.org/namespace/1.0"><channel><title>Safe</title><item>
          <title>Episode</title><guid>safe-1</guid><enclosure url="file:///etc/hosts" type="audio/mpeg"/>
          <podcast:transcript url="file:///etc/hosts" type="text/vtt"/>
        </item></channel></rss>'''
        _, episodes = _parse_rss_episodes(feed, base_url="https://pod.example/feed.xml")
        self.assertEqual(episodes[0]["transcript_urls"], [])
        self.assertEqual(episodes[0]["audio_url"], "")

    def test_safe_audio_download_streams_and_publishes_only_complete_files(self) -> None:
        path = self.root / "download" / "episode.mp3"
        url = "https://8.8.8.8/episode.mp3"
        data = b"audio" * 32_000
        response = _DownloadResponse(data, headers={"Content-Length": str(len(data))})
        opener = Mock()
        opener.open.return_value = response
        with patch("knowledge_wiki.adapters.base.build_safe_http_opener", return_value=opener):
            self.assertEqual(safe_http_download(url, path, timeout=12), path)
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(response.read_sizes, [64 * 1024] * 4)
            self.assertEqual(opener.open.call_args.kwargs["timeout"], 12)
            for failed_response in (
                _DownloadResponse(b"too much audio", headers={}),
                _DownloadResponse(b"cut", headers={"Content-Length": "8"}),
                _DownloadResponse(b"range", headers={"Content-Range": "bytes 0-4/80"}, status=206),
            ):
                opener.open.return_value = failed_response
                with self.assertRaises(OSError):
                    safe_http_download(url, path, max_bytes=8)
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(list(path.parent.iterdir()), [path])

            def interrupt(_message):
                raise KeyboardInterrupt

            opener.open.return_value = _DownloadResponse(b"audio", headers={})
            with self.assertRaises(KeyboardInterrupt):
                safe_http_download(url, path, progress_fn=interrupt)
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual(path.read_bytes(), data)

            opener.reset_mock()
            for blocked in ("file:///etc/hosts", "http://127.0.0.1/episode.mp3"):
                with self.subTest(blocked=blocked), self.assertRaises(URLError):
                    safe_http_download(blocked, path)
            opener.open.assert_not_called()

    def test_podcast_audio_cache_survives_asr_and_persistence_failures(self) -> None:
        url = "https://podcast.example.test/feed.xml"
        feed = b'''<rss><channel><title>Podcast</title><item><title>Episode</title><guid>one</guid>
          <enclosure url="https://media.example.test/audio.mp3" type="audio/mpeg"/>
        </item></channel></rss>'''
        data = b"downloaded podcast audio"

        def download(_url, destination, **_options):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            return destination

        with (patch("knowledge_wiki.adapters.rss_podcast.default_http_get", return_value=feed),
              patch("knowledge_wiki.adapters.rss_podcast.safe_http_download", side_effect=download) as download_mock):
            adapter = _StubASR()
            with (patch.object(adapter, "transcribe", side_effect=WikiError(ErrorCode.ASR_FAILED, "interrupted", stage="asr")),
                  self.assertRaises(WikiError) as caught):
                capture_url(self.vault, url, asr_adapter=adapter)
            path = Path(caught.exception.partial_artifacts["audio_local_path"])
            self.assertEqual(path.parent.parent, self.attach_dir.resolve() / ".asr-cache")
            self.assertEqual(path.read_bytes(), data)

            with (patch("knowledge_wiki.capture._persist_capture_payload", side_effect=OSError("disk full")),
                  self.assertRaisesRegex(OSError, "disk full")):
                capture_url(self.vault, url, asr_adapter=adapter)
            self.assertEqual(path.read_bytes(), data)

            result = capture_url(self.vault, url, asr_adapter=adapter)
            self.assertFalse(path.exists())
            download_mock.assert_called_once()
            metadata_path = (self.vault_dir / result["evidence_path"]).with_name("metadata.json")
            metadata = json.loads(metadata_path.read_text())
            self.assertEqual(metadata["attachments"], [])
            self.assertEqual(metadata["details"]["asr_input"], {
                "kind": "audio", "retained": False, "sha256": sha256_bytes(data), "size_bytes": len(data),
            })

            retained = self.attach_dir / "podcasts" / path.name
            self.assertTrue(capture_url(self.vault, url, asr_adapter=adapter, download_media=True)["reused"])
            self.assertTrue(capture_url(self.vault, url, asr_adapter=adapter)["reused"])
            self.assertEqual(retained.read_bytes(), data)
            attachment, = json.loads(metadata_path.read_text())["attachments"]
            self.assertEqual(attachment["relative_path"], f"podcasts/{path.name}")
            self.assertEqual(download_mock.call_count, 2)

    def test_youtube_audio_cache_reuses_failed_download_and_preserves_retained_audio(self) -> None:
        url = "https://www.youtube.com/watch?v=noCap123456"
        player = {"videoDetails": {"videoId": "noCap123456", "title": "Long video", "lengthSeconds": "3600"}}
        data = b"downloaded YouTube audio"

        def download(_url, video_id, directory):
            path = directory / "youtube" / f"{video_id}.m4a"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return path

        with (patch("knowledge_wiki.adapters.youtube._fetch_innertube_player", return_value=player),
              patch("knowledge_wiki.adapters.youtube.default_http_get", return_value=b""),
              patch("knowledge_wiki.adapters.youtube._ytdlp_py_extract_info", return_value=None),
              patch("knowledge_wiki.adapters.youtube._ytdlp_py_download_audio", side_effect=download) as download_mock):
            adapter = _StubASR()
            with (patch.object(adapter, "transcribe", side_effect=WikiError(ErrorCode.ASR_FAILED, "interrupted", stage="asr")),
                  self.assertRaises(WikiError) as caught):
                capture_url(self.vault, url, asr_adapter=adapter)
            path = Path(caught.exception.partial_artifacts["audio_local_path"])
            self.assertEqual(path.read_bytes(), data)

            result = capture_url(self.vault, url, asr_adapter=adapter)
            download_mock.assert_called_once()
            self.assertFalse(path.exists())
            metadata_path = (self.vault_dir / result["evidence_path"]).with_name("metadata.json")
            metadata = json.loads(metadata_path.read_text())
            self.assertEqual(metadata["attachments"], [])
            self.assertEqual(metadata["details"]["asr_input"]["sha256"], sha256_bytes(data))

            retained = self.attach_dir / "youtube" / path.name
            self.assertTrue(capture_url(self.vault, url, asr_adapter=adapter, download_media=True)["reused"])
            self.assertTrue(capture_url(self.vault, url, asr_adapter=adapter)["reused"])
            self.assertEqual(retained.read_bytes(), data)
            self.assertEqual(download_mock.call_count, 2)

    def test_youtube_url_parsing_and_watch_page_json3_capture(self) -> None:
        self.assertEqual(extract_youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s"), "dQw4w9WgXcQ")
        self.assertEqual(extract_youtube_video_id("https://youtu.be/dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertEqual(extract_youtube_video_id("https://www.youtube.com/live/dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertEqual(extract_youtube_video_id("https://youtube.com/shorts/dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertIsNone(extract_youtube_video_id("https://example.com/watch?v=dQw4w9WgXcQ"))

        player_json = {
            "videoDetails": {
                "videoId": "abcDEF12345",
                "title": "Deep Dive: Local Agent Distillation",
                "author": "AI Systems Channel",
                "lengthSeconds": "120",
            },
            "microformat": {"playerMicroformatRenderer": {"publishDate": "2026-03-10"}},
            "captions": {
                "playerCaptionsTracklistRenderer": {
                    "captionTracks": [
                        {
                            "baseUrl": "https://www.youtube.com/api/timedtext?v=abcDEF12345&lang=en&kind=asr",
                            "languageCode": "en",
                            "kind": "asr",
                        },
                        {
                            "baseUrl": "https://www.youtube.com/api/timedtext?v=abcDEF12345&lang=en",
                            "languageCode": "en",
                        },
                    ]
                }
            },
        }
        watch_html = f"<html><script>var ytInitialPlayerResponse = {json.dumps(player_json)};</script></html>".encode("utf-8")
        json3 = json.dumps(
            {
                "events": [
                    {"tStartMs": 1000, "dDurationMs": 4000, "segs": [{"utf8": "Manual subtitles beat ASR."}]},
                    {"tStartMs": 5500, "dDurationMs": 3500, "segs": [{"utf8": "Batch size 32 preserves accuracy."}]},
                ]
            }
        ).encode("utf-8")

        def fake_fetch(url: str, _timeout: int) -> bytes:
            if "watch?v=abcDEF12345" in url:
                return watch_html
            # Must pick manual track (without kind=asr) with fmt=json3.
            self.assertNotIn("kind=asr", url)
            self.assertIn("fmt=json3", url)
            return json3

        res = capture_url(self.vault, "https://youtu.be/abcDEF12345", fetcher=fake_fetch)
        self.assertEqual(res["adapter"], "youtube")
        self.assertEqual(res["source_id"], "youtube-abcDEF12345")
        self.assertEqual(res["kind"], "transcript")
        ev_text = (self.vault_dir / res["evidence_path"]).read_text(encoding="utf-8")
        self.assertIn("Manual subtitles beat ASR.", ev_text)
        self.assertIn("[SEG-0001]", ev_text)

    def test_youtube_without_captions_fails_resumably_with_asr_unavailable(self) -> None:
        player_json = {
            "videoDetails": {"videoId": "noCap123456", "title": "Uncaptioned Talk", "author": "Lab", "lengthSeconds": "90"},
        }
        watch_html = f"<html><script>var ytInitialPlayerResponse = {json.dumps(player_json)};</script></html>".encode("utf-8")

        with self.assertRaises(WikiError) as ctx:
            capture_url(self.vault, "https://www.youtube.com/watch?v=noCap123456", fetcher=lambda _u, _t: watch_html)
        self.assertEqual(ctx.exception.error_code, ErrorCode.ASR_UNAVAILABLE)
        self.assertEqual(ctx.exception.partial_artifacts["source_id"], "youtube-noCap123456")

    def test_youtube_auto_caption_prefers_orig_and_timedtext_xml_parser_works(self) -> None:
        info = {
            "language": "en-US",
            "subtitles": {},
            "automatic_captions": {
                "en": [{"ext": "json3", "url": "https://yt.example/en.json3"}],
                "en-orig": [{"ext": "vtt", "url": "https://yt.example/en-orig.vtt"}],
            },
        }
        cands = _pick_ytdlp_subtitles(info, language="auto")
        self.assertEqual(cands[0][0], "en-orig")
        self.assertEqual(cands[1][0], "en")

        timedtext_xml = (
            '<?xml version="1.0" encoding="utf-8" ?>'
            '<timedtext format="3"><body>'
            '<p t="0" d="4000"><s>Coding</s><s> is solved.</s></p>'
            '<p t="3730000" d="10000"><s>Final thoughts on local agents.</s></p>'
            "</body></timedtext>"
        )
        doc = parse_youtube_xml_captions(timedtext_xml, language="en", duration_seconds=3740.0)
        self.assertEqual(len(doc.segments), 2)
        self.assertEqual(doc.segments[0].text, "Coding is solved.")
        self.assertEqual(doc.segments[0].start, 0.0)
        self.assertEqual(doc.segments[0].end, 4.0)
        self.assertEqual(doc.segments[1].start, 3730.0)
        self.assertEqual(doc.segments[1].end, 3740.0)

    def test_xiaoyuzhou_episode_capture_and_rss_html_autodiscovery(self) -> None:
        next_data = {
            "props": {
                "pageProps": {
                    "episode": {
                        "eid": "67890abcdef",
                        "title": "第 18 期：本地模型与个人知识库",
                        "duration": 25,
                        "pubDate": "2026-05-01T10:00:00Z",
                        "shownotes": "<p>讨论本地 9B 模型的边界。</p>",
                        "podcast": {"title": "系统工程漫谈"},
                        "enclosure": {"url": "https://media.xyzcdn.net/ep18.m4a"},
                    }
                }
            }
        }
        xyz_html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script></html>'.encode("utf-8")
        responses = {
            "https://www.xiaoyuzhoufm.com/episode/67890abcdef": xyz_html,
            "https://media.xyzcdn.net/ep18.m4a": b"fake-m4a-audio-bytes",
        }

        def fake_fetch(url: str, _timeout: int) -> bytes:
            return responses[url]

        # Without ASR -> resumable ASR_UNAVAILABLE.
        with self.assertRaises(WikiError) as ctx:
            capture_url(self.vault, "https://www.xiaoyuzhoufm.com/episode/67890abcdef", download_media=True, fetcher=fake_fetch)
        self.assertEqual(ctx.exception.error_code, ErrorCode.ASR_UNAVAILABLE)
        self.assertEqual(ctx.exception.partial_artifacts["source_id"], "xyz-67890abcdef")

        # With ASR -> succeeds and reuses audio.
        res = capture_url(
            self.vault,
            "https://www.xiaoyuzhoufm.com/episode/67890abcdef",
            asr_adapter=_StubASR(),
            fetcher=fake_fetch,
        )
        self.assertEqual(res["adapter"], "rss-podcast")
        self.assertEqual(res["source_id"], "xyz-67890abcdef")
        ev_text = (self.vault_dir / res["evidence_path"]).read_text(encoding="utf-8")
        self.assertIn("在 9B 规模上", ev_text)

        # HTML podcast show page auto-discovers <link rel="alternate" type="application/rss+xml">.
        show_html = b'<html><head><link rel="alternate" type="application/rss+xml" href="/feed.xml" /></head></html>'
        feed_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:podcast="https://podcastindex.org/namespace/1.0">
  <channel><title>Indie Show</title>
    <item>
      <title>Ep 1</title><guid>indie-1</guid>
      <podcast:transcript url="https://indie.example/ep1.vtt" type="text/vtt" language="en"/>
    </item>
  </channel>
</rss>"""
        vtt = b"WEBVTT\n\n00:00:00.000 --> 00:00:05.000\nRSS auto-discovery succeeded cleanly.\n"
        disc_map = {
            "https://indie.example/podcast/": show_html,
            "https://indie.example/feed.xml": feed_xml,
            "https://indie.example/ep1.vtt": vtt,
        }
        res_disc = capture_url(self.vault, "https://indie.example/podcast/", fetcher=lambda u, _t: disc_map[u])
        self.assertEqual(res_disc["adapter"], "rss-podcast")
        self.assertIn("RSS auto-discovery succeeded cleanly.", (self.vault_dir / res_disc["evidence_path"]).read_text(encoding="utf-8"))

    def test_web_article_html_markdown_direct_pdf_and_short_page_guard(self) -> None:
        article_html = b"""<!doctype html>
<html>
<head>
  <title>Site Title</title>
  <meta property="og:title" content="First Principles of Local Knowledge Graphs" />
  <meta name="author" content="Grace Hopper" />
  <meta property="article:published_time" content="2026-06-15" />
  <link rel="canonical" href="https://blog.example.org/local-kg" />
</head>
<body>
  <nav>Menu Home About Pricing</nav>
  <article>
    <h1>First Principles of Local Knowledge Graphs</h1>
    <p>Plain Markdown files with Git history keep personal research inspectable for decades.</p>
    <h2>Core Invariant</h2>
    <blockquote>Never let unverified drafts overwrite published notes.</blockquote>
    <ul><li>Deterministic verification beats prompt-only wishes.</li></ul>
  </article>
  <footer>Copyright 2026</footer>
</body></html>"""

        res = capture_url(self.vault, "https://blog.example.org/local-kg", fetcher=lambda _u, _t: article_html)
        self.assertEqual(res["adapter"], "web-article")
        self.assertEqual(res["kind"], "article")
        self.assertEqual(res["title"], "First Principles of Local Knowledge Graphs")
        ev = (self.vault_dir / res["evidence_path"]).read_text(encoding="utf-8")
        self.assertIn("Plain Markdown files with Git history", ev)
        self.assertIn("> Never let unverified drafts overwrite published notes.", ev)
        self.assertNotIn("Menu Home About Pricing", ev)
        self.assertNotIn("Copyright 2026", ev)

        # Direct web PDF link routed through web-article adapter.
        pdf_bytes = _build_minimal_pdf([
            "Web Hosted Technical Report on Quantization",
            "Four-bit quantization maintains 98.4 percent accuracy under batch size 32.",
        ])
        res_pdf = capture_url(
            self.vault,
            "https://files.example.org/reports/quant-2026.pdf",
            download_media=True,
            fetcher=lambda _u, _t: pdf_bytes,
        )
        self.assertEqual(res_pdf["adapter"], "web-article")
        self.assertEqual(res_pdf["kind"], "paper")
        ev_pdf = (self.vault_dir / res_pdf["evidence_path"]).read_text(encoding="utf-8")
        self.assertIn("## Page 1", ev_pdf)
        self.assertIn("98.4 percent accuracy", ev_pdf)

        # Empty / login-wall HTML must fail cleanly instead of saving junk.
        with self.assertRaises(WikiError) as ctx:
            capture_url(self.vault, "https://paywall.example.org/secret", fetcher=lambda _u, _t: b"<html><body><p>Sign in</p></body></html>")
        self.assertEqual(ctx.exception.error_code, ErrorCode.FETCH_FAILED)

    def test_x_status_captures_rendered_article(self) -> None:
        canonical = "https://x.com/0xResearch/status/12345"
        article_html = b"""<!doctype html><html lang="en"><head>
<meta property="og:url" content="https://x.com/0xResearch/status/12345">
<meta property="og:title" content="Research Team on X: &quot;Local AI at Work&quot; / X">
<meta property="article:published_time" content="2026-12-06T15:39:46.000Z">
</head><body>
<article>
  <h1 data-article-part="title">Local AI at Work</h1>
  <div data-article-part="byline">7 min read</div>
  <div data-article-part="body">
    <div data-article-body-html="" lang="en-US">
      <p>Measure the <em>actual outcome</em>, including each test case's cost and quality.</p>
      <div><h3>Evaluation</h3><blockquote>Keep the benchmark independent.</blockquote></div>
      <ul><li>Capture the relevant traces.</li><li>Rerun the same tests.</li></ul>
    </div>
    <figure><video></video><figcaption>Video interface text.</figcaption></figure>
    <div data-article-body-html="">
      <p>Verify the evidence<br>before publishing.</p>
    </div>
    <p>End of article controls.</p>
  </div>
</article>
<article>
  <h1 data-article-part="title">Unrelated reply headline</h1>
  <div data-article-part="body">
    <div data-article-body-html=""><p>Unrelated reply body.</p></div>
  </div>
</article>
</body></html>"""
        for url in (
            f"{canonical}?s=46",
            "https://x.com/i/status/12345",
            "https://mobile.twitter.com/0xResearch/status/12345",
        ):
            with self.subTest(url=url):
                urls_fetched = []

                def fetch(raw_url, timeout, urls_fetched=urls_fetched, article_html=article_html):
                    urls_fetched.append(raw_url)
                    return article_html

                result = capture_url(self.vault, url, fetcher=fetch)
                metadata = json.loads((self.vault_dir / result["metadata_path"]).read_text())
                evidence = (self.vault_dir / result["evidence_path"]).read_text()
                self.assertEqual(urls_fetched, [url])
                self.assertEqual(result["kind"], "article")
                self.assertEqual(result["source_id"], web_article_source_id(url))
                self.assertEqual(result["title"], "Local AI at Work")
                self.assertEqual(result["source_language"], "en-US")
                self.assertEqual(metadata["canonical_url"], canonical)
                self.assertEqual(metadata["original_url"], url)
                self.assertEqual(metadata["details"]["author"], "Research Team")
                self.assertEqual(metadata["details"]["published"], "2026-12-06T15:39:46")
                self.assertIn("Measure the actual outcome", evidence)
                self.assertIn("### Evaluation", evidence)
                self.assertIn("> Keep the benchmark independent.", evidence)
                self.assertIn("- Capture the relevant traces.\n\n- Rerun the same tests.", evidence)
                self.assertIn("Verify the evidence before publishing.", evidence)
                self.assertNotIn("Video interface text.", evidence)
                self.assertNotIn("End of article controls.", evidence)
                self.assertNotIn("Unrelated reply", evidence)
                self.assertNotIn("7 min read", evidence)

    def test_x_status_does_not_capture_article_preview_or_wrong_post(self) -> None:
        url = "https://x.com/Research/status/43210"
        headline = b'<h1 data-article-part="title">Local AI at Work</h1>'
        body = (
            b'<div data-article-part="body"><div data-article-body-html="">'
            b'<p>This complete article belongs to a different post.</p></div></div>'
        )
        matching_title = b'<meta property="og:title" content="Research on X: Local AI at Work / X">'
        for candidate in (
            matching_title + headline + b'<p>This long preview is only the introduction to a complete article.</p>'
            + b'<script>const html = \'' + body + b'\';</script>',
            matching_title + b'<meta property="og:url" content="https://x.com/Research/status/3210">'
            + headline + body,
            b'<meta property="og:title" content="Research (@Research) on X">' + headline + body,
            b'<meta property="og:title" content="Local AI at Work (@Research) on X">' + headline + body,
            matching_title + b'<article>' + headline
            + b'<p>This long preview is only the introduction to a complete article.</p></article>'
            + b'<article>' + body + b'</article>',
        ):
            with self.subTest(candidate=candidate):
                article_html = b"<!doctype html><html>" + candidate + b"</html>"
                with self.assertRaises(WikiError) as ctx:
                    capture_url(
                        self.vault,
                        url,
                        fetcher=lambda *_, article_html=article_html: article_html,
                    )
                self.assertEqual(ctx.exception.error_code, ErrorCode.FETCH_FAILED)
                self.assertEqual(ctx.exception.stage, "extract_article")
                self.assertEqual(ctx.exception.repair_hints["failure_category"], "platform_anti_crawl")
                self.assertIn("--source-id", ctx.exception.repair_hints["fallback_command"])

    def test_local_pdf_capture_and_import_plus_stdlib_fallback(self) -> None:
        pdf_path = self.root / "local-distillation-paper.pdf"
        pdf_path.write_bytes(
            _build_minimal_pdf([
                "Local PDF Verification Paper",
                "Page one verifies deterministic line-addressable PDF ingestion into Knowledge Wiki.",
            ])
        )

        # Verify pure-stdlib extractor works even with managed libs disabled.
        stdlib_info = extract_pdf_document(pdf_path, allow_managed_libs=False)
        self.assertEqual(stdlib_info["extractor"], "stdlib")
        self.assertIn("deterministic line-addressable PDF ingestion", stdlib_info["pages"][0][1])

        # Capture directly by local filesystem path.
        res_cap = capture_url(self.vault, str(pdf_path), download_media=True)
        self.assertEqual(res_cap["adapter"], "local-pdf")
        self.assertEqual(res_cap["kind"], "paper")
        self.assertTrue(res_cap["source_id"].startswith("pdf-local-distillation-paper-"))
        ev_text = (self.vault_dir / res_cap["evidence_path"]).read_text(encoding="utf-8")
        self.assertIn("## Page 1", ev_text)
        self.assertIn("deterministic line-addressable PDF ingestion", ev_text)
        self.assertTrue((self.attach_dir / "pdfs" / f"{res_cap['source_id']}.pdf").is_file())

        # Capture via file:// URI deduplicates to exact same version!
        res_uri = capture_url(self.vault, f"file://{pdf_path}")
        self.assertTrue(res_uri["reused"])
        self.assertEqual(res_uri["version"], res_cap["version"])

        # Import via `folio import <file.pdf> --kind paper`.
        res_imp = import_local_file(self.vault, pdf_path, kind="paper", source_id="imported-pdf-paper")
        self.assertEqual(res_imp["source_id"], "imported-pdf-paper")
        self.assertIn("## Page 1", (self.vault_dir / res_imp["evidence_path"]).read_text(encoding="utf-8"))

        # Corrupt non-PDF rejected cleanly.
        bad_pdf = self.root / "broken.pdf"
        bad_pdf.write_text("not really a pdf", encoding="utf-8")
        with self.assertRaises(WikiError) as ctx:
            capture_url(self.vault, str(bad_pdf))
        self.assertEqual(ctx.exception.error_code, ErrorCode.INVALID_INPUT)

    def test_web_article_follows_meta_refresh_redirect_and_guards_loops(self) -> None:
        stub_html = (
            b'<!doctype html><html><head>'
            b'<meta http-equiv="refresh" content="0; url=/essay/local-first">'
            b'</head></html>'
        )
        target_html = (
            b'<!doctype html><html lang="en"><head><title>Local-First Software</title></head>'
            b'<body><article><h1>Local-First Software</h1>'
            b'<p>Local-first software keeps primary user data on the local device with zero cloud lock-in.</p>'
            b'</article></body></html>'
        )
        responses = {
            "https://example.org/local-first/": stub_html,
            "https://example.org/essay/local-first": target_html,
        }
        seen_urls: list[str] = []

        def fake_fetch(url: str, _timeout: int) -> bytes:
            seen_urls.append(url)
            return responses[url]

        res = capture_url(self.vault, "https://example.org/local-first/", fetcher=fake_fetch)
        self.assertEqual(seen_urls, [
            "https://example.org/local-first/",
            "https://example.org/essay/local-first",
        ])
        self.assertEqual(res["source_id"], web_article_source_id("https://example.org/local-first/"))
        self.assertEqual(res["title"], "Local-First Software")
        ev_text = (self.vault_dir / res["evidence_path"]).read_text(encoding="utf-8")
        self.assertIn("zero cloud lock-in", ev_text)
        self.assertIn("https://example.org/essay/local-first", ev_text)

        # Non-HTTP meta-refresh targets and redirect loops must fail cleanly.
        for bad_url, html_bytes in (
            (
                "https://example.org/bad-scheme",
                b'<!doctype html><html><head><meta http-equiv="refresh" content="0; url=file:///etc/passwd"></head></html>',
            ),
            (
                "https://example.org/loop",
                b'<!doctype html><html><head><meta http-equiv="refresh" content="0; url=/loop"></head></html>',
            ),
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(WikiError) as ctx:
                    capture_url(self.vault, bad_url, fetcher=lambda _u, _t, b=html_bytes: b)
                self.assertEqual(ctx.exception.error_code, ErrorCode.FETCH_FAILED)
                self.assertEqual(ctx.exception.stage, "extract_article")


if __name__ == "__main__":
    unittest.main()
