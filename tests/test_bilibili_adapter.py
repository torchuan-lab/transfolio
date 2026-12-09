"""Offline replay of public Bilibili video capture and the ASR recovery path."""

import gzip
import hashlib
import io
import json
import socket
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

from knowledge_wiki.adapters import bilibili
from knowledge_wiki.adapters.bilibili import BilibiliAdapter
from knowledge_wiki.asr import TranscriptDocument, TranscriptSegment
from knowledge_wiki.capture import DEFAULT_ADAPTERS, capture_url
from knowledge_wiki.cli import main
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.vault import init_vault, load_vault

FIXTURES = Path(__file__).parent / "fixtures" / "capture_p1" / "bilibili"
API = "https://api.bilibili.com"
WATCH = "https://www.bilibili.com/video/"
SHORT = "BV1cP4y1F7oD"
SHORT_CID = 724619546
SHORT_AID = 896728496
REGULAR = "BV12iGvzZEDn"
REGULAR_CID = 29732440638
REGULAR_P2_CID = 29732701749
TRACK_LIST = "BV1GJ411x7h7"
TRACK_LIST_CID = 137649199
SHORT_LINK = "https://b23.tv/offline-share"
ZH_SUBTITLE = "https://aisubtitle.hdslb.com/bfs/subtitle/fixture.json"
EN_SUBTITLE = "https://aisubtitle.hdslb.com/bfs/subtitle/fixture.srt"
AUDIO = "https://upos-sz-mirrorcos.bilivideo.com/offline-audio.m4s"
PUBLIC_SUBTITLE = "https://i0.hdslb.com/bfs/subtitle/fcd8b6ceaf9a063e5258657754442ede257ee29f.json"


def fixture(name):
    return (FIXTURES / name).read_bytes()


def view_url(**video_id):
    return f"{API}/x/web-interface/view?{urlencode(video_id)}"


def player_url(bvid, cid):
    return f"{API}/x/player/v2?bvid={bvid}&cid={cid}"


def play_url(bvid, cid):
    return f"{API}/x/player/playurl?bvid={bvid}&cid={cid}&fnval=16"


def api_response(data, code=0):
    return json.dumps({"code": code, "data": data}).encode()


def player_response(*tracks, login_required=False, chapters=()):
    return api_response({
        "subtitle": {"subtitles": tracks, "need_login_subtitle": login_required},
        "view_points": chapters,
    })


class FixtureTests(unittest.TestCase):
    def test_manifest_locks_every_snapshot(self):
        records = json.loads(fixture("manifest.json"))["files"]
        self.assertEqual(set(records), {path.name for path in FIXTURES.iterdir()} - {"manifest.json"})
        for name, record in records.items():
            with self.subTest(snapshot=name):
                self.assertEqual(hashlib.sha256(fixture(name)).hexdigest(), record["sha256"])
                self.assertTrue(record["sanitization"])


class ReplayResponse(io.BytesIO):
    def __init__(self, payload, url):
        super().__init__(payload)
        self.url = url

    def geturl(self):
        return self.url


class BilibiliCaptureTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = scratch / "vault"
        init_vault(self.root, preferred_language="zh-CN")
        self.vault = load_vault(self.root)
        self.head = self.vault.git_head()
        self.wiki = self.wiki_snapshot()
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("network used in offline replay")))
        self.responses = {
            view_url(bvid=SHORT): fixture("view-short.json"),
            view_url(aid=SHORT_AID): fixture("view-short.json"),
            view_url(bvid=REGULAR): fixture("view-regular.json"),
            view_url(bvid=TRACK_LIST): fixture("view-track-list.json"),
            f"{WATCH}{SHORT}/": fixture("watch-short.html"),
            player_url(SHORT, SHORT_CID): fixture("player-empty.json"),
            player_url(REGULAR, REGULAR_CID): fixture("player-empty.json"),
            player_url(REGULAR, REGULAR_P2_CID): fixture("player-empty.json"),
            player_url(TRACK_LIST, TRACK_LIST_CID): fixture("player-empty.json"),
            ZH_SUBTITLE: fixture("subtitle-zh.json"),
            EN_SUBTITLE: fixture("subtitle-en.srt"),
        }
        self.requested = []

    def tearDown(self):
        self.assertEqual(self.vault.git_head(), self.head)
        self.assertEqual(self.wiki_snapshot(), self.wiki)

    def wiki_snapshot(self):
        return {path.relative_to(self.root): path.read_bytes() for path in self.vault.wiki_dir.rglob("*") if path.is_file()}

    def fetch(self, url, timeout):
        self.assertGreater(timeout, 0)
        self.requested.append(url)
        if url not in self.responses:
            raise AssertionError(f"Unexpected fixture URL: {url}")
        payload = self.responses[url]
        if isinstance(payload, Exception):
            raise payload
        return payload

    def capture(self, url, **kwargs):
        return capture_url(self.vault, url, fetcher=self.fetch, **kwargs)

    def registry(self, source_id):
        return json.loads((self.vault.source_registry_dir / f"{source_id}.json").read_text(encoding="utf-8"))

    def metadata(self, result):
        return self.read_json(result["metadata_path"])

    def read_json(self, path):
        return json.loads((self.root / path).read_text(encoding="utf-8"))

    def cli(self, *args):
        stdout = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            code = main(["--vault", str(self.root), *map(str, args)])
        return code, json.loads(stdout.getvalue())

    def failure(self, url, category, *, code=ErrorCode.ASR_UNAVAILABLE, **kwargs):
        with self.assertRaises(WikiError) as caught:
            self.capture(url, **kwargs)
        exc = caught.exception
        self.assertEqual(exc.error_code, code)
        self.assertEqual(exc.repair_hints["failure_category"], category)
        return exc

    def set_subtitles(self, bvid=SHORT, cid=SHORT_CID, *, chapters=()):
        self.responses[player_url(bvid, cid)] = player_response(
            {"lan": "zh-CN", "subtitle_url": ZH_SUBTITLE.removeprefix("https:")},
            {"lan": "en-US", "subtitle_url": EN_SUBTITLE},
            chapters=chapters,
        )

    def test_routing_and_alias_deduplication(self):
        names = [adapter.name for adapter in DEFAULT_ADAPTERS]
        self.assertLess(names.index("bilibili"), names.index("web-article"))
        adapter = BilibiliAdapter()
        for url in (
            f"{WATCH}{SHORT}", f"https://bilibili.com/video/av{SHORT_AID}",
            f"https://m.bilibili.com/video/{SHORT}", SHORT_LINK,
        ):
            with self.subTest(url=url):
                self.assertTrue(adapter.matches(url))
        for url in (
            f"https://www.bilibili.com.example/video/{SHORT}", f"file:///video/{SHORT}",
            f"https://example.org/video/{SHORT}", "https://www.bilibili.com/video/BVbad/",
            "https://www.bilibili.com/read/cv123/", "https://b23.tv/", f"https://[broken/video/{SHORT}",
        ):
            with self.subTest(url=url):
                self.assertFalse(adapter.matches(url))

        self.set_subtitles()
        direct = self.capture(f"{WATCH}{SHORT}/?p=1&spm_id_from=fixture#fixture")
        self.assertEqual(self.metadata(direct)["original_url"], f"{WATCH}{SHORT}/?p=1")
        av = self.capture(f"{WATCH}av{SHORT_AID}/")
        with patch("knowledge_wiki.adapters.bilibili._resolve_short_url", return_value=f"{WATCH}{SHORT}/") as resolve:
            short_link = self.capture(SHORT_LINK)
        resolve.assert_called_once()
        self.assertIn(view_url(aid=SHORT_AID), self.requested)
        for result in (direct, av, short_link):
            self.assertEqual(result["adapter"], "bilibili")
            self.assertEqual(result["source_id"], f"bilibili-{SHORT}")
            self.assertEqual(result["version"], direct["version"])
            self.assertEqual(self.metadata(result)["canonical_url"], f"{WATCH}{SHORT}/")
        self.assertTrue(av["reused"])
        self.assertTrue(short_link["reused"])
        self.assertEqual(len(self.registry(direct["source_id"])["versions"]), 1)

    def test_watch_fallback_and_json_subtitles(self):
        self.responses[view_url(bvid=SHORT)] = api_response(None, code=-412)
        self.set_subtitles()
        result = self.capture(f"{WATCH}{SHORT}/", language="zh-CN")
        metadata = self.metadata(result)
        self.assertIn(f"{WATCH}{SHORT}/", self.requested)
        self.assertIn(ZH_SUBTITLE, self.requested)
        self.assertEqual(metadata["title"], json.loads(fixture("view-short.json"))["data"]["title"])
        self.assertEqual(metadata["details"]["author"], "童晶老师")
        self.assertEqual(metadata["details"]["published"], "2022-05-20")
        self.assertEqual(metadata["duration_seconds"], 31)
        self.assertEqual(metadata["duration_display"], "1 分钟")
        self.assertTrue(metadata["is_short_clip"])
        self.assertEqual(metadata["source_language"], "zh-CN")
        self.assertFalse(metadata["needs_translation"])
        transcript = self.read_json(result["transcript_path"])
        self.assertEqual(transcript["backend"], "bilibili-subtitles")
        self.assertEqual(transcript["segments"], [
            {"id": 1, "start": 0.5, "end": 2.5, "text": "我们先导入绘图库。"},
            {"id": 2, "start": 3, "end": 8.25, "text": "接下来绘制第一个圆。"},
        ])
        evidence = (self.root / result["evidence_path"]).read_text(encoding="utf-8")
        self.assertIn("[SEG-0002] [00:00:03 - 00:00:08] 接下来绘制第一个圆。", evidence)
        self.assertNotIn(ZH_SUBTITLE, evidence)

    def test_multipart_metadata_chapters_and_srt(self):
        self.set_subtitles(REGULAR, REGULAR_CID)
        self.set_subtitles(REGULAR, REGULAR_P2_CID, chapters=[{"from": 0, "to": 40, "content": "Introduction"}])
        first = self.capture(f"{WATCH}{REGULAR}/", language="en-US")
        second = self.capture(f"{WATCH}{REGULAR}/?p=2", language="en-US")
        metadata = self.metadata(second)
        view = json.loads(fixture("view-regular.json"))["data"]
        self.assertEqual((first["source_id"], first["duration_seconds"]), (f"bilibili-{REGULAR}", 200))
        self.assertEqual((second["source_id"], second["duration_seconds"]), (f"bilibili-{REGULAR}-p2", 374))
        self.assertEqual(metadata["canonical_url"], f"{WATCH}{REGULAR}/?p=2")
        self.assertFalse(metadata["is_short_clip"])
        self.assertTrue(metadata["needs_translation"])
        self.assertEqual(metadata["source_language"], "en-US")
        details = metadata["details"]
        self.assertEqual(details["page"], 2)
        self.assertEqual(details["description"], view["desc"])
        self.assertEqual(details["published"], "2025-05-01")
        self.assertEqual(details["parts"][1], {
            "page": 2, "cid": REGULAR_P2_CID, "title": view["pages"][1]["part"], "duration_seconds": 374,
        })
        self.assertEqual(details["chapters"][0]["title"], "Introduction")
        transcript = self.read_json(second["transcript_path"])
        self.assertEqual(transcript["segments"][0]["text"], "Load the graphics library.")
        self.assertEqual(transcript["segments"][1]["end"], 6.75)

    def test_shorts_includes_90_second_boundary(self):
        self.set_subtitles()
        for duration, expected in ((90, True), (91, False)):
            with self.subTest(duration=duration):
                document = json.loads(fixture("view-short.json"))
                document["data"]["duration"] = duration
                document["data"]["pages"][0]["duration"] = duration
                self.responses[view_url(bvid=SHORT)] = json.dumps(document).encode()
                result = self.capture(f"{WATCH}{SHORT}/")
                self.assertEqual(result["duration_seconds"], duration)
                self.assertEqual(self.metadata(result)["is_short_clip"], expected)

    def test_no_subtitles_recapture_and_keep_ready(self):
        url = f"{WATCH}{SHORT}/"
        exc = self.failure(url, "subtitle_unavailable")
        source_id = exc.partial_artifacts["source_id"]
        self.assertEqual(exc.stage, "asr")
        self.assertIn(f"--source-id {source_id}", exc.repair_hints["fallback_command"])
        self.assertIn("folio asr", str(exc.repair_hints))
        self.assertEqual(exc.partial_artifacts["duration_seconds"], 31)
        self.assertTrue(exc.partial_artifacts["is_short_clip"])
        self.assertEqual(self.registry(source_id)["status"], "partial_asr")
        self.assertEqual(self.registry(source_id)["versions"], [])
        self.assertFalse((self.vault.sources_dir / source_id).exists())

        self.set_subtitles()
        result = self.capture(url)
        self.assertEqual(result["source_id"], source_id)
        self.assertEqual(self.registry(source_id)["status"], "ready")
        self.responses[player_url(SHORT, SHORT_CID)] = fixture("player-empty.json")
        self.failure(url, "subtitle_unavailable")
        self.assertEqual(self.registry(source_id)["status"], "ready")
        self.assertEqual(self.registry(source_id)["current_version"], result["version"])

    def test_login_wall_with_one_step_cli_import(self):
        watched = f"{WATCH}{REGULAR}/?p=2"
        self.responses[player_url(REGULAR, REGULAR_P2_CID)] = player_response(
            login_required=True, chapters=[{"from": 0, "to": 40, "content": "Introduction"}],
        )
        with patch("knowledge_wiki.adapters.bilibili._resolve_short_url", return_value=watched):
            exc = self.failure(SHORT_LINK, "subtitle_login_required")
        self.assertEqual(exc.stage, "asr")
        source_id = exc.partial_artifacts["source_id"]
        self.assertEqual(self.registry(source_id)["status"], "partial_asr")
        self.assertIn(f"--source-id {source_id}", exc.repair_hints["fallback_command"])
        code, body = self.cli(
            "import", FIXTURES / "subtitle-en.srt", "--kind", "transcript", "--source-id", source_id, "--lang", "en-US",
        )
        self.assertEqual(code, 0, body)
        result = body["data"]
        metadata = self.metadata(result)
        self.assertEqual(result["source_id"], source_id)
        self.assertEqual(self.registry(source_id)["status"], "ready")
        self.assertEqual(metadata["title"], exc.partial_artifacts["title"])
        self.assertEqual(metadata["original_url"], SHORT_LINK)
        self.assertEqual(metadata["canonical_url"], watched)
        self.assertEqual(metadata["duration_seconds"], 374)
        self.assertEqual(metadata["details"]["chapters"][0]["title"], "Introduction")
        self.assertEqual(metadata["details"]["parts"][1]["cid"], REGULAR_P2_CID)

    def test_asr_transcribes_selected_part_and_removes_temporary_audio(self):
        self.responses[play_url(REGULAR, REGULAR_P2_CID)] = api_response({
            "dash": {"audio": [{"base_url": AUDIO, "bandwidth": 64000}]},
        })
        self.responses[AUDIO] = b"offline ASR input marker"
        seen_paths = []

        def transcribe(path, *, language, duration_seconds):
            self.assertEqual(path.read_bytes(), self.responses[AUDIO])
            self.assertEqual((language, duration_seconds), ("en", 374))
            seen_paths.append(path)
            return TranscriptDocument("local-asr", "offline-model", "en", [
                TranscriptSegment(id=1, start=0, end=4, text="A local ASR result."),
            ], duration_seconds=duration_seconds)

        result = self.capture(f"{WATCH}{REGULAR}/?p=2", asr_adapter=SimpleNamespace(transcribe=transcribe), language="en")
        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].exists())
        self.assertEqual(self.metadata(result)["asr_backend"], "local-asr")
        self.assertEqual(self.metadata(result)["attachments"], [])
        self.assertEqual(self.read_json(result["transcript_path"])["segments"][0]["text"], "A local ASR result.")
        self.assertEqual(self.registry(result["source_id"])["status"], "ready")

    def test_audio_and_asr_failures_remain_resumable(self):
        url = f"{WATCH}{SHORT}/"
        adapter = SimpleNamespace(transcribe=Mock(side_effect=WikiError(ErrorCode.ASR_FAILED, "ASR unavailable")))
        self.responses[play_url(SHORT, SHORT_CID)] = api_response({"dash": {"audio": []}})
        exc = self.failure(url, "audio_fetch_failed", asr_adapter=adapter)
        source_id = exc.partial_artifacts["source_id"]
        self.assertEqual(self.registry(source_id)["status"], "partial_asr")
        adapter.transcribe.assert_not_called()
        self.responses[play_url(SHORT, SHORT_CID)] = api_response({"dash": {"audio": [{"baseUrl": AUDIO}]}})
        self.responses[AUDIO] = b"offline ASR input marker"
        exc = self.failure(url, "asr_failed", code=ErrorCode.ASR_FAILED, asr_adapter=adapter)
        self.assertEqual(self.registry(source_id)["status"], "partial_asr")
        self.assertEqual(exc.partial_artifacts["source_id"], source_id)
        self.assertFalse(adapter.transcribe.call_args.args[0].exists())

    def test_subtitle_fetch_failure_retries_other_tracks(self):
        url = f"{WATCH}{SHORT}/"
        self.set_subtitles()
        self.responses[ZH_SUBTITLE] = b"{invalid json"
        result = self.capture(url, language="zh-CN")
        self.assertEqual(self.metadata(result)["source_language"], "en-US")
        self.responses[EN_SUBTITLE] = HTTPError(EN_SUBTITLE, 502, "Gateway error", {}, None)
        exc = self.failure(url, "subtitle_fetch_failed", language="zh-CN")
        self.assertEqual(exc.stage, "asr")
        self.assertNotIn(EN_SUBTITLE, str(exc.partial_artifacts))

    def test_public_view_tracks_without_urls_are_unavailable(self):
        exc = self.failure(f"{WATCH}{TRACK_LIST}/", "subtitle_unavailable")
        self.assertEqual(self.registry(exc.partial_artifacts["source_id"])["status"], "partial_asr")
        self.assertEqual(self.requested, [view_url(bvid=TRACK_LIST), player_url(TRACK_LIST, TRACK_LIST_CID)])

    def test_public_subtitle_json_preserves_timestamps(self):
        self.responses[player_url(TRACK_LIST, TRACK_LIST_CID)] = player_response(
            {"lan": "en-US", "subtitle_url": PUBLIC_SUBTITLE},
        )
        self.responses[PUBLIC_SUBTITLE] = fixture("subtitle-public.json")
        result = self.capture(f"{WATCH}{TRACK_LIST}/")
        segments = self.read_json(result["transcript_path"])["segments"]
        self.assertEqual(segments, [
            {"id": 1, "start": 18.788, "end": 22.475, "text": "Subtitle cue 1."},
            {"id": 2, "start": 22.767, "end": 26.4, "text": "Subtitle cue 2."},
        ])

    def test_view_subtitles_are_only_used_for_the_matching_part(self):
        document = json.loads(fixture("view-regular.json"))
        document["data"]["subtitle"]["list"] = [{"lan": "ai-zh-CN", "subtitle_url": ZH_SUBTITLE}]
        self.responses[view_url(bvid=REGULAR)] = json.dumps(document).encode()
        self.failure(f"{WATCH}{REGULAR}/?p=2", "subtitle_unavailable")
        self.assertNotIn(ZH_SUBTITLE, self.requested)
        result = self.capture(f"{WATCH}{REGULAR}/")
        self.assertEqual(result["source_language"], "zh-CN")
        self.assertIn(ZH_SUBTITLE, self.requested)

    def test_explicit_subtitle_login_responses_and_unusable_tracks(self):
        url = f"{WATCH}{SHORT}/"
        player = player_url(SHORT, SHORT_CID)
        self.responses[player] = api_response(None, code=-101)
        self.failure(url, "subtitle_login_required")

        self.responses[player] = player_response({"lan": "en", "subtitle_url": EN_SUBTITLE})
        self.responses[EN_SUBTITLE] = HTTPError(EN_SUBTITLE, 401, "Sign in", {}, None)
        self.failure(url, "subtitle_login_required")

        self.responses[player] = player_response({"lan": "en", "subtitle_url": "https://example.org/subtitle.srt"})
        self.failure(url, "subtitle_fetch_failed")
        self.assertNotIn("https://example.org/subtitle.srt", self.requested)

    def test_invalid_parts_and_short_links_stop_before_video_fetch(self):
        for query in ("?p=0", "?p=abc", "?p=1&p=2"):
            with self.subTest(query=query), self.assertRaises(WikiError) as caught:
                self.capture(f"{WATCH}{SHORT}/{query}")
            self.assertEqual(caught.exception.error_code, ErrorCode.INVALID_INPUT)
            self.assertEqual(caught.exception.stage, "route")
        with patch.object(bilibili, "_resolve_short_url", return_value="https://example.org/"):
            self.failure(SHORT_LINK, "short_link_failed", code=ErrorCode.FETCH_FAILED)
        with patch.object(bilibili, "_resolve_short_url", return_value="https://www.bilibili.com/read/cv123"):
            with self.assertRaises(WikiError) as caught:
                self.capture(SHORT_LINK)
            self.assertEqual(caught.exception.error_code, ErrorCode.INVALID_INPUT)
        self.assertEqual(self.requested, [])
        with self.assertRaises(WikiError) as caught:
            self.capture(f"{WATCH}{SHORT}/?p=2")
        self.assertEqual(caught.exception.error_code, ErrorCode.INVALID_INPUT)
        self.assertEqual(self.requested, [view_url(bvid=SHORT)])

    def test_metadata_failures_preserve_public_removal_and_network_reasons(self):
        url = f"{WATCH}{SHORT}/"
        self.responses[view_url(bvid=SHORT)] = api_response(None, code=-404)
        self.responses[url] = b"<html><title>Unavailable</title></html>"
        exc = self.failure(url, "source_unavailable", code=ErrorCode.FETCH_FAILED)
        self.assertEqual(exc.stage, "fetch_metadata")
        self.assertEqual(self.registry(exc.partial_artifacts["source_id"])["status"], "partial_fetch_metadata")
        self.responses[view_url(bvid=SHORT)] = URLError(socket.gaierror("getaddrinfo failed"))
        self.responses[url] = URLError(socket.gaierror("getaddrinfo failed"))
        exc = self.failure(url, "network_restricted", code=ErrorCode.FETCH_FAILED)
        self.assertTrue(exc.repair_hints["network_restricted"])

    def test_description_chapters_when_player_has_no_usable_points(self):
        document = json.loads(fixture("view-short.json"))
        document["data"]["desc"] = "0:00 Setup\n0:10 Drawing"
        del document["data"]["pages"]
        del document["data"]["pubdate"]
        self.responses[view_url(bvid=SHORT)] = json.dumps(document).encode()
        self.set_subtitles(chapters=[{"from": -5, "content": "Invalid chapter"}])
        result = self.capture(f"{WATCH}{SHORT}/")
        details = self.metadata(result)["details"]
        self.assertIsNone(details["published"])
        self.assertEqual(details["chapters"], [
            {"start_time": 0, "title": "Setup"}, {"start_time": 10, "title": "Drawing"},
        ])

    def test_default_http_transport_and_cli_use_managed_asr(self):
        watch_url = f"{WATCH}{SHORT}/"
        self.responses[SHORT_LINK] = b""
        self.responses[watch_url] = gzip.compress(fixture("watch-short.html"))
        self.responses[view_url(bvid=SHORT)] = api_response(None, code=-412)
        self.responses[play_url(SHORT, SHORT_CID)] = api_response({
            "dash": {"audio": [{"baseUrl": "https://example.org/audio.m4s"}, {"baseUrl": AUDIO}]},
        })
        self.responses[AUDIO] = b"offline ASR audio"

        def open_request(request, timeout):
            self.assertEqual(set(request.headers), {"Referer", "User-agent"})
            url = request.full_url
            return ReplayResponse(self.fetch(url, timeout), watch_url if url == SHORT_LINK else url)

        def transcribe(path, *, language, duration_seconds):
            self.assertEqual((language, duration_seconds), ("auto", 31))
            self.assertEqual(path.read_bytes(), b"offline ASR audio")
            return TranscriptDocument("managed-asr", "fixture", "zh", [TranscriptSegment(1, 0, 2, "本地转录。")])

        managed = SimpleNamespace(transcribe=Mock(side_effect=transcribe))
        with (patch.object(bilibili, "build_opener", return_value=SimpleNamespace(open=open_request)),
              patch("knowledge_wiki.cli.resolve_asr_adapter", return_value=managed) as resolve):
            code, body = self.cli("capture", f"{SHORT_LINK}?spm_id_from=fixture", "--download-media")
        self.assertEqual(code, 0, body)
        self.assertEqual(resolve.call_args.args, ("auto",))
        self.assertEqual(self.metadata(body["data"])["original_url"], SHORT_LINK)
        self.assertEqual(self.metadata(body["data"])["canonical_url"], watch_url)
        self.assertIn("temporary", " ".join(body["data"]["warnings"]))
        playback_url = play_url(SHORT, SHORT_CID)
        self.assertLess(self.requested.index(playback_url), self.requested.index(AUDIO))
        self.assertFalse(managed.transcribe.call_args.args[0].exists())
        self.assertNotIn("https://example.org/audio.m4s", self.requested)

    def test_transport_revalidates_redirect_and_request_destinations(self):
        request = Request(SHORT_LINK)
        handler = bilibili._PublicRedirect()
        watch_url = f"{WATCH}{SHORT}/"
        redirect = handler.redirect_request(request, None, 302, "Found", {}, watch_url)
        self.assertEqual(redirect.full_url, watch_url)
        for invalid in ("https://example.org/", "https://www.bilibili.com:invalid/", "http://www.bilibili.com/"):
            with self.subTest(url=invalid), self.assertRaises(URLError):
                handler.redirect_request(request, None, 302, "Found", {}, invalid)
            with self.assertRaises(URLError):
                bilibili._open_public(invalid, 1)
