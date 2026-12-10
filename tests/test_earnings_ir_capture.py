"""Offline acceptance for company IR feeds and structured earnings context."""

from __future__ import annotations

import hashlib
import io
import json
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from knowledge_wiki.capture import capture_url
from knowledge_wiki.cli import main
from knowledge_wiki.earnings import (
    extract_earnings_context,
    normalize_published_date,
)
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.feed_sync import sync_subscriptions
from knowledge_wiki.feeds import (
    add_subscription,
    check_subscriptions,
    inspect_podcast_feed,
    list_episodes,
)
from knowledge_wiki.vault import init_vault, load_vault, run_git

FIXTURES = Path(__file__).parent / "fixtures" / "capture_p1" / "earnings_ir"
RSS_URL = "https://nvidianews.nvidia.com/cats/press_release.xml"
ARTICLE_URL = "https://nvidianews.nvidia.com/news/nvidia-announces-financial-results-for-third-quarter-fiscal-2027"
ARTICLE_CONTEXT = {
    "company": "NVIDIA",
    "ticker": "NVDA",
    "fiscal_period": "Q3 FY2027",
    "event_type": "earnings_release",
    "published_date": "2026-11-17",
}


class TestEarningsContext(unittest.TestCase):
    def test_fixture_manifest_locks_all_files(self) -> None:
        manifest = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))["files"]
        self.assertEqual(set(manifest), {path.name for path in FIXTURES.iterdir()} - {"manifest.json"})
        for name, provenance in manifest.items():
            with self.subTest(name=name):
                self.assertTrue(provenance["origin"])
                self.assertTrue(provenance["sanitization"])
                self.assertEqual(provenance["sha256"], hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest())

    def test_event_and_period_forms(self) -> None:
        cases = [
            ("Tesla Q4 2025 Earnings Call", "earnings_call", "Q4 2025", "Tesla"),
            ("Acme Announces First Quarter 2026 Financial Results", "earnings_release", "Q1 2026", "Acme"),
            ("Acme Reports Third Quarter 2026 Earnings", "earnings_release", "Q3 2026", "Acme"),
            ("Example Systems Reports Full-Year Financial Results for FY2026", "earnings_release", "FY2026", "Example Systems"),
            ("Example Systems Q1 FY 2027 Earnings Release", "earnings_release", "Q1 FY2027", "Example Systems"),
            ("Example Systems FY26 Q2 Earnings Call", "earnings_call", "Q2 FY2026", "Example Systems"),
            ("Example Systems Third Quarter of Fiscal Year 2025 Earnings Release", "earnings_release", "Q3 FY2025", "Example Systems"),
            ("Example Systems Annual Report on Form 10-K for Fiscal Year 2025", "10-k", "FY2025", "Example Systems"),
            ("Example Devices Declares Quarterly Dividend", "ir_release", None, "Example Devices"),
        ]
        for title, event, period, company in cases:
            with self.subTest(title=title):
                context = extract_earnings_context(url="https://investors.example.test/press/announcement", title=title)
                self.assertIsNotNone(context)
                self.assertEqual(context["event_type"], event)
                self.assertEqual(context.get("fiscal_period"), period)
                self.assertEqual(context.get("company"), company)
                self.assertNotIn("published_date", context)
                self.assertNotIn("ticker", context)

    def test_quarterly_filing_uses_filing_date_and_fiscal_year(self) -> None:
        sample = json.loads((FIXTURES / "quarterly-filing.json").read_text(encoding="utf-8"))
        context = extract_earnings_context(
            url=sample["url"], title=sample["title"], metadata=sample["metadata"], body="\n".join(sample["pages"]),
        )
        self.assertEqual(context["event_type"], "10-q")
        self.assertEqual(context["company"], "NVIDIA Corporation")
        self.assertEqual(context["ticker"], "NVDA")
        self.assertEqual(context["fiscal_period"], "Q2 FY2027")
        self.assertEqual(context["published_date"], "2026-08-26")
        without_filing_date = extract_earnings_context(
            url=sample["url"], title=sample["title"], body="\n".join(sample["pages"][:-1]),
        )
        self.assertNotIn("published_date", without_filing_date)

    def test_annual_filing_cover_supplies_issuer_and_fiscal_year(self) -> None:
        context = extract_earnings_context(
            url="https://www.sec.gov/Archives/edgar/data/12345/example.htm",
            title="SEC filing",
            body=(
                "FORM 10-K\nFor the fiscal year ended December 31, 2025\n"
                "Example Devices, Inc.\n(Exact name of registrant as specified in its charter)\n"
                "Trading Symbol: XDEV\nFiling Date: Feb. 15, 2026"
            ),
        )
        self.assertEqual(context, {
            "company": "Example Devices, Inc.", "ticker": "XDEV", "fiscal_period": "FY2025",
            "event_type": "10-k", "published_date": "2026-02-15",
        })

    def test_company_from_call_title_and_explicit_publisher(self) -> None:
        cases = (
            ("Tesla (TSLA) Q4 2025 Earnings Call", {}, "Tesla", "TSLA"),
            ("Earnings Call - Example Systems", {}, "Example Systems", None),
            ("Investor Day", {"publisher": "Example Devices Investor Relations"}, "Example Devices", None),
        )
        for title, metadata, company, ticker in cases:
            with self.subTest(title=title):
                context = extract_earnings_context(url="https://example.test/event", title=title, metadata=metadata)
                self.assertEqual(context["company"], company)
                self.assertEqual(context.get("ticker"), ticker)

    def test_financial_url_and_explicit_publication_date(self) -> None:
        context = extract_earnings_context(
            url="https://investor.example.test/q4-fy2025-earnings-release.pdf?pubDate=20260120",
            title="Document 12345",
            metadata={"issuer": "Example Systems", "ticker_symbol": "EXSYS"},
        )
        self.assertEqual(context, {
            "company": "Example Systems", "ticker": "EXSYS", "fiscal_period": "Q4 FY2025",
            "event_type": "earnings_release", "published_date": "2026-01-20",
        })
        self.assertIsNone(extract_earnings_context(url="http://[bad", title="Earnings Call"))

    def test_publication_date_formats(self) -> None:
        formats = {
            "2026-11-17": "2026-11-17",
            "2026-11-17T21:20:00Z": "2026-11-17",
            "20261117": "2026-11-17",
            "Tue, 17 Nov 2026 21:20:00 GMT": "2026-11-17",
            "November 17, 2026": "2026-11-17",
            "Nov. 17, 2026": "2026-11-17",
            "2026-02-30": "",
            "Q3 FY2027": "",
            "": "",
        }
        for raw, expected in formats.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_published_date(raw), expected)

    def test_nonfinancial_sources_and_financial_references_are_not_events(self) -> None:
        examples = [
            ("https://arxiv.org/abs/1706.03762", "Attention Is All You Need", "A model for sequence transduction."),
            ("https://arxiv.org/abs/2501.01234", "Corporate Earnings Call Transcript Understanding", "An academic benchmark."),
            ("https://engineering.example.test/news/launch", "Example Systems Launches a Developer Platform", "We publish a new SDK."),
            ("https://engineering.example.test/blog/tokenizers", "Building a Tokenizer", "We mentioned our Form 10-Q in a link."),
            ("https://podcast.example.test/rss.xml", "A Conversation About Coding", "This week we mention NVIDIA earnings calls."),
            ("https://www.youtube.com/watch?v=earnings001", "An Interview on Developer Tools", "NVIDIA Investor Relations published a Form 10-Q."),
            ("https://investors.example.test/press/announcements", "Acme Announces a 10K Run", "Registration opens today."),
            ("https://engineering.example.test/blog/model", "Acme Announces a Model for Predicting Earnings", "We publish model weights."),
            ("https://technology.example.test/articles/story", "TechCrunch Reports on NVIDIA Earnings", "This is secondary reporting."),
        ]
        for url, title, body in examples:
            with self.subTest(title=title):
                self.assertIsNone(extract_earnings_context(url=url, title=title, body=body))


class TestEarningsCaptureWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        config = self.root / "gitconfig"
        config.write_text("[user]\n\tname = IR Test\n\temail = ir-test@example.test\n", encoding="utf-8")
        git_env = patch.dict("os.environ", {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"})
        git_env.start()
        self.addCleanup(git_env.stop)
        self.vault_path = self.root / "vault"
        init_vault(self.vault_path, attachments_dir=self.root / "attachments")
        self.vault = load_vault(self.vault_path)
        self.original_head = run_git(self.vault_path, ["rev-parse", "HEAD"]).stdout.strip()
        sentinel = self.vault_path / "wiki" / "current.md"
        sentinel.write_text("# Current topic\n\nThis text must remain untouched.\n", encoding="utf-8")
        self.wiki_before = self.wiki_snapshot()
        self.addCleanup(self.assert_publication_untouched)

    def wiki_snapshot(self) -> dict[Path, bytes]:
        wiki = self.vault_path / "wiki"
        return {path.relative_to(wiki): path.read_bytes() for path in wiki.rglob("*") if path.is_file()}

    def assert_publication_untouched(self) -> None:
        self.assertEqual(self.wiki_snapshot(), self.wiki_before)
        self.assertEqual(run_git(self.vault_path, ["rev-parse", "HEAD"]).stdout.strip(), self.original_head)

    def read_metadata(self, captured: dict) -> dict:
        return json.loads((self.vault_path / captured["metadata_path"]).read_text(encoding="utf-8"))

    def folio(self, *args: str) -> dict:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            exit_code = main(["--vault", str(self.vault_path), *args])
        result = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 0, result)
        self.assertTrue(result["ok"], result)
        return result["data"]

    def test_release_capture_and_existing_version_refresh(self) -> None:
        html = (FIXTURES / "financial-release.html").read_bytes()
        fetched = capture_url(self.vault, ARTICLE_URL, fetcher=lambda _url, _timeout: html)
        self.assertEqual(fetched["earnings_context"], ARTICLE_CONTEXT)
        metadata = self.read_metadata(fetched)
        self.assertEqual(metadata["earnings_context"], ARTICLE_CONTEXT)
        self.assertIn("NVDA", metadata["details"]["description"])
        evidence = self.vault_path / fetched["evidence_path"]
        before_bytes = evidence.read_bytes()

        del metadata["earnings_context"]
        metadata["details"]["legacy_detail"] = "Existing metadata survives reuse."
        (self.vault_path / fetched["metadata_path"]).write_text(json.dumps(metadata), encoding="utf-8")
        replayed = capture_url(self.vault, ARTICLE_URL, fetcher=lambda _url, _timeout: html)
        self.assertTrue(replayed["reused"])
        self.assertEqual(replayed["version"], fetched["version"])
        self.assertEqual(replayed["earnings_context"], ARTICLE_CONTEXT)
        self.assertEqual(evidence.read_bytes(), before_bytes)
        refreshed = self.read_metadata(replayed)
        self.assertEqual(refreshed["earnings_context"], ARTICLE_CONTEXT)
        self.assertEqual(refreshed["details"]["legacy_detail"], metadata["details"]["legacy_detail"])

    def test_article_date_and_structured_time_survive_stdlib_html_capture(self) -> None:
        html = (FIXTURES / "financial-release.html").read_bytes().replace(
            b'<meta property="article:published_time" content="2026-11-17T21:20:00Z">',
            b'<meta property="og:site_name" content="NVIDIA Investor Relations">',
        ).replace(b"SANTA CLARA, Calif., Nov. 17, 2026 (GLOBE NEWSWIRE) -- ", b"")
        for tag in (
            b'<div class="article-date">November 17, 2026</div>',
            b'<time itemprop="datePublished" datetime="2026-11-17">November 17</time>',
        ):
            with self.subTest(tag=tag):
                page = html.replace(b"</h1>", b"</h1>" + tag)
                captured = capture_url(
                    self.vault, ARTICLE_URL, fetcher=lambda _url, _timeout, page=page: page
                )
                self.assertEqual(captured["earnings_context"], ARTICLE_CONTEXT)
                self.assertEqual(self.read_metadata(captured)["details"]["publisher"], "NVIDIA Investor Relations")

    def test_wire_service_dateline_fallback(self) -> None:
        html = (FIXTURES / "financial-release.html").read_bytes().replace(
            b'<meta property="article:published_time" content="2026-11-17T21:20:00Z">', b"",
        )
        captured = capture_url(self.vault, ARTICLE_URL, fetcher=lambda _url, _timeout: html)
        self.assertEqual(captured["earnings_context"], ARTICLE_CONTEXT)

    def test_q4_page_form_preserves_article_and_skips_embedded_form(self) -> None:
        html = (FIXTURES / "financial-release.html").read_bytes().replace(
            b"<body>", b'<body><form action="default.aspx" aria-label="Form" method="post" id="fmForm1">',
        ).replace(
            b"</article>", b"<form><p>Sign up for future events. This is form text.</p></form></article>",
        ).replace(b"</body>", b"</form></body>")
        with patch.dict("sys.modules", {"trafilatura": None}):
            captured = capture_url(self.vault, ARTICLE_URL, fetcher=lambda _url, _timeout: html)
        self.assertEqual(captured["earnings_context"], ARTICLE_CONTEXT)
        evidence = (self.vault_path / captured["evidence_path"]).read_text(encoding="utf-8")
        self.assertIn("released its quarterly results", evidence)
        self.assertNotIn("Sign up for future events", evidence)

    def test_financial_pdf_capture_uses_header_issuer_and_filing_date(self) -> None:
        filing = json.loads((FIXTURES / "quarterly-filing.json").read_text(encoding="utf-8"))
        pdf = (FIXTURES / "quarterly-filing.pdf").read_bytes()
        captured = capture_url(self.vault, filing["url"], fetcher=lambda _url, _timeout: pdf)
        expected = {**filing["metadata"], "fiscal_period": "Q2 FY2027", "event_type": "10-q"}
        self.assertEqual(captured["kind"], "paper")
        self.assertEqual(captured["earnings_context"], expected)
        metadata = self.read_metadata(captured)
        self.assertEqual(metadata["earnings_context"], expected)
        self.assertEqual(metadata["details"]["page_count"], 1)

    def test_local_financial_pdf_with_neutral_filename_uses_sec_cover(self) -> None:
        with patch.dict("sys.modules", {"pypdf": None}):
            captured = capture_url(self.vault, str(FIXTURES / "quarterly-filing.pdf"))
        self.assertEqual(captured["kind"], "paper")
        self.assertEqual(captured["earnings_context"], {
            "company": "NVIDIA Corporation", "ticker": "NVDA", "fiscal_period": "Q2 FY2027",
            "event_type": "10-q", "published_date": "2026-08-26",
        })

    def test_youtube_earnings_call_keeps_video_metadata_and_transcript(self) -> None:
        player = (FIXTURES / "earnings-call-video.json").read_bytes()
        watch_page = b"<html><script>var ytInitialPlayerResponse = " + player + b";</script></html>"
        subtitles = {
            "events": [
                {"tStartMs": 0, "dDurationMs": 45000, "segs": [{"utf8": "Prepared remarks for this test."}]},
                {"tStartMs": 45000, "dDurationMs": 45000, "segs": [{"utf8": "Questions and answers for this test."}]},
            ],
        }

        def fetch(url: str, _timeout: int) -> bytes:
            if "/api/timedtext?" in url:
                return json.dumps(subtitles).encode("utf-8")
            self.assertIn("watch?v=earnings001", url)
            return watch_page

        captured = capture_url(self.vault, "https://www.youtube.com/watch?v=earnings001", fetcher=fetch)
        expected = {**ARTICLE_CONTEXT, "fiscal_period": "Q2 FY2027", "event_type": "earnings_call", "published_date": "2026-08-26"}
        self.assertEqual(captured["earnings_context"], expected)
        metadata = self.read_metadata(captured)
        self.assertEqual(metadata["earnings_context"], expected)
        self.assertIn("prepared remarks", metadata["details"]["description"])
        evidence = (self.vault_path / captured["evidence_path"]).read_text(encoding="utf-8")
        self.assertIn("Prepared remarks for this test.", evidence)
        self.assertIn("Questions and answers for this test.", evidence)

    def test_rss_folio_subscription_capture_and_incremental_mark_seen(self) -> None:
        feed = (FIXTURES / "newsroom-rss.xml").read_bytes()
        html = (FIXTURES / "financial-release.html").read_bytes()

        def fetch(url: str, _timeout: int) -> bytes:
            self.assertEqual(url, RSS_URL)
            return feed

        with patch("knowledge_wiki.feeds.default_http_get", side_effect=fetch):
            sub = self.folio("feed", "add", RSS_URL)
            self.assertTrue(sub["created"])
            sid = sub["subscription"]["sub_id"]
            self.assertEqual(sub["subscription"]["kind"], "ir_rss")
            recent, non_earnings = sub["recent_items"]
            self.assertEqual(recent["url"], ARTICLE_URL)
            self.assertEqual(recent["published"], "2026-11-17")
            self.assertEqual(recent["earnings_context"], ARTICLE_CONTEXT)
            self.assertNotIn("earnings_context", non_earnings)
            self.assertNotIn("episode_hint", recent)
            self.assertEqual(self.folio("feed", "check", sid)["total_new_items"], 2)

            with patch("knowledge_wiki.adapters.web_article.default_http_get", return_value=html):
                captured = self.folio("capture", recent["url"])
            self.assertEqual(captured["source_id"], recent["source_id"])
            self.assertEqual(captured["earnings_context"], ARTICLE_CONTEXT)
            self.assertEqual(self.folio("episodes", RSS_URL)["items"][0]["capture_status"], "captured")
            update = self.folio("feed", "check", sid, "--mark-seen")
            self.assertTrue(update["marked_seen"])
            self.assertEqual([item["source_id"] for item in update["results"][0]["new_items"]], [non_earnings["source_id"]])
            self.assertEqual(self.folio("feed", "check", sid)["total_new_items"], 0)

            changed = ET.fromstring(feed)
            channel = changed.find("channel")
            latest = ET.fromstring(
                "<item><title>NVIDIA Declares Quarterly Dividend</title>"
                "<link>https://nvidianews.nvidia.com/news/example-dividend</link>"
                "<guid>example-new-dividend</guid><pubDate>Wed, 18 Nov 2026 15:00:00 GMT</pubDate></item>",
            )
            channel.insert(2, latest)
            feed = ET.tostring(changed)
            update = self.folio("feed", "check", sid)
            self.assertEqual(update["total_new_items"], 1)
            self.assertEqual(update["results"][0]["new_items"][0]["published"], "2026-11-18")

    def test_atom_alternate_link_and_publication_date(self) -> None:
        feed = (FIXTURES / "investor-atom.xml").read_bytes()
        feed_url = "https://investors.example.test/feed.atom"

        def fetch(url: str, _timeout: int) -> bytes:
            self.assertEqual(url, feed_url)
            return feed

        subscription = add_subscription(self.vault, url=feed_url, fetcher=fetch)
        self.assertEqual(subscription["subscription"]["kind"], "ir_rss")
        preview, = list_episodes(self.vault, feed_url, fetcher=fetch)["items"]
        self.assertEqual(preview["url"], "https://investors.example.test/press/dividend")
        self.assertEqual(preview["published"], "2025-09-12")
        self.assertEqual(preview["guid"], "urn:example:dividend")
        self.assertEqual(preview["earnings_context"], {
            "company": "Example Devices",
            "ticker": "XDEV",
            "event_type": "ir_release",
            "published_date": "2025-09-12",
        })

    def test_company_ir_homepage_discovery_and_failed_check_preserve_watermark(self) -> None:
        homepage = "https://nvidianews.nvidia.com/ir/"
        html = b'<html><head><link rel="alternate" type="application/rss+xml" href="/cats/press_release.xml"></head></html>'
        feed = (FIXTURES / "newsroom-rss.xml").read_bytes()

        def fetch(url: str, _timeout: int) -> bytes:
            return {homepage: html, RSS_URL: feed}[url]

        added = add_subscription(self.vault, url=homepage, fetcher=fetch)["subscription"]
        self.assertEqual(added["kind"], "ir_rss")
        self.assertEqual(added["resolved_feed_url"], RSS_URL)
        state_path = self.vault.state_dir / "subscriptions.json"
        before = json.loads(state_path.read_text(encoding="utf-8"))["subscriptions"]

        def unavailable(url: str, _timeout: int) -> bytes:
            self.assertEqual(url, RSS_URL)
            raise TimeoutError("Publisher timeout in offline fixture")

        check = check_subscriptions(self.vault, sub_id=added["sub_id"], fetcher=unavailable, mark_seen=True)
        result, = check["results"]
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], ErrorCode.FETCH_FAILED)
        self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["subscriptions"], before)
        with self.assertRaises(WikiError) as missing:
            check_subscriptions(self.vault, sub_id="sub-missing", fetcher=fetch, mark_seen=True)
        self.assertEqual(missing.exception.error_code, ErrorCode.INVALID_INPUT)

    def test_apple_podcast_lookup_keeps_podcast_subscription_and_failure_hints(self) -> None:
        apple_url = "https://podcasts.apple.com/us/podcast/software-week/id123456789"
        feed_url = "https://podcast.example.test/rss.xml"
        xml = b"""<rss><channel><title>Software Week</title><item>
          <title>Practice Reading Release Notes</title>
          <guid>episode-1</guid><pubDate>Tue, 17 Nov 2026 21:20:00 GMT</pubDate>
          <enclosure url="https://media.example.test/week.mp3" type="audio/mpeg"/>
        </item></channel></rss>"""

        def fetch(url: str, _timeout: int) -> bytes:
            if url == feed_url:
                return xml
            self.assertEqual(url, "https://itunes.apple.com/lookup?id=123456789&entity=podcast&limit=1&country=us")
            return json.dumps({"results": [{"feedUrl": feed_url}]}).encode("utf-8")

        listing = list_episodes(self.vault, apple_url, fetcher=fetch)
        episode, = listing["items"]
        self.assertEqual(listing["kind"], "podcast_rss")
        self.assertEqual(listing["resolved_feed_url"], feed_url)
        self.assertTrue(episode["source_id"].startswith("apple-123456789-"))
        self.assertEqual(episode["published"], "Tue, 17 Nov 2026 21:20:00 GMT")
        for response in (b"unavailable", b'{"results": []}'):
            with self.subTest(response=response), self.assertRaises(WikiError) as miss:
                list_episodes(
                    self.vault, apple_url,
                    fetcher=lambda _url, _timeout, response=response: response,
                )
            self.assertEqual(miss.exception.stage, "apple_lookup")

    def test_company_webcast_playlist_listing_survives_missing_duration(self) -> None:
        playlist = "https://www.youtube.com/playlist?list=PLearnings"
        atom_url = "https://www.youtube.com/feeds/videos.xml?playlist_id=PLearnings"
        atom = b"""<feed xmlns="http://www.w3.org/2005/Atom">
          <title>Example Devices Events</title>
          <entry><id>yt:video:earnings001</id><title>Example Devices Earnings Call</title>
            <published>2026-08-26T20:00:00Z</published></entry>
        </feed>"""

        def fetch(url: str, _timeout: int) -> bytes:
            if url == atom_url:
                return atom
            self.assertEqual(url, "https://www.youtube.com/watch?v=earnings001")
            raise TimeoutError("Watch page unavailable in fixture")

        episode, = list_episodes(self.vault, playlist, fetcher=fetch)["items"]
        self.assertEqual(episode["source_id"], "youtube-earnings001")
        self.assertEqual(episode["published"], "2026-08-26")
        self.assertIsNone(episode["duration_seconds"])

    def test_normal_podcast_retains_legacy_identity_and_publication_format(self) -> None:
        rss = (FIXTURES / "newsroom-rss.xml").read_bytes().replace(
            b"https://assets.example.test/illustration.jpg", b"https://audio.example.test/talk.mp3",
        ).replace(b"image/jpeg", b"audio/mpeg").replace(
            b"Press Release - NVIDIA Newsroom", b"Software Week",
        ).replace(
            b"NVIDIA Announces Financial Results for Third Quarter Fiscal 2027", b"Debugging Low-Latency Systems",
        )
        result = inspect_podcast_feed("https://podcast.example.test/rss.xml", fetcher=lambda _url, _timeout: rss)
        self.assertEqual(result["kind"], "podcast_rss")
        audible = result["items"][0]
        self.assertTrue(audible["source_id"].startswith("rss-"))
        self.assertEqual(audible["url"], "https://podcast.example.test/rss.xml")
        self.assertEqual(audible["episode_hint"], audible["title"])
        self.assertEqual(audible["published"], "Tue, 17 Nov 2026 21:20:00 GMT")

    def test_mixed_ir_feed_keeps_audio_selector_and_financial_preview(self) -> None:
        feed_url = "https://investors.example.test/feed.xml"
        xml = b"""<rss version="2.0"><channel>
          <title>Example Devices Investor Relations</title>
          <item><title>Example Devices Q1 FY2027 Earnings Call</title>
            <pubDate>Tue, 17 Nov 2026 21:20:00 GMT</pubDate>
            <enclosure url="https://media.example.test/earnings.mp3" type="audio/mpeg"/>
          </item>
          <item><title>Example Devices Declares Quarterly Dividend</title>
            <link>https://investors.example.test/press/dividend</link>
          </item>
        </channel></rss>"""
        inspected = inspect_podcast_feed(feed_url, fetcher=lambda _url, _timeout: xml)
        self.assertEqual(inspected["kind"], "ir_rss")
        call, release = inspected["items"]
        self.assertEqual(call["url"], feed_url)
        self.assertTrue(call["source_id"].startswith("rss-"))
        self.assertTrue(call["episode_hint"])
        self.assertEqual(call["published"], "2026-11-17")
        self.assertEqual(call["earnings_context"], {
            "company": "Example Devices", "fiscal_period": "Q1 FY2027",
            "event_type": "earnings_call", "published_date": "2026-11-17",
        })
        self.assertEqual(release["earnings_context"]["event_type"], "ir_release")

    def test_ir_feed_uses_pdf_enclosure_and_omits_duplicate_or_invalid_article_links(self) -> None:
        feed_url = "https://investors.example.test/feed.xml"
        xml = b"""<rss version="2.0"><channel xml:base="filings/">
          <title>Example Devices Investor Relations</title>
          <item><title>Example Devices Q2 FY2026 Form 10-Q</title>
            <enclosure url="quarterly.pdf" type="application/pdf"/>
          </item>
          <item><title>Duplicate</title><link>quarterly.pdf</link></item>
          <item><title>Missing address</title></item>
          <item><title>Invalid address</title><link>http://[bad</link></item>
          <item><title>URL userinfo</title><link>https://user@investors.example.test/filings/summary</link></item>
        </channel></rss>"""
        feed = inspect_podcast_feed(feed_url, fetcher=lambda _url, _timeout: xml)
        filing, = feed["items"]
        self.assertEqual(filing["url"], "https://investors.example.test/filings/quarterly.pdf")
        self.assertEqual(filing["earnings_context"], {
            "company": "Example Devices", "event_type": "10-q", "fiscal_period": "Q2 FY2026",
        })

    def test_ir_sync_captures_audio_by_guid_and_filing_links_directly(self) -> None:
        feed_url = "https://investors.example.test/feed.xml"
        pdf_url = "https://investors.example.test/quarterly.pdf"
        responses = {
            feed_url: f"""<rss xmlns:podcast="https://podcastindex.org/namespace/1.0">
              <channel><title>Example Devices Investor Relations</title>
                <item><title>Example Devices Earnings Call</title><guid>call-20</guid>
                  <enclosure url="https://media.example.test/20.mp3" type="audio/mpeg"/>
                  <podcast:transcript url="https://media.example.test/20.vtt" type="text/vtt"/>
                </item>
                <item><title>Example Devices Earnings Call</title><guid>call-2</guid>
                  <enclosure url="https://media.example.test/2.mp3" type="audio/mpeg"/>
                  <podcast:transcript url="https://media.example.test/2.vtt" type="text/vtt"/>
                </item>
                <item><title>NVIDIA Announces Financial Results</title><link>{ARTICLE_URL}</link></item>
                <item><title>NVIDIA Quarterly Filing</title><link>{pdf_url}</link></item>
              </channel></rss>""".encode(),
            "https://media.example.test/20.vtt": b"WEBVTT\n\n00:00.000 --> 00:01.000\nCall twenty.\n",
            "https://media.example.test/2.vtt": b"WEBVTT\n\n00:00.000 --> 00:01.000\nCall two.\n",
            ARTICLE_URL: (FIXTURES / "financial-release.html").read_bytes(),
            pdf_url: (FIXTURES / "quarterly-filing.pdf").read_bytes(),
        }

        def fetch(url: str, _timeout: int) -> bytes:
            return responses[url]

        added = add_subscription(self.vault, url=feed_url, mode="capture", fetcher=fetch)
        self.assertEqual(added["subscription"]["kind"], "ir_rss")
        synced = sync_subscriptions(
            self.vault, sub_id=added["subscription"]["sub_id"],
            max_items=4, fetcher=fetch, asr_name="none",
        )
        self.assertEqual(synced["failed"], [])
        expected_ids = [item["source_id"] for item in added["recent_items"]]
        self.assertEqual([item["source_id"] for item in synced["captured"]], expected_ids)
        for item, text in zip(synced["captured"][:2], ("Call twenty.", "Call two."), strict=True):
            self.assertIn(text, (self.vault_path / item["evidence_path"]).read_text(encoding="utf-8"))
        for item, kind, url in zip(synced["captured"][2:], ("article", "paper"), (ARTICLE_URL, pdf_url), strict=True):
            metadata_path = (self.vault_path / item["evidence_path"]).parent / "metadata.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            self.assertEqual((metadata["kind"], metadata["original_url"]), (kind, url))

    def test_ir_classification_survives_feed_rotation_and_preserves_legacy_seen_ids(self) -> None:
        feed_url = "https://example.test/feed.xml"
        feed = (FIXTURES / "newsroom-rss.xml").read_bytes().replace(
            b"Press Release - NVIDIA Newsroom", b"Company Updates",
        ).replace(b"<link>https://nvidianews.nvidia.com/news</link>", b"<link>https://example.test</link>")

        def fetch(url: str, _timeout: int) -> bytes:
            self.assertEqual(url, feed_url)
            return feed

        added = add_subscription(self.vault, url=feed_url, fetcher=fetch)
        subscription = added["subscription"]
        self.assertEqual(subscription["kind"], "ir_rss")
        state_path = self.vault.state_dir / "subscriptions.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        legacy_feed = hashlib.sha256(feed_url.encode("utf-8")).hexdigest()[:8]
        legacy_guid = hashlib.sha256(added["recent_items"][0]["guid"].encode("utf-8")).hexdigest()[:10]
        legacy_seen = f"rss-{legacy_feed}-{legacy_guid}"
        state["subscriptions"][0].update(kind="podcast_rss", seen_item_ids=[legacy_seen])
        state_path.write_text(json.dumps(state), encoding="utf-8")

        update = check_subscriptions(self.vault, sub_id=subscription["sub_id"], fetcher=fetch)
        self.assertEqual(update["total_new_items"], 1)
        self.assertFalse(update["results"][0]["items"][0]["is_new"])

        upgraded = add_subscription(self.vault, url=feed_url, fetcher=fetch)
        self.assertEqual(upgraded["subscription"]["sub_id"], subscription["sub_id"])
        self.assertEqual(upgraded["subscription"]["kind"], "ir_rss")

        changed = ET.fromstring(feed)
        channel = changed.find("channel")
        channel.remove(channel.find("item"))
        feed = ET.tostring(changed)
        preview, = list_episodes(self.vault, feed_url, fetcher=fetch)["items"]
        self.assertEqual(preview["url"], "https://nvidianews.nvidia.com/news/example-developer-guide")
        self.assertNotIn("earnings_context", preview)


if __name__ == "__main__":
    unittest.main()
