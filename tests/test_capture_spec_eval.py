"""Capture v2 acceptance replays from sanitized public-source snapshots."""

import errno
import io
import json
import os
import socket
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from knowledge_wiki.adapters.arxiv import ARXIV_API
from knowledge_wiki.adapters.base import (
    enrich_network_repair_hints,
    is_network_restricted_error,
)
from knowledge_wiki.asr_manager import asr_status, configure_asr
from knowledge_wiki.auto_digest import configure_auto_digest
from knowledge_wiki.capture import (
    capture_url,
    import_local_file,
    read_source_evidence,
)
from knowledge_wiki.cli import main
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.feed_sync import sync_subscriptions
from knowledge_wiki.feeds import (
    add_subscription,
    check_subscriptions,
    list_episodes,
    update_subscription_policy,
)
from knowledge_wiki.mcp_server import KnowledgeWikiMcpServer
from knowledge_wiki.vault import (
    detect_system_language,
    init_vault,
    load_vault,
    sha256_bytes,
)

FIXTURES = Path(__file__).parent / "fixtures" / "capture_real"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text())["files"]
RESPONSES = {record["url"]: name for name, record in MANIFEST.items() if "url" in record}
CHANNEL = "https://www.youtube.com/channel/UCLA_DiR1FfKNvjuUpBHmylQ"
VIDEO = MANIFEST["jNQXAC9IVRw.html"]["url"]
SHORT = MANIFEST["1UaBgr_sq9A.html"]["url"]
LONG = MANIFEST["cv9sYdZRJUw.html"]["url"]
NO_CAPTIONS = MANIFEST["YE7VzlLtp-4.html"]["url"]
PODCAST = MANIFEST["pc20.xml"]["url"]
XYZ = MANIFEST["xyz-episode.html"]["url"]
XYZ_SHOW = MANIFEST["xyz-show.html"]["url"]
WEB = MANIFEST["web.html"]["url"]
PDF = MANIFEST["rfc-page.pdf"]["url"]
PAPER = "https://arxiv.org/abs/1706.03762v7"
APPLE = "https://podcasts.apple.com/us/podcast/the-changelog/id341623264?i=1000803892551"


def replay(url, timeout):
    parsed = urlsplit(url)
    if parsed.hostname == "itunes.apple.com" and parsed.path == "/lookup":
        query = parse_qs(parsed.query)
        if (
            query.get("id") == ["341623264"]
            and query.get("country") == ["us"]
            and (query.get("entity"), query.get("limit")) in (
                (["podcast"], ["1"]), (["podcastEpisode"], ["200"]),
            )
        ):
            return (FIXTURES / "apple.json").read_bytes()
    name = RESPONSES.get(url)
    if not name:
        raise OSError(f"No captured response for {url}")
    return (FIXTURES / name).read_bytes()


def call_cli(*args):
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        code = main(list(map(str, args)))
    return code, json.loads(stdout.getvalue())


class CaptureSpecEval(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(scratch).resolve() / "vault"
        init_vault(self.root, preferred_language="zh-CN")
        self.vault = load_vault(self.root)
        self.head = self.vault.git_head()
        self.wiki = self.formal_snapshot()
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("offline replay used real DNS")))
        # Optional extractor availability must never determine the offline oracle.
        self.enterContext(patch.dict("sys.modules", {"trafilatura": None, "pypdf": None}))

    def tearDown(self):
        self.assertEqual(self.vault.git_head(), self.head)
        self.assertEqual(self.formal_snapshot(), self.wiki)

    def formal_snapshot(self):
        return {p.relative_to(self.root): sha256_bytes(p.read_bytes()) for p in self.vault.wiki_dir.rglob("*") if p.is_file()}

    def capture(self, url, **kwargs):
        kwargs.setdefault("fetcher", replay)
        return capture_url(self.vault, url, **kwargs)

    def metadata(self, result):
        return json.loads((self.root / result["metadata_path"]).read_text())

    def mcp(self, name, profile="full", **args):
        server = KnowledgeWikiMcpServer(default_vault=self.root, profile=profile, fetcher=replay)
        return json.loads(server.call_tool(name, args)["content"][0]["text"])

    def failure(self, url, code, category, **kwargs):
        with self.assertRaises(WikiError) as caught:
            self.capture(url, **kwargs)
        exc = caught.exception
        self.assertEqual(exc.error_code, code)
        self.assertEqual(exc.repair_hints.get("failure_category"), category)
        return exc

    def test_01_routes_and_imports(self):
        for url, adapter in [(PAPER, "arxiv"), (VIDEO, "youtube"), (PODCAST, "rss-podcast"),
                             (WEB, "web-article"), (MANIFEST["web-rfc.html"]["url"], "web-article"), (PDF, "web-article"), (str(FIXTURES / "rfc-page.pdf"), "local-pdf")]:
            with self.subTest(url=url):
                result = self.capture(url, download_media=url == PDF)
                self.assertEqual(result["adapter"], adapter)
                self.assertEqual(read_source_evidence(self.vault, result["source_id"])["version"], result["version"])
                self.assertTrue((self.root / result["evidence_path"]).is_file())
        for name, expected in [("import.vtt", "transcript"), ("publisher.srt", "transcript"),
                               ("1UaBgr_sq9A-manual.json3", "transcript"), ("import.json", "transcript"),
                               ("web.html", "article"), ("import.md", "article"), ("rfc-page.pdf", "paper")]:
            with self.subTest(name=name):
                code, body = call_cli("--vault", self.root, "import", FIXTURES / name, "--kind", expected)
                self.assertEqual(code, 0, body)
                self.assertEqual(body["data"]["kind"], expected)
        for suffix in (".txt", ".htm"):
            converted = self.root.parent / f"converted{suffix}"
            converted.write_bytes((FIXTURES / ("web.html" if suffix == ".htm" else "import.md")).read_bytes())
            self.assertEqual(import_local_file(self.vault, converted, kind="article")["kind"], "article")

    def test_02_reuse_history_and_legacy_metadata(self):
        first = self.capture(WEB)
        evidence = (self.root / first["evidence_path"]).read_bytes()
        meta_path = self.root / first["metadata_path"]
        meta = self.metadata(first)
        del meta["source_language"]
        meta_path.write_text(json.dumps(meta))
        reused = self.capture(WEB)
        self.assertTrue(reused["reused"])
        self.assertEqual(reused["sha256"], first["sha256"])
        self.assertEqual(self.metadata(reused)["source_language"], "en")
        changed = self.capture(WEB, fetcher=lambda *_: replay(WEB, 1).replace(b"</main>", b"<p>New documentation.</p></main>"))
        self.assertNotEqual(first["version"], changed["version"])
        self.assertEqual((self.root / first["evidence_path"]).read_bytes(), evidence)
        (self.root / changed["metadata_path"]).unlink()
        repaired = self.capture(WEB, fetcher=lambda *_: replay(WEB, 1).replace(b"</main>", b"<p>New documentation.</p></main>"))
        self.assertTrue(repaired["reused"])
        self.assertTrue((self.root / repaired["metadata_path"]).is_file())

    def test_03_discovery_field_consistency(self):
        # Default YouTube channel discovery filters out Shorts / short clips (<= 3 min).
        default_card = list_episodes(self.vault, CHANNEL, fetcher=replay)
        self.assertTrue(default_card["ask_subscribe"])
        self.assertGreater(default_card.get("filtered_shorts_count", 0), 0)
        self.assertFalse(any(item["is_short_clip"] for item in default_card["items"]))
        self.assertTrue(any((item["duration_seconds"] or 0) > 1800 for item in default_card["items"]))
        unknown = next(item for item in default_card["items"] if item["duration_seconds"] is None)
        self.assertFalse(unknown["is_short_clip"])
        with self.assertRaises(WikiError) as raised:
            self.capture(CHANNEL)
        self.assertEqual(raised.exception.repair_hints["recent_episodes"], default_card["items"])

        # Explicit include_shorts=True returns all 10 entries including Shorts labeled is_short_clip=True.
        card = list_episodes(self.vault, CHANNEL, fetcher=replay, include_shorts=True)
        self.assertEqual(card["count"], 10)
        short = next(item for item in card["items"] if item["is_short_clip"])
        self.assertEqual(short["duration_seconds"], 87.0)
        self.capture(short["url"])
        sub = add_subscription(self.vault, url=CHANNEL, fetcher=replay)["subscription"]
        filtered = check_subscriptions(self.vault, sub_id=sub["sub_id"], fetcher=replay, include_shorts=True)["results"][0]
        self.assertFalse(filtered["ask_subscribe"])
        latest = list_episodes(self.vault, CHANNEL, fetcher=replay, include_shorts=True)
        short_index = short["index"] - 1
        row = filtered["items"][short_index]
        self.assertEqual(row["capture_status"], "captured")
        self.assertEqual({k: v for k, v in row.items() if k != "is_new"}, latest["items"][short_index])
        self.assertNotIn(short["source_id"], {item["source_id"] for item in filtered["new_items"]})
        self.assertFalse(latest["ask_subscribe"])
        self.assertEqual(list_episodes(self.vault, PODCAST, fetcher=replay)["count"], 10)
        self.assertEqual(list_episodes(self.vault, XYZ_SHOW, fetcher=replay)["count"], 10)

    def test_04_research_subscription_and_mark_seen(self):
        def fetch(url, timeout):
            if url.startswith(ARXIV_API):
                raise HTTPError(url, 503, "unavailable", {}, None)
            if url.startswith("https://arxiv.org/search/"):
                return (FIXTURES / "arxiv-search.html").read_bytes()
            return replay(url, timeout)

        with patch("knowledge_wiki.feeds.default_http_get", side_effect=fetch):
            code, body = call_cli("--vault", self.root, "feed", "add", "--topic", "Attention Is All You Need")
            self.assertEqual(code, 0, body)
            code, initial = call_cli("--vault", self.root, "feed", "check")
            self.assertEqual(code, 0, initial)
            self.assertGreater(initial["data"]["total_new_items"], 0)
            self.assertTrue(all(not x["already_captured"] for x in initial["data"]["results"][0]["new_items"]))
            self.assertEqual(call_cli("--vault", self.root, "feed", "check", "--mark-seen")[0], 0)
            self.assertEqual(call_cli("--vault", self.root, "feed", "check")[1]["data"]["total_new_items"], 0)

    def test_05_nightly_policy_and_every_digest_lock_combination(self):
        sub = add_subscription(self.vault, url=PODCAST, fetcher=replay, backfill_limit=1)["subscription"]
        sub_id = sub["sub_id"]
        for mode in ("notify", "capture", "digest"):
            update_subscription_policy(self.vault, sub_id, mode=mode)
            for enabled in (False, True):
                configure_auto_digest(self.vault, enabled=enabled)
                for with_digest in (False, True):
                    with self.subTest(mode=mode, enabled=enabled, with_digest=with_digest):
                        runner = Mock(return_value={"ok": True})
                        result = sync_subscriptions(
                            self.vault, sub_id=sub_id, fetcher=replay, asr_name="none",
                            capture_fn=self._sync_capture, window="00:00-06:00", include_backfill=True,
                            ac_only=True, power_check_fn=lambda: True, now_iso="2026-12-04T02:30:00+00:00",
                            with_digest=with_digest, digest_fn=runner, max_items=1, limit=1,
                        )
                        expected = int(mode == "digest" and enabled and with_digest)
                        self.assertEqual(result["failed"], [])
                        self.assertEqual(len(result["digested"]), expected)
                        self.assertEqual(runner.call_count, expected)
        self.assertTrue(sync_subscriptions(self.vault, now_iso="2026-12-04T10:00:00+00:00",
                                           window="00:00-06:00")["skipped_outside_window"])
        self.assertTrue(sync_subscriptions(self.vault, ac_only=True, power_check_fn=lambda: False)["skipped_on_battery"])

    def _sync_capture(self, vault, url, **kwargs):
        kwargs["fetcher"] = replay
        return capture_url(vault, url, **kwargs)

    def test_06_network_and_mcp_profiles(self):
        for reason in (socket.gaierror("name or service not known"), OSError(errno.ENETUNREACH, "network"),
                       RuntimeError("no route to host")):
            def blocked(*_, reason=reason):
                raise URLError(reason)
            exc = self.failure(WEB, ErrorCode.FETCH_FAILED, "network_restricted", fetcher=blocked)
            self.assertTrue(exc.repair_hints["network_restricted"])
            self.assertIn("wiki_capture", exc.repair_hints["recommended_actions"][0])
        exc = RuntimeError("unclassified")
        exc.__cause__ = exc
        exc.__context__ = socket.gaierror("failure")
        self.assertTrue(is_network_restricted_error(exc))
        self.assertFalse(is_network_restricted_error(None))
        with HTTPError(WEB, 403, "Blocked", {}, io.BytesIO()) as blocked:
            self.assertEqual(enrich_network_repair_hints({}, blocked, target_url=WEB),
                             {"failure_category": "http_blocked", "http_status": 403})
        denied = self.mcp("wiki_import", "bridge", path=str(FIXTURES / "import.md"), kind="article")
        self.assertEqual(denied["error_code"], ErrorCode.INVALID_INPUT)
        self.assertEqual(denied["repair_hints"]["cli_alternative"], "folio import")
        self.assertTrue(self.mcp("wiki_capture", "bridge", url=WEB, asr="none")["ok"])

    def test_07_platform_and_pdf_classification(self):
        for name, platform in [("weixin.html", "WeChat"), ("x.html", "X/Twitter"), ("bilibili.html", "Bilibili")]:
            exc = self.failure(MANIFEST[name]["url"], ErrorCode.FETCH_FAILED, "platform_anti_crawl")
            self.assertIn(platform, exc.repair_hints["action"])
            self.assertIn(exc.partial_artifacts["source_id"], exc.repair_hints["fallback_command"])
        exc = self.failure(WEB, ErrorCode.FETCH_FAILED, "paywall_or_js_required",
                           fetcher=lambda *_: (FIXTURES / "login-shell.html").read_bytes())
        self.assertIn("--kind article", exc.repair_hints["fallback_command"])
        for name, category in [("encrypted.pdf", "encrypted_pdf"), ("scanned.pdf", "scanned_or_empty_pdf")]:
            for url in (MANIFEST[name]["url"], str(FIXTURES / name)):
                exc = self.failure(url, ErrorCode.FETCH_FAILED, category)
                self.assertIn(exc.partial_artifacts["source_id"], exc.repair_hints["fallback_command"])
                self.assertIn("<unlocked.pdf>" if name == "encrypted.pdf" else "<ocr.md>", exc.repair_hints["fallback_command"])
            code, body = call_cli("--vault", self.root, "import", FIXTURES / name, "--kind", "paper")
            self.assertEqual(code, 2)
            self.assertEqual(body["repair_hints"]["failure_category"], category)
            self.assertIn("--source-id", body["repair_hints"]["fallback_command"])
        self.failure(XYZ_SHOW, ErrorCode.FETCH_FAILED, "xiaoyuzhou_show_not_yet_supported",
                     fetcher=lambda *_: (FIXTURES / "login-shell.html").read_bytes())
        show = self.failure(XYZ_SHOW, ErrorCode.INVALID_INPUT, "xiaoyuzhou_show_not_yet_supported")
        self.assertEqual(len(show.repair_hints["recent_episodes"]), 10)
        with self.assertRaises(WikiError) as unsupported:
            self.capture("gopher://example.com/source")
        self.assertEqual(unsupported.exception.error_code, ErrorCode.ADAPTER_UNSUPPORTED)

    def test_08_resume_youtube_apple_and_xiaoyuzhou(self):
        for url in (NO_CAPTIONS, APPLE, XYZ):
            with self.subTest(url=url):
                exc = self.failure(url, ErrorCode.ASR_UNAVAILABLE, "asr_required")
                sid = exc.partial_artifacts["source_id"]
                reg = self.vault.source_registry_dir / f"{sid}.json"
                self.assertEqual(json.loads(reg.read_text())["status"], "partial_transcribe")
                imported = import_local_file(self.vault, FIXTURES / "import.vtt", kind="transcript", source_id=sid, language="en")
                self.assertEqual(json.loads(reg.read_text())["status"], "ready")
                self.assertEqual(imported["source_id"], sid)
                self.assertEqual(self.metadata(imported)["original_url"], url)
                self.assertEqual(imported["duration_seconds"], exc.partial_artifacts["duration_seconds"])
                self.failure(url, ErrorCode.ASR_UNAVAILABLE, "asr_required")
                self.assertEqual(json.loads(reg.read_text())["status"], "ready")

    def test_apple_storefronts_fall_back_when_the_exact_track_is_absent(self):
        rss_url = "https://systems.example.test/rss"
        transcript_url = "https://systems.example.test/selected.vtt"
        apple = "https://podcasts.apple.com/JP/podcast/systems/id42?i=80"
        countries = []
        show = {"collectionId": 42, "feedUrl": rss_url}
        episode = {"trackId": 80, "collectionId": 42, "episodeGuid": "wanted", "trackName": "Selected"}
        xml = f"""<rss xmlns:podcast="https://podcastindex.org/namespace/1.0"><channel>
          <title>Systems</title><item><title>Latest</title><guid>wrong</guid></item>
          <item><title>Selected</title><guid>wanted</guid>
          <podcast:transcript url="{transcript_url}" type="text/vtt"/></item>
          </channel></rss>""".encode()

        def fetch(url, timeout):
            if url == rss_url:
                return xml
            if url == transcript_url:
                return (FIXTURES / "import.vtt").read_bytes()
            parsed = urlsplit(url)
            self.assertEqual(parsed.hostname, "itunes.apple.com")
            query = parse_qs(parsed.query)
            self.assertEqual(query["id"], ["42"])
            self.assertEqual(query["entity"], ["podcastEpisode"])
            country, = query["country"]
            countries.append(country)
            # A valid show in Japan, but not the requested episode in that store.
            rows = [show, {"trackId": 81, "episodeGuid": "wrong", "trackName": "Latest"}]
            if country == "gb":
                rows = [dict(show, feedUrl="http://127.0.0.1/rss"), episode]
            elif country == "us":
                rows = [show, episode]
            return json.dumps({"results": rows}).encode()

        with patch("knowledge_wiki.feeds.find_apple_subscription", return_value={"region": "gb"}):
            result = self.capture(apple, fetcher=fetch)
        self.assertEqual(countries, ["jp", "gb", "us"])
        self.assertEqual(result["source_id"], "apple-42-80")
        self.assertEqual(self.metadata(result)["details"]["guid"], "wanted")

    def test_apple_does_not_retry_blocked_stores_or_capture_the_latest_track(self):
        apple = "https://podcasts.apple.com/ca/podcast/systems/id42?i=80"
        urls = []

        def unavailable(url, timeout):
            urls.append(url)
            raise HTTPError(url, 429, "rate limited", {}, io.BytesIO())

        self.failure(apple, ErrorCode.FETCH_FAILED, "http_blocked", fetcher=unavailable)
        self.assertEqual([parse_qs(urlsplit(url).query)["country"] for url in urls], [["ca"]])

        rss_url = "https://systems.example.test/rss"
        countries = []

        def mismatched(url, timeout):
            if url == rss_url:
                self.fail("RSS cannot supply a track missing from the Apple lookup")
            country, = parse_qs(urlsplit(url).query)["country"]
            countries.append(country)
            return json.dumps({"results": [
                {"collectionId": 42, "feedUrl": rss_url},
                {"trackId": 81, "episodeGuid": "wrong", "trackName": "Latest"},
            ]}).encode()

        with self.assertRaises(WikiError) as error:
            self.capture(apple, fetcher=mismatched)
        self.assertEqual(error.exception.stage, "apple_lookup")
        self.assertEqual(countries, ["ca", "us"])
        self.assertFalse((self.vault.source_registry_dir / "apple-42-80.json").exists())

        def wrong_rss_entry(url, timeout):
            if url == rss_url:
                return (
                    b"<rss><channel><title>Systems</title><item><guid>wrong</guid>"
                    b"<title>Selected</title></item></channel></rss>"
                )
            return json.dumps({"results": [
                {"collectionId": 42, "feedUrl": rss_url},
                {"trackId": 80, "episodeGuid": "wanted", "trackName": "Selected"},
            ]}).encode()

        with self.assertRaises(WikiError) as error:
            self.capture(apple, fetcher=wrong_rss_entry)
        self.assertEqual(error.exception.stage, "select_episode")
        self.assertFalse((self.vault.source_registry_dir / "apple-42-80.json").exists())

    def test_apple_rejects_blank_and_conflicting_track_selectors(self):
        base = "https://podcasts.apple.com/us/podcast/systems/id42"
        fetch = Mock(side_effect=AssertionError("Invalid selectors must fail before lookup"))
        for query in ("i=", "i=80&i=81", "i=80&i="):
            with self.subTest(query=query), self.assertRaises(WikiError) as error:
                self.capture(f"{base}?{query}", fetcher=fetch)
            self.assertEqual(error.exception.error_code, ErrorCode.INVALID_INPUT)
        fetch.assert_not_called()

    def test_youtube_caption_denials_and_missing_watch_metadata(self):
        def blocked(url, timeout):
            if url == SHORT:
                return replay(url, timeout)
            failure = HTTPError("https://www.youtube.com/api/timedtext", 429, "rate limited", {}, io.BytesIO())
            with failure:
                raise failure

        failed = self.failure(SHORT, ErrorCode.ASR_UNAVAILABLE, "asr_required", fetcher=blocked)
        self.assertEqual(failed.repair_hints["caption_failure_category"], "http_blocked")
        self.assertNotIn("signature", str(failed.partial_artifacts))
        for reason in (HTTPError(VIDEO, 403, "Blocked", {}, io.BytesIO()), socket.gaierror("dns")):
            def fail_watch(*_, reason=reason):
                raise reason
            try:
                category = "http_blocked" if isinstance(reason, HTTPError) else "network_restricted"
                self.failure(VIDEO, ErrorCode.FETCH_FAILED, category, fetcher=fail_watch)
            finally:
                if isinstance(reason, HTTPError):
                    reason.close()
        self.failure(MANIFEST["sdqmf-ZuWJ4.html"]["url"], ErrorCode.ASR_UNAVAILABLE, "asr_required")
        shell = (FIXTURES / "login-shell.html").read_bytes()
        self.failure(VIDEO, ErrorCode.FETCH_FAILED, "platform_anti_crawl", fetcher=lambda *_: shell)

    def test_youtube_live_routes_replay_player_and_managed_fallback(self):
        import knowledge_wiki.adapters.youtube as youtube

        watched = replay(NO_CAPTIONS, 1).decode()
        player = youtube._player_from_watch_page(watched)
        # Metadata exists on InnerTube, but watch is blocked and managed captions or ASR must take over.
        capture_audio = self.root.parent / "audio.wav"
        capture_audio.write_bytes(b"offline ASR input marker")
        configured = SimpleNamespace(transcribe=Mock(side_effect=WikiError(
            ErrorCode.ASR_UNAVAILABLE, "local endpoint unavailable", stage="asr",
        )))
        with (patch.object(youtube, "_fetch_innertube_player", return_value=player),
              patch.object(youtube, "default_http_get", side_effect=OSError("watch unavailable")),
              patch.object(youtube, "_ytdlp_py_extract_info", return_value={
                  "description": "Publisher description", "chapters": [{"start_time": 0, "title": "Start"}],
              }),
              patch.object(youtube, "_ytdlp_py_download_audio", return_value=capture_audio)):
            exc = self.failure(NO_CAPTIONS, ErrorCode.ASR_UNAVAILABLE, "asr_required", asr_adapter=configured, fetcher=None)
            self.assertEqual(exc.partial_artifacts["chapters"][0]["title"], "Start")
            self.assertEqual(exc.partial_artifacts["audio_local_path"], str(capture_audio))

        good = youtube._player_from_watch_page(replay(SHORT, 1).decode())
        track = good["captions"]["playerCaptionsTracklistRenderer"]["captionTracks"][0]["baseUrl"]
        with (patch.object(youtube, "_fetch_innertube_player", return_value=good),
              patch.object(youtube, "default_http_get", side_effect=lambda *_a, **_k: replay(track+"&fmt=json3", 1))):
            self.assertTrue(self.capture(SHORT, fetcher=None)["is_short_clip"])

    def test_youtube_optional_chapter_fetch_can_fail(self):
        import knowledge_wiki.adapters.youtube as youtube

        source = MANIFEST["Hb6xFtCjlzo.html"]["url"]
        player = youtube._player_from_watch_page(replay(source, 1).decode())
        def fetch(url, timeout, **kwargs):
            if url == source:
                raise OSError("watch metadata unavailable")
            return replay(youtube._add_query_param(url, "fmt", "json3"), timeout)
        with (patch.object(youtube, "_fetch_innertube_player", return_value=player),
              patch.object(youtube, "default_http_get", side_effect=fetch)):
            self.assertEqual(self.metadata(self.capture(source, fetcher=None))["details"]["chapters"], [])

    def test_podcast_unavailable_backend_and_partial_download(self):
        def no_audio(url, timeout):
            if url == XYZ:
                return replay(url, timeout)
            raise OSError(errno.ENETUNREACH, "network down")

        failed = self.failure(XYZ, ErrorCode.FETCH_FAILED, "network_restricted", download_media=True, fetcher=no_audio)
        self.assertEqual(failed.stage, "download_audio")
        self.assertTrue(failed.partial_artifacts["shownotes"])

        def unavailable(path, **kwargs):
            self.assertTrue(path.is_file())
            raise WikiError(ErrorCode.ASR_UNAVAILABLE, "ASR unavailable", stage="asr")
        adapter = SimpleNamespace(transcribe=unavailable)
        def episode_and_audio(url, timeout):
            return replay(url, timeout) if url == XYZ else b"audio marker"
        failed = self.failure(XYZ, ErrorCode.ASR_UNAVAILABLE, "asr_required", asr_adapter=adapter, fetcher=episode_and_audio)
        self.assertTrue(Path(failed.partial_artifacts["audio_local_path"]).is_file())
        self.assertEqual(Path(failed.partial_artifacts["audio_local_path"]).stem, failed.partial_artifacts["source_id"])
        self.failure(XYZ_SHOW, ErrorCode.FETCH_FAILED, "xiaoyuzhou_show_not_yet_supported", episode_hint="missing entry")

    def test_preferred_language_setup_forwarding(self):
        with patch("knowledge_wiki.cli.run_interactive_setup", return_value={}) as setup:
            code, _ = call_cli("setup", "--json", "--preferred-language", "zh-Hant-TW")
            self.assertEqual(code, 0)
            self.assertEqual(setup.call_args.kwargs["preferred_language"], "zh-Hant-TW")
        code, info = call_cli("init", self.root.parent / "explicit", "--preferred-language", "zh_hant_tw")
        self.assertEqual(code, 0)
        self.assertEqual(info["data"]["preferred_language"], "zh-Hant-TW")

    def test_09_asr_summary_uses_reported_stage_chunks_and_queue(self):
        for live, expected in [
            (None, "No live ASR status."),
            ({"status": "idle", "queued_jobs": 0}, "idle · queued: 0"),
            ({"current_job": {"stage": "transcribing", "chunk_index": 2, "chunk_total": 5, "percent": 40},
              "queued_jobs": 2}, "transcribing · chunk 2/5 (40%) · queued: 2"),
            ({"stage": "loading_model", "current_job": {"chunk_total": 2}, "queued_jobs": 1},
             "loading_model · chunk 0/2 · queued: 1"),
        ]:
            with self.subTest(live=live), patch("knowledge_wiki.asr_manager._probe_health", return_value=live):
                status = asr_status(pkg_root=self.root.parent)
                self.assertEqual(status["progress_summary"], expected)
                self.assertEqual(status["live_status"], live)

    def test_10_init_language_and_legacy_fallback(self):
        with patch.dict(os.environ, {"LC_ALL": "zh_CN.UTF-8"}):
            new = self.root.parent / "second"
            self.assertEqual(detect_system_language(), "zh-CN")
            code, body = call_cli("init", new)
            self.assertEqual(code, 0)
            self.assertEqual(body["data"]["preferred_language"], "zh-CN")
            config = json.loads(self.vault.config_path.read_text())
            del config["preferred_language"]
            self.vault.config_path.write_text(json.dumps(config))
            before = self.vault.config_path.read_bytes()
            self.assertEqual(call_cli("--vault", self.root, "config")[1]["data"]["preferred_language"], "zh-CN")
            result = self.capture(WEB)
            self.assertEqual(self.vault.config_path.read_bytes(), before)
            self.assertFalse(result["preferred_language_configured"])
            self.assertEqual(result["source_language"], "en")
            self.assertTrue(result["needs_translation"])
            self.assertEqual(call_cli("--vault", self.root, "config", "--preferred-language", "en_US")[0], 0)
            self.assertTrue(self.capture(WEB)["preferred_language_configured"])
            self.assertFalse(self.capture(WEB)["needs_translation"])
            self.assertEqual(call_cli("--vault", self.root, "config", "--preferred-language", "auto")[0], 2)
        with patch.dict(os.environ, {}, clear=True), patch("knowledge_wiki.vault.sys.platform", "darwin"):
            with patch("knowledge_wiki.vault.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "de_DE\n")):
                self.assertEqual(detect_system_language(), "de-DE")
            with patch("knowledge_wiki.vault.subprocess.run", side_effect=OSError):
                self.assertEqual(detect_system_language(), "en")

    def test_11_auxiliary_context_and_transcript_duration(self):
        book = self.metadata(self.capture(PAPER))["details"]
        self.assertGreater(len(book["authors"]), 1)
        self.assertIn("cs.CL", book["categories"])
        self.assertTrue(book["abstract"])
        pod = self.capture(PODCAST)
        pod_info = self.metadata(pod)
        self.assertIn("<p>", pod_info["details"]["shownotes"])
        self.assertTrue(pod_info["details"]["description"])
        self.assertGreater(pod["duration_seconds"], 1800)
        self.assertFalse(pod["is_short_clip"])
        video = self.capture(VIDEO)
        video_info = self.metadata(video)
        self.assertEqual(video_info["details"]["chapters"][0], {"start_time": 0, "title": "Intro"})
        self.assertIn("Intro", video_info["details"]["description"])
        self.assertTrue(video["is_short_clip"])
        structured = self.capture(MANIFEST["Hb6xFtCjlzo.html"]["url"])
        structured_meta = self.metadata(structured)
        self.assertEqual(structured_meta["asr_backend"], "youtube-subtitles")
        self.assertEqual(len(structured_meta["details"]["chapters"]), 6)
        self.assertTrue(self.capture(SHORT)["is_short_clip"])
        auto = self.capture(LONG)
        self.assertTrue(any("auto" in warning.lower() for warning in auto["warnings"]), auto)
        self.assertFalse(auto["is_short_clip"])
        for result in (video, pod, auto):
            metadata = self.metadata(result)
            for key in ("source_language", "needs_translation", "preferred_language", "preferred_language_configured",
                        "duration_seconds", "duration_display", "is_short_clip"):
                self.assertEqual(metadata[key], result[key])

    def test_12_fixture_integrity_and_scope(self):
        self.assertEqual(set(MANIFEST), {p.name for p in FIXTURES.iterdir() if p.name != "manifest.json"})
        for name, item in MANIFEST.items():
            with self.subTest(name=name):
                data = (FIXTURES / name).read_bytes()
                self.assertEqual(sha256_bytes(data), item["sha256"])
                self.assertNotRegex(data, rb"(?i)(/Users/|authorization:|set-cookie:|[?&](signature|token|api_key|expire|ipbits)=)")
        skill = (FIXTURES.parents[2] / "skills" / "capture" / "SKILL.md").read_text()
        self.assertNotRegex(skill, r"`(?:wiki|transfolio)\s")
        for phrase in ("MCP_PROFILES", "partial_*", "candidate card", "👉 推荐下一步",
                       "preferred_language_configured", "--include-backfill", "--with-digest", "warnings"):
            self.assertIn(phrase, skill)
        with (patch.dict(os.environ, {"CAPTURE_EVAL_SECRET": "capture-secret-value-6543"}),
              patch("knowledge_wiki.asr_manager._probe_health", return_value=None)):
            configure_asr(self.vault, endpoint="https://example.org/v1/audio/transcriptions", model="example",
                          api_key_env="CAPTURE_EVAL_SECRET")
            self.capture(WEB)
        state = b"".join(p.read_bytes() for p in self.vault.state_dir.rglob("*.json"))
        self.assertIn(b"CAPTURE_EVAL_SECRET", state)
        self.assertNotIn(b"capture-secret-value-6543", state)
        with self.assertRaises(WikiError):
            import_local_file(self.vault, FIXTURES / "import.md", kind="article", source_id="../wiki/escape")
        self.assertFalse((self.root / "wiki" / "escape").exists())


if __name__ == "__main__":
    unittest.main()
