"""Offline tests for YouTube channel routing, podcast episode discovery, and channel/show/topic subscriptions."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

from knowledge_wiki.capture import capture_url
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.feeds import (
    add_subscription,
    check_subscriptions,
    format_duration_display,
    is_youtube_channel_or_playlist_url,
    list_episodes,
    list_subscriptions,
    normalize_subscription_policy,
    remove_subscription,
    same_show_episode,
    update_subscription_policy,
)
from knowledge_wiki.mcp_server import KnowledgeWikiMcpServer
from knowledge_wiki.query import vault_status
from knowledge_wiki.vault import init_vault, load_vault, sha256_bytes

SAMPLE_YT_HANDLE_HTML = b'<html><head><link rel="alternate" type="application/rss+xml" href="https://www.youtube.com/feeds/videos.xml?channel_id=UC1234567890abcdefghij"/></head></html>'
SAMPLE_YT_ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
  <title>Dwarkesh Podcast</title>
  <entry>
    <id>yt:video:vid00000001</id>
    <yt:videoId>vid00000001</yt:videoId>
    <title>Scaling Local Reasoning Models</title>
    <published>2026-11-28T10:00:00+00:00</published>
  </entry>
  <entry>
    <id>yt:video:vid00000002</id>
    <yt:videoId>vid00000002</yt:videoId>
    <title>Verifiable Rewards in Coding Agents</title>
    <published>2026-11-20T10:00:00+00:00</published>
  </entry>
</feed>
"""

SAMPLE_YT_WATCH_V1 = (
    '<html><script>var ytInitialPlayerResponse = '
    + json.dumps(
        {
            "videoDetails": {"videoId": "vid00000001", "title": "Scaling Local Reasoning Models", "author": "Dwarkesh Podcast", "lengthSeconds": "60"},
            "captions": {
                "playerCaptionsTracklistRenderer": {
                    "captionTracks": [
                        {"baseUrl": "https://www.youtube.com/api/timedtext?v=vid00000001&lang=en", "languageCode": "en"}
                    ]
                }
            },
        }
    )
    + ";</script></html>"
).encode("utf-8")

SAMPLE_YT_JSON3 = json.dumps(
    {"events": [{"tStartMs": 0, "dDurationMs": 5000, "segs": [{"utf8": "Local reasoning needs tight verifiers."}]}]}
).encode("utf-8")

SAMPLE_POD_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:podcast="https://podcastindex.org/namespace/1.0">
  <channel>
    <title>Systems Engineering Weekly</title>
    <item>
      <title>Ep 10: Local-First Knowledge Bases</title>
      <guid>sew-ep-10</guid>
      <pubDate>Tue, 01 Dec 2026 08:00:00 GMT</pubDate>
      <podcast:transcript url="https://sew.example/ep10.vtt" type="text/vtt" language="en"/>
    </item>
    <item>
      <title>Ep 9: Git as an Audit Log</title>
      <guid>sew-ep-9</guid>
      <pubDate>Tue, 24 Nov 2026 08:00:00 GMT</pubDate>
      <podcast:transcript url="https://sew.example/ep9.vtt" type="text/vtt" language="en"/>
    </item>
  </channel>
</rss>
"""

SAMPLE_VTT = b"WEBVTT\n\n00:00:00.000 --> 00:00:08.000\nLocal-first Markdown plus Git beats opaque vector stores.\n"

SAMPLE_BILIBILI_RSS = b"""<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
<channel><title>Public uploads</title>
<item><title>Upload</title><guid>BV1abcdefghi</guid><link>https://example.test/posts/1</link>
<itunes:duration>10:23</itunes:duration></item>
<item><title>Duplicate</title><guid>copy</guid><link>https://m.bilibili.com/video/BV1abcdefghi?share=1</link></item>
<item><title>Unrelated</title><guid>other</guid><link>https://example.test/video/BV2abcdefghi</link></item>
</channel></rss>"""

SAMPLE_ARXIV_SEARCH_HTML = b"""<!doctype html><html><body>
<ol class="breathe-horizontal">
  <li class="arxiv-result">
    <div class="is-marginless">
      <p class="list-title"><a href="https://arxiv.org/abs/2612.01111">arXiv:2612.01111</a></p>
      <div class="tags"><span class="tag is-small is-link">cs.AI</span><span class="tag is-small is-grey">cs.CL</span></div>
    </div>
    <p class="title is-5 mathjax">Agent Distillation with Verifiable Local Rewards</p>
    <p class="abstract mathjax"><span class="abstract-short">We train a 9B local model with deterministic checks.</span></p>
    <p class="is-size-7"><span class="has-text-black-bis">Submitted</span> 1 December, 2026;</p>
  </li>
  <li class="arxiv-result">
    <div class="is-marginless">
      <p class="list-title"><a href="https://arxiv.org/abs/2611.09999">arXiv:2611.09999</a></p>
      <div class="tags"><span class="tag is-small is-link">q-bio.NC</span></div>
    </div>
    <p class="title is-5 mathjax">Unrelated Biology Paper</p>
    <p class="abstract mathjax"><span class="abstract-short">Cell signaling dynamics.</span></p>
    <p class="is-size-7"><span class="has-text-black-bis">Submitted</span> 20 November, 2026;</p>
  </li>
</ol>
</body></html>"""


class TestFeedsAndSubscriptions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        home = self.root / "home"
        home.mkdir()
        cfg = home / ".gitconfig"
        cfg.write_text("[user]\n\tname = Feed Tester\n\temail = feed@example.test\n", encoding="utf-8")
        self._old_env = dict(os.environ)
        os.environ["HOME"] = str(home)
        os.environ["GIT_CONFIG_GLOBAL"] = str(cfg)
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        self.vault_dir = self.root / "vault"
        init_vault(self.vault_dir, attachments_dir=self.root / "attachments")
        self.vault = load_vault(self.vault_dir)

        self.responses = {
            "https://www.youtube.com/@DwarkeshPatel": SAMPLE_YT_HANDLE_HTML,
            "https://www.youtube.com/feeds/videos.xml?channel_id=UC1234567890abcdefghij": SAMPLE_YT_ATOM,
            "https://www.youtube.com/watch?v=vid00000001": SAMPLE_YT_WATCH_V1,
            "https://sew.example/rss.xml": SAMPLE_POD_RSS,
            "https://sew.example/ep10.vtt": SAMPLE_VTT,
        }

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def _fetch(self, url: str, _timeout: int) -> bytes:
        if "timedtext" in url:
            return SAMPLE_YT_JSON3
        if "arxiv.org/api/query" in url:
            raise HTTPError(url, 503, "Atom unavailable", {}, None)
        if "arxiv.org/search/" in url:
            return SAMPLE_ARXIV_SEARCH_HTML
        if url not in self.responses:
            raise RuntimeError(f"Unexpected URL: {url}")
        return self.responses[url]

    def _set_capture_status(self, source_id: str, status: str, *, last_error: object = None) -> None:
        self.vault.source_registry_dir.mkdir(parents=True, exist_ok=True)
        record = {"source_id": source_id, "status": status, "last_error": last_error}
        (self.vault.source_registry_dir / f"{source_id}.json").write_text(json.dumps(record), encoding="utf-8")

    def test_legacy_subscription_pre_triage_default_is_mode_specific_and_read_only(self):
        for mode in ("notify", "capture", "skim", "digest"):
            raw = {"mode": mode}
            self.assertEqual(normalize_subscription_policy(raw)["pre_triage_before_asr"], mode in {"skim", "digest"})
            self.assertEqual(raw, {"mode": mode})
        self.assertFalse(normalize_subscription_policy({"mode": "skim", "pre_triage_before_asr": False})["pre_triage_before_asr"])
        with self.assertRaises(WikiError):
            normalize_subscription_policy({"mode": "skim", "pre_triage_before_asr": 1})

    def test_legacy_subscription_policy_defaults(self) -> None:
        from knowledge_wiki.feeds import normalize_subscription_policy
        legacy = {"sub_id": "old", "kind": "youtube_channel", "created_at": "2026-11-20T10:00:00Z"}
        policy = normalize_subscription_policy(legacy)
        self.assertEqual(policy["mode"], "notify")
        self.assertEqual(policy["auto_since"], "2026-11-20")
        self.assertEqual(policy["min_duration_seconds"], 300)
        self.assertEqual(policy["exclude_keywords"], [])
        self.assertNotIn("mode", legacy)

    def test_duration_display_rounding_and_missing_values(self) -> None:
        self.assertEqual(format_duration_display(None), "-")
        self.assertEqual(format_duration_display(4050), "68 分钟")
        self.assertEqual(format_duration_display(45), "1 分钟")

    def test_show_group_suggestion_leaves_association_to_user(self) -> None:
        space = "https://space.bilibili.com/280780745"
        group = "zhang-interviews"
        video = {
            "bvid": "BV1V71NzKEJ3", "mid": 280780745,
            "author": "张小珺商业访谈录 的 bilibili 空间", "title": "邓煜访谈", "created": 1795996800,
        }
        self.responses[f"{space}/upload/video"] = (
            b"<script>window.__INITIAL_STATE__ = " + json.dumps({"list": {"vlist": [video]}}).encode() + b"</script>"
        )
        self.responses["https://sew.example/rss.xml"] = SAMPLE_POD_RSS.replace(
            b"Systems Engineering Weekly", "张小珺Jùn｜商业访谈录".encode(),
        )
        bili = add_subscription(self.vault, url=space, fetcher=self._fetch, canonical_show_group=group)
        added = add_subscription(self.vault, url="https://sew.example/rss.xml", fetcher=self._fetch)
        self.assertNotIn("canonical_show_group", added["subscription"])
        suggestions = added["show_group_suggestions"]
        self.assertEqual([(row["sub_id"], row["canonical_show_group"]) for row in suggestions],
                         [(bili["subscription"]["sub_id"], group)])
        sid = added["subscription"]["sub_id"]
        self.assertNotIn("canonical_show_group", [sub for sub in list_subscriptions(self.vault) if sub["sub_id"] == sid][0])
        with self.assertRaisesRegex(WikiError, "lowercase kebab-case"):
            update_subscription_policy(self.vault, sid, canonical_show_group="Bad/Path")
        updated = update_subscription_policy(self.vault, sid, canonical_show_group=group)
        self.assertEqual(updated["canonical_show_group"], group)
        checked = check_subscriptions(self.vault, sub_id=sid, fetcher=self._fetch)["results"][0]
        self.assertEqual(checked["canonical_show_group"], group)
        with self.assertRaisesRegex(WikiError, "applies to video channels and podcasts"):
            add_subscription(self.vault, query="unsupported", canonical_show_group=group, fetcher=self._fetch)

    def test_same_show_episode_cutoffs_and_explicit_link(self) -> None:
        video = {"title": "对数学家邓煜的3小时访谈：纯人类菲尔兹奖", "published": "2026-12-03",
                 "duration_seconds": 100, "url": "https://www.bilibili.com/video/BV1V71NzKEJ3/"}
        podcast = {"title": "159. 对数学家邓煜的3小时访谈：纯人类菲尔兹奖", "published": "Thu, 10 Dec 2026 08:00:00 GMT",
                   "duration_seconds": 70, "episode_url": "https://podcast.example/episodes/159"}
        self.assertTrue(same_show_episode(video, podcast))
        self.assertTrue(same_show_episode({**video, "duration_seconds": None}, podcast))
        self.assertFalse(same_show_episode(video, {**podcast, "published": "2026-12-11"}))
        self.assertFalse(same_show_episode(video, {**podcast, "duration_seconds": 69}))
        self.assertFalse(same_show_episode(video, {**podcast, "published": ""}))
        link = "https://m.bilibili.com/video/BV1V71NzKEJ3/?utm_source=podcast"
        linked = {**podcast, "title": "A different title", "description": f'<a href="{link}">Video</a>'}
        self.assertTrue(same_show_episode(video, linked))
        self.assertFalse(same_show_episode(video, {**linked, "duration_seconds": 69}))
        self.assertFalse(same_show_episode(video, {**linked, "description": link.replace("m.bilibili.com", "m.bilibili.com.example")}))
        self.assertTrue(same_show_episode({**video, "title": "abcd"}, {**podcast, "title": "abce"}))
        self.assertFalse(same_show_episode({**video, "title": "abcd"}, {**podcast, "title": "abzz"}))

    def test_same_show_episode_requires_compatible_ordinals_for_title_matching(self) -> None:
        video = {"title": "Episode 159: Weekly News", "published": "2026-12-02",
                 "duration_seconds": 3600, "url": "https://www.bilibili.com/video/BV1V71NzKEJ3/"}
        podcast = {"title": "Episode 160: Weekly News", "published": "2026-12-09",
                   "duration_seconds": 3600, "episode_url": "https://podcast.example/episodes/160"}
        self.assertFalse(same_show_episode(video, podcast))
        for title in ("第１６０期：Weekly News", "【完整版】Episode 160: Weekly News", "[Full Episode] Episode 160: Weekly News"):
            with self.subTest(title=title):
                self.assertFalse(same_show_episode(video, {**podcast, "title": title}))

        for title in (
            "Ep. #0159 Weekly News", "０１５９．Weekly News", "第０１５９期：Weekly News", "Weekly News",
            "[Full Episode] Ep. 159: 【视频版】Weekly News",
        ):
            with self.subTest(title=title):
                self.assertTrue(same_show_episode(video, {**podcast, "title": title}))

        linked = {**podcast, "peer_urls": ["https://m.bilibili.com/video/BV1V71NzKEJ3/?utm_source=podcast"]}
        self.assertTrue(same_show_episode(video, linked))
        self.assertFalse(same_show_episode(video, {**linked, "published": "2026-12-10"}))
        self.assertFalse(same_show_episode(video, {**linked, "duration_seconds": 2519}))
        self.assertFalse(same_show_episode(video, {**linked, "peer_urls": ["https://space.bilibili.com/280780745"]}))

    def test_topic_atom_keeps_complete_abstract_and_canonical_id(self) -> None:
        abstract = "Full abstract text " * 20 + "Tail marker."
        requested = []

        def get(url: str, _timeout: int) -> bytes:
            requested.append(url)
            self.assertEqual(urlparse(url).path, "/api/query")
            return f"""<feed xmlns="http://www.w3.org/2005/Atom">
              <entry><id>https://arxiv.org/abs/2612.01111v3</id><title>Selected paper</title>
                <summary>{abstract}</summary><published>2026-12-01T00:00:00Z</published>
                <author><name>Local Author</name></author><category term="cs.AI"/></entry>
              <entry><id>https://arxiv.org/abs/2612.01112v1</id><title>Other paper</title>
                <summary>Metadata otherwise valid.</summary><published>2026-12-01T00:00:00Z</published>
                <category term="cs.DS"/></entry>
            </feed>""".encode()

        added = add_subscription(self.vault, query="agent distillation", categories=["cs.AI"], fetcher=get)
        self.assertEqual(len(requested), 1)
        item, = added["recent_items"]
        self.assertEqual(item["arxiv_id"], "2612.01111")
        self.assertEqual(item["resolved_id"], "2612.01111v3")
        self.assertTrue(item["abstract_complete"])
        self.assertEqual(item["abstract"], abstract)
        self.assertEqual(item["abstract_preview"], abstract[:240])
        self.assertEqual(item["authors"], ["Local Author"])

    def test_topic_html_fallback_unfolds_explicit_full_abstract(self) -> None:
        abstract = "Full publisher abstract " * 20 + "With a complete final sentence."

        def get(url: str, _timeout: int) -> bytes:
            if urlparse(url).path == "/api/query":
                raise HTTPError(url, 503, "Atom unavailable", {}, None)
            return f"""<li class="arxiv-result">
              <a href="https://arxiv.org/abs/2612.01111">arXiv identifier</a>
              <p class="title is-5 mathjax">Selected paper</p>
              <p class="authors"><span>Authors:</span><a href="/search/?query=author">Local Author</a></p>
              <span class="abstract-short">A short excerpt. ▽ More</span>
              <span class="abstract-full is-hidden" id="2612.01111v3-abstract-full">
                <span class="search-hit mathjax">Full</span>{abstract.removeprefix("Full")} <a class="toggle">△ Less</a>
              </span>
            </li>""".encode()

        added = add_subscription(self.vault, query="local research", fetcher=get)
        item, = added["recent_items"]
        self.assertTrue(item["abstract_complete"])
        self.assertEqual(item["abstract"], abstract)
        self.assertEqual(item["resolved_id"], "2612.01111v3")
        self.assertEqual(item["authors"], ["Local Author"])

    def test_topic_atom_rate_limit_does_not_attempt_html(self) -> None:
        def get(url: str, _timeout: int) -> bytes:
            self.assertEqual(urlparse(url).path, "/api/query")
            raise HTTPError(url, 429, "Rate limited", {}, None)

        with self.assertRaisesRegex(WikiError, "429"):
            add_subscription(self.vault, query="local research", fetcher=get)
        self.assertEqual(list_subscriptions(self.vault), [])

    def test_bilibili_public_uploads_match_direct_capture_ids(self) -> None:
        space = "https://space.bilibili.com/5678"
        video = {"bvid": "BV1abcdefghi", "mid": 5678, "author": "Uploader", "title": "Upload",
                 "created": 1796112000, "length": "10:23"}
        uploads = [video, video, {**video, "bvid": "BV2abcdefghi", "mid": 9999}]
        self.responses[f"{space}/upload/video"] = (
            b"<script>window.__INITIAL_STATE__ = "
            + json.dumps({"data": {"list": {"vlist": uploads}}}).encode()
            + b";</script>"
        )
        added = add_subscription(self.vault, url=f"{space}/upload/video", fetcher=self._fetch)
        sub = added["subscription"]
        self.assertEqual((sub["kind"], sub["target"], sub["min_duration_seconds"]),
                         ("bilibili_channel", space, 300))
        self.assertEqual(added["discovery_route"], "native")
        items = added["recent_items"]
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]["source_id"], items[0]["url"], items[0]["duration_seconds"]),
                         ("bilibili-BV1abcdefghi", "https://www.bilibili.com/video/BV1abcdefghi/", 623.0))
        self._set_capture_status(items[0]["source_id"], "ready")
        preview = list_episodes(self.vault, space, fetcher=self._fetch)
        self.assertEqual(preview["subscription_id"], sub["sub_id"])
        self.assertTrue(preview["items"][0]["already_captured"])

    def test_bilibili_block_and_cooldown_only_use_configured_public_rss(self) -> None:
        space = "https://space.bilibili.com/5678"
        native, rss = f"{space}/upload/video", "https://example.test/bili.xml"
        self.responses[native] = b'<script>window.__INITIAL_STATE__ = {"list":{"vlist":[]}}</script>'
        added = add_subscription(self.vault, url=space, fetcher=self._fetch)
        sub_id = added["subscription"]["sub_id"]
        for invalid in (
            "", "http://127.0.0.1/feed", "https://user:pass@example.test/bili.xml",
            *(f"{rss}?{key}=test-secret" for key in ("apiKey", "authToken", "Authorization")),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(WikiError):
                update_subscription_policy(self.vault, sub_id, rss_fallback=invalid)
        self.assertNotIn("rss_fallback", list_subscriptions(self.vault)[0])
        self.assertEqual(update_subscription_policy(self.vault, sub_id, rss_fallback=rss)["rss_fallback"], rss)
        path = self.vault.state_dir / "subscriptions.json"
        before = path.read_bytes()

        for denial in (HTTPError(native, 412, "Precondition Failed", {}, None), b'{"code":-352}'):
            with self.subTest(denial=denial):
                requests = []

                def get(url: str, _timeout: int, *, denial=denial, requests=requests) -> bytes:
                    requests.append(url)
                    if url == native:
                        if isinstance(denial, HTTPError):
                            raise denial
                        return denial
                    self.assertEqual(url, rss)
                    return SAMPLE_BILIBILI_RSS

                fresh = check_subscriptions(self.vault, fetcher=get)["results"][0]
                self.assertEqual(requests, [native, rss])
                self.assertTrue(fresh["ok"])
                self.assertTrue(fresh["bilibili_blocked"])
                self.assertEqual(fresh["discovery_route"], "rss_fallback")
                self.assertEqual([item["source_id"] for item in fresh["new_items"]], ["bilibili-BV1abcdefghi"])
                self.assertEqual(fresh["new_items"][0]["duration_seconds"], 623.0)
                requests.clear()
                in_cooldown = check_subscriptions(
                    self.vault, fetcher=get,
                    discovery_cooldowns={sub_id: "2026-12-09T04:00:00Z"},
                    now_iso="2026-12-09T00:00:00Z",
                )["results"][0]
                self.assertEqual(requests, [rss])
                self.assertNotIn("bilibili_blocked", in_cooldown)
                self.assertEqual(in_cooldown["discovery_route"], "rss_fallback")
        self.assertEqual(path.read_bytes(), before)

    def test_bilibili_public_page_recommendations_do_not_count_as_uploads(self) -> None:
        space = "https://space.bilibili.com/5678"
        self.responses[f"{space}/upload/video"] = (
            b'<a href="https://www.bilibili.com/video/BV1abcdefghi/">Recommendation</a>'
        )
        with self.assertRaises(WikiError) as context:
            list_episodes(self.vault, space, fetcher=self._fetch)
        self.assertIn("public RSS fallback", context.exception.repair_hints["action"])
        self.assertNotIn("bilibili_blocked", context.exception.repair_hints)

    def test_apple_uses_storefront_fallback_then_keeps_rss_and_legacy_episode_identity(self) -> None:
        apple = "https://podcasts.apple.com/jp/podcast/systems/id123456789"
        rss = "https://sew.example/rss.xml"
        requests = []

        def get(url: str, timeout: int) -> bytes:
            requests.append(url)
            if url.startswith("https://itunes.apple.com/lookup?"):
                query = parse_qs(urlparse(url).query)
                results = [{"collectionId": 123456789, "feedUrl": rss}] if query["country"] == ["us"] else []
                return json.dumps({"results": results}).encode()
            return self._fetch(url, timeout)

        added = add_subscription(self.vault, url=apple, region=" CA ", fetcher=get)
        sub = added["subscription"]
        self.assertEqual(sub["region"], "ca")
        self.assertEqual(sub["resolved_feed_url"], rss)
        self.assertEqual([parse_qs(urlparse(url).query)["country"][0] for url in requests[:-1]],
                         ["jp", "ca", "us"])
        legacy_capture = "apple-123456789-987654321"
        version = "1234567890ab"
        self._set_capture_status(legacy_capture, "ready")
        registry_path = self.vault.source_registry_dir / f"{legacy_capture}.json"
        record = json.loads(registry_path.read_text())
        registry_path.write_text(json.dumps({**record, "current_version": version}))
        metadata_path = self.vault.sources_dir / legacy_capture / version / "metadata.json"
        metadata_path.parent.mkdir(parents=True)
        metadata_path.write_text(json.dumps({"details": {"feed_url": rss}, "source_revision": "sew-ep-10"}))
        subscriptions_path = self.vault.state_dir / "subscriptions.json"
        subscriptions = json.loads(subscriptions_path.read_text())
        old_hash = sha256_bytes(b"sew-ep-9")[:10]
        subscriptions["subscriptions"][0]["seen_item_ids"] = [f"apple-123456789-{old_hash}"]
        subscriptions_path.write_text(json.dumps(subscriptions))

        requests.clear()
        result = check_subscriptions(self.vault, fetcher=get)["results"][0]
        self.assertEqual(requests, [rss])
        self.assertEqual(result["new_count"], 0)
        first, second = result["items"]
        self.assertEqual(first["source_id"], added["recent_items"][0]["source_id"])
        self.assertTrue(first["source_id"].startswith("rss-"))
        self.assertEqual(first["captured_source_id"], legacy_capture)
        self.assertFalse(second["is_new"])
        self.assertFalse(second["already_captured"])

        alternate_rss = "https://sew.example/other.xml"
        self.responses[alternate_rss] = SAMPLE_POD_RSS
        self.assertFalse(list_episodes(self.vault, alternate_rss, fetcher=get)["items"][0]["already_captured"])
        self.assertEqual(update_subscription_policy(self.vault, sub["sub_id"], region=" GB ")["region"], "gb")

    def test_invalid_apple_track_selectors_are_rejected_before_discovery(self) -> None:
        def unexpected_request(url: str, _timeout: int) -> bytes:
            self.fail(f"Unexpected URL: {url}")

        for path, selector in (("us/podcast", "i=1&i=2"), ("podcast", "i=")):
            apple = f"https://podcasts.apple.com/{path}/systems/id123456789?{selector}"
            with self.subTest(url=apple), self.assertRaises(WikiError) as context:
                list_episodes(self.vault, apple, fetcher=unexpected_request)
            self.assertEqual(context.exception.error_code, ErrorCode.INVALID_INPUT)

    def test_youtube_channel_interception_episode_selection_and_subscribe_prompt(self) -> None:
        self.assertTrue(is_youtube_channel_or_playlist_url("https://www.youtube.com/@DwarkeshPatel"))
        self.assertTrue(is_youtube_channel_or_playlist_url("https://www.youtube.com/channel/UC1234567890abcdefghij"))
        self.assertTrue(is_youtube_channel_or_playlist_url("https://www.youtube.com/playlist?list=PL12345"))
        self.assertFalse(is_youtube_channel_or_playlist_url("https://www.youtube.com/watch?v=vid00000001"))

        self._set_capture_status("youtube-vid00000001", "ready")
        self._set_capture_status("youtube-vid00000002", "partial_transcript", last_error={"stage": "transcribe"})
        # Capturing a YouTube channel without --episode must NOT hit WebArticleAdapter; it prompts episode selection + subscribe,
        # filtering out the 45s short clip (vid00000001) by default.
        with self.assertRaises(WikiError) as ctx:
            capture_url(self.vault, "https://www.youtube.com/@DwarkeshPatel", fetcher=self._fetch)
        self.assertEqual(ctx.exception.stage, "select_episode")
        hints = ctx.exception.repair_hints
        self.assertEqual(hints["container_kind"], "youtube_channel")
        self.assertTrue(hints["ask_subscribe"])
        self.assertEqual(len(hints["recent_episodes"]), 1)
        self.assertEqual([ep["source_id"] for ep in hints["recent_episodes"]], ["youtube-vid00000002"])
        self.assertEqual([ep["capture_status"] for ep in hints["recent_episodes"]], ["partial"])
        self.assertEqual([ep["duration_display"] for ep in hints["recent_episodes"]], ["-"])
        self.assertEqual([ep["is_short_clip"] for ep in hints["recent_episodes"]], [False])

        # Capturing with explicit --episode still resolves the short clip directly and attaches feed_discovery.ask_subscribe.
        cap = capture_url(
            self.vault,
            "https://www.youtube.com/@DwarkeshPatel",
            episode_hint="Scaling Local",
            fetcher=self._fetch,
        )
        self.assertEqual(cap["source_id"], "youtube-vid00000001")
        self.assertTrue(cap["feed_discovery"]["ask_subscribe"])
        self.assertEqual(cap["feed_discovery"]["container_kind"], "youtube_channel")

        # Listing episodes filters out shorts by default, and shows both when include_shorts=True.
        eps_default = list_episodes(self.vault, "https://www.youtube.com/@DwarkeshPatel", fetcher=self._fetch)
        self.assertEqual([item["source_id"] for item in eps_default["items"]], ["youtube-vid00000002"])
        self.assertEqual(eps_default["filtered_shorts_count"], 1)
        self.assertTrue(eps_default["ask_subscribe"])

        eps = list_episodes(
            self.vault, "https://www.youtube.com/@DwarkeshPatel", fetcher=self._fetch, include_shorts=True,
        )
        self.assertTrue(eps["items"][0]["already_captured"])
        self.assertFalse(eps["items"][1]["already_captured"])
        self.assertEqual([item["capture_status"] for item in eps["items"]], ["captured", "partial"])
        self.assertEqual([item["duration_display"] for item in eps["items"]], ["1 分钟", "-"])
        self.assertTrue(eps["ask_subscribe"])

    def test_subscriptions_lifecycle_youtube_podcast_and_research_topic(self) -> None:
        # 1) Subscribe to YouTube channel, Podcast RSS, and Research Topic.
        sub_yt = add_subscription(self.vault, url="https://www.youtube.com/@DwarkeshPatel", fetcher=self._fetch)
        self.assertTrue(sub_yt["created"])
        yt_id = sub_yt["subscription"]["sub_id"]

        # Re-subscribing same channel is idempotent.
        sub_yt2 = add_subscription(self.vault, url="https://www.youtube.com/channel/UC1234567890abcdefghij", fetcher=self._fetch)
        self.assertFalse(sub_yt2["created"])
        self.assertEqual(sub_yt2["subscription"]["sub_id"], yt_id)

        sub_pod = add_subscription(self.vault, url="https://sew.example/rss.xml", fetcher=self._fetch)
        self.assertTrue(sub_pod["created"])
        pod_id = sub_pod["subscription"]["sub_id"]

        # Capturing podcast RSS after subscribing sets feed_discovery.ask_subscribe=False.
        pod_cap = capture_url(self.vault, "https://sew.example/rss.xml", fetcher=self._fetch)
        self.assertFalse(pod_cap["feed_discovery"]["ask_subscribe"])
        self.assertTrue(pod_cap["feed_discovery"]["already_subscribed"])

        sub_topic = add_subscription(
            self.vault,
            query="agent distillation",
            categories=["cs.AI", "cs.CL"],
            link_topic="agent-distillation",
            fetcher=self._fetch,
        )
        self.assertTrue(sub_topic["created"])
        # Category filter must keep cs.AI paper and exclude q-bio.NC paper.
        self.assertEqual(len(sub_topic["recent_items"]), 1)
        self.assertEqual(sub_topic["recent_items"][0]["arxiv_id"], "2612.01111")
        self.assertFalse(sub_topic["recent_items"][0]["abstract_complete"])
        self.assertNotIn("abstract", sub_topic["recent_items"][0])

        self.assertEqual(len(list_subscriptions(self.vault)), 3)
        st = vault_status(self.vault)
        self.assertEqual(st["subscriptions_count"], 3)

        # 2) Check subscriptions: ep10 already captured -> only ep9 is new for podcast; 1 non-short new for YT; 1 new for topic.
        self._set_capture_status("youtube-vid00000001", "ready")
        self._set_capture_status("youtube-vid00000002", "partial_transcript", last_error={"stage": "transcribe"})
        chk = check_subscriptions(self.vault, fetcher=self._fetch)
        self.assertEqual(chk["checked_count"], 3)
        by_id = {r["sub_id"]: r for r in chk["results"]}
        self.assertEqual(by_id[yt_id]["new_count"], 1)
        self.assertEqual(by_id[yt_id]["filtered_shorts_count"], 1)
        self.assertEqual(by_id[pod_id]["new_count"], 1)
        self.assertEqual(by_id[sub_topic["subscription"]["sub_id"]]["new_count"], 1)
        yt_items = by_id[yt_id]["items"]
        self.assertEqual([item["capture_status"] for item in yt_items], ["partial"])
        self.assertEqual([item["duration_display"] for item in yt_items], ["-"])

        # With include_shorts=True, the captured 45s short clip is also visible.
        chk_all = check_subscriptions(self.vault, sub_id=yt_id, fetcher=self._fetch, include_shorts=True)
        self.assertEqual(
            [item["capture_status"] for item in chk_all["results"][0]["items"]],
            ["captured", "partial"],
        )

        # 3) Check with mark_seen=True -> subsequent check shows 0 new items!
        check_subscriptions(self.vault, mark_seen=True, fetcher=self._fetch)
        chk2 = check_subscriptions(self.vault, fetcher=self._fetch)
        self.assertEqual(chk2["total_new_items"], 0)

        # 4) MCP tools work end-to-end.
        mcp = KnowledgeWikiMcpServer(default_vault=self.vault_dir, fetcher=self._fetch)
        mcp_list = json.loads(mcp.call_tool("wiki_feed_list", {})["content"][0]["text"])
        self.assertEqual(mcp_list["data"]["count"], 3)
        mcp_eps = json.loads(
            mcp.call_tool("wiki_list_episodes", {"url": "https://www.youtube.com/@DwarkeshPatel"})["content"][0]["text"]
        )
        self.assertTrue(mcp_eps["data"]["already_subscribed"])

        # 5) Remove subscription preserves captured sources.
        rem = remove_subscription(self.vault, pod_id)
        self.assertEqual(rem["remaining_count"], 2)
        self.assertTrue((self.vault_dir / pod_cap["evidence_path"]).is_file())

    def test_xiaoyuzhou_podcast_show_page_discovery_and_subscription(self) -> None:
        show_url = "https://www.xiaoyuzhoufm.com/podcast/60502e253c92d4f62c2a9577"
        next_data = {
            "props": {
                "pageProps": {
                    "podcast": {
                        "pid": "60502e253c92d4f62c2a9577",
                        "title": "十字路口Crossing",
                        "episodes": [
                            {
                                "eid": "ep001",
                                "title": "端侧AI正在迎来历史性拐点？",
                                "pubDate": "2026-11-24T16:15:45.332Z",
                                "duration": 4050,
                                "enclosure": {"url": "https://media.xyzcdn.net/ep001.m4a"},
                            },
                            {
                                "eid": "ep002",
                                "title": "用 Kimi 加速 Kimi",
                                "pubDate": "2026-11-18T10:00:00.000Z",
                                "duration": 3960,
                                "enclosure": {"url": "https://media.xyzcdn.net/ep002.m4a"},
                            },
                            {
                                "eid": "ep003",
                                "title": "第三期",
                                "pubDate": "2026-11-12T10:00:00.000Z",
                                "duration": 45,
                                "enclosure": {"url": "https://media.xyzcdn.net/ep003.m4a"},
                            },
                        ],
                    }
                }
            }
        }
        show_html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script></html>'.encode("utf-8")

        self._set_capture_status("xyz-ep001", "ready")
        self._set_capture_status("xyz-ep002", "partial_transcript", last_error={"stage": "transcribe"})

        def xyz_fetch(url: str, _timeout: int) -> bytes:
            self.assertEqual(url, show_url)
            return show_html

        # Direct capture on show page returns interactive episode selection + ask_subscribe.
        with self.assertRaises(WikiError) as ctx:
            capture_url(self.vault, show_url, fetcher=xyz_fetch)
        self.assertEqual(ctx.exception.stage, "select_episode")
        self.assertTrue(ctx.exception.repair_hints["ask_subscribe"])
        self.assertEqual(len(ctx.exception.repair_hints["recent_episodes"]), 3)
        self.assertEqual(ctx.exception.repair_hints["recent_episodes"][0]["source_id"], "xyz-ep001")
        self.assertEqual([ep["capture_status"] for ep in ctx.exception.repair_hints["recent_episodes"]], ["captured", "partial", "uncaptured"])
        self.assertEqual([ep["duration_display"] for ep in ctx.exception.repair_hints["recent_episodes"]], ["68 分钟", "66 分钟", "1 分钟"])

        # list_episodes and feed add/check work natively for Xiaoyuzhou shows.
        eps = list_episodes(self.vault, show_url, fetcher=xyz_fetch)
        self.assertEqual(eps["name"], "十字路口Crossing")
        self.assertEqual(eps["count"], 3)
        self.assertEqual([item["capture_status"] for item in eps["items"]], ["captured", "partial", "uncaptured"])
        self.assertTrue(eps["ask_subscribe"])

        sub = add_subscription(self.vault, url=show_url, fetcher=xyz_fetch)
        self.assertTrue(sub["created"])
        self.assertEqual(sub["subscription"]["name"], "十字路口Crossing")
        chk = check_subscriptions(self.vault, sub_id=sub["subscription"]["sub_id"], fetcher=xyz_fetch)
        self.assertEqual(chk["total_new_items"], 2)
        self.assertEqual([item["capture_status"] for item in chk["results"][0]["items"]], ["captured", "partial", "uncaptured"])

    def test_xiaoyuzhou_default_discovery_and_select_episode_limit_is_ten(self) -> None:
        show_url = "https://www.xiaoyuzhoufm.com/podcast/60502e253c92d4f62c2a9577"
        episodes = [
            {
                "eid": f"bulk-{idx:02d}",
                "title": f"节目第 {idx} 期",
                "pubDate": f"2026-12-{30 - idx:02d}T10:00:00.000Z",
                "duration": 60 * idx,
                "enclosure": {"url": f"https://media.xyzcdn.net/bulk-{idx:02d}.m4a"},
            }
            for idx in range(1, 13)
        ]
        next_data = {"props": {"pageProps": {"podcast": {"pid": "60502e253c92d4f62c2a9577", "title": "十二期节目", "episodes": episodes}}}}
        show_html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script></html>'.encode("utf-8")

        def xyz_fetch(url: str, _timeout: int) -> bytes:
            self.assertEqual(url, show_url)
            return show_html

        listed = list_episodes(self.vault, show_url, fetcher=xyz_fetch)
        self.assertEqual(len(listed["items"]), 10)
        self.assertEqual(listed["items"][0]["source_id"], "xyz-bulk-01")
        self.assertEqual(listed["items"][-1]["source_id"], "xyz-bulk-10")
        with self.assertRaises(WikiError) as ctx:
            capture_url(self.vault, show_url, fetcher=xyz_fetch)
        recent = ctx.exception.repair_hints["recent_episodes"]
        self.assertEqual(len(recent), 10)
        self.assertEqual(recent[0]["source_id"], "xyz-bulk-01")
        self.assertEqual(recent[-1]["source_id"], "xyz-bulk-10")

    def test_apple_blocked_rss_falls_back_to_itunes_directory_for_episodes_subscribe_check_and_capture(self) -> None:
        import io
        from urllib.error import HTTPError

        from knowledge_wiki.asr import TranscriptDocument, TranscriptSegment

        apple_show = "https://podcasts.apple.com/us/podcast/crossing/id1729552193"
        blocked_rss = "https://feed.xyzfm.space/68fyjknth9hj"
        audio_url = "https://dts-api.xiaoyuzhoufm.com/track/60502e253c92d4f62c2a9577/6b1e858a8b841ef58e62a960/media.xyzcdn.net/ep1.m4a"
        show_row = {
            "wrapperType": "track",
            "collectionId": 1729552193,
            "collectionName": "十字路口Crossing",
            "feedUrl": blocked_rss,
            "artworkUrl600": "https://is1-ssl.mzstatic.com/show.jpg",
        }
        ep1 = {
            "wrapperType": "podcastEpisode",
            "kind": "podcast-episode",
            "collectionId": 1729552193,
            "collectionName": "十字路口Crossing",
            "trackId": 1000807278406,
            "trackName": "OpenAI 与 Anthropic 罕见联手预警之后：AI 安全是一门好生意吗？｜对话戴嘉润",
            "episodeGuid": "6b1e858a8b841ef58e62a960",
            "releaseDate": "2026-12-13T16:00:00Z",
            "trackTimeMillis": 3815000,
            "description": "对话白泽驭智创始人戴嘉润，讨论 AI 安全与后量子密码。",
            "episodeUrl": audio_url,
            "episodeFileExtension": "m4a",
            "artworkUrl600": "https://is1-ssl.mzstatic.com/ep1.jpg",
        }
        ep2 = {
            "wrapperType": "podcastEpisode",
            "kind": "podcast-episode",
            "collectionId": 1729552193,
            "collectionName": "十字路口Crossing",
            "trackId": 1000805421874,
            "trackName": "【年终复盘④】对话卡兹克",
            "episodeGuid": "6b1105341cf81347ed7f857a",
            "releaseDate": "2026-12-03T06:25:23Z",
            "trackTimeMillis": 3801000,
            "description": "年终复盘第四期。",
            "episodeUrl": "https://media.xyzcdn.net/ep2.m4a",
            "episodeFileExtension": "m4a",
        }
        block_mode = {"kind": "html_403"}

        def fake_fetch(url: str, _timeout: int) -> bytes:
            if url == blocked_rss:
                if block_mode["kind"] == "http_403":
                    raise HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b"denied by IP ACL"))
                return b"<!doctype html><html><title>403 \xc2\xb7 \xe6\x97\xa0\xe6\xb3\x95\xe8\xae\xbf\xe9\x97\xae</title></html>"
            if url == audio_url:
                return b"FAKE-M4A-AUDIO-BYTES"
            if url == "https://is1-ssl.mzstatic.com/ep1.jpg":
                return b"\xff\xd8\xff\xe0\x00\x10JFIF"
            if url.startswith("https://itunes.apple.com/lookup?"):
                query = parse_qs(urlparse(url).query)
                if query.get("entity") == ["podcast"]:
                    return json.dumps({"results": [show_row]}).encode("utf-8")
                return json.dumps({"results": [show_row, ep1, ep2]}).encode("utf-8")
            raise AssertionError(f"Unexpected URL fetched: {url}")

        # 1. `folio episodes` on show URL recovers cleanly from xyzfm.space 403 HTML page.
        listed = list_episodes(self.vault, apple_show, limit=5, fetcher=fake_fetch)
        self.assertEqual(listed["name"], "十字路口Crossing")
        self.assertEqual(listed["resolved_feed_url"], blocked_rss)
        self.assertEqual(listed["discovery_route"], "apple_itunes_fallback")
        self.assertTrue(listed.get("warnings"))
        self.assertEqual(listed["count"], 2)
        first = listed["items"][0]
        self.assertEqual(first["source_id"], "apple-1729552193-1000807278406")
        self.assertEqual(first["url"], "https://podcasts.apple.com/us/podcast/id1729552193?i=1000807278406")
        self.assertEqual(first["duration_display"], "64 分钟")

        # 2. `folio episodes` also succeeds when given an Apple episode URL under HTTP 403.
        block_mode["kind"] = "http_403"
        listed_ep = list_episodes(self.vault, first["url"], limit=5, fetcher=fake_fetch)
        self.assertEqual(listed_ep["count"], 2)
        self.assertEqual(listed_ep["discovery_route"], "apple_itunes_fallback")

        # 3. `folio feed add` + `folio feed check` survive blocked RSS via apple_fallback_url.
        added = add_subscription(self.vault, url=apple_show, fetcher=fake_fetch)
        self.assertTrue(added["created"])
        self.assertEqual(added["discovery_route"], "apple_itunes_fallback")
        sub_id = added["subscription"]["sub_id"]
        checked = check_subscriptions(self.vault, sub_id=sub_id, fetcher=fake_fetch)
        res = checked["results"][0]
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["discovery_route"], "apple_itunes_fallback")
        self.assertEqual(res["new_count"], 2)
        self.assertEqual(res["items"][0]["source_id"], "apple-1729552193-1000807278406")

        # 4. `folio capture` on the listed Apple episode URL downloads audio + transcribes cleanly.
        class _StubASR:
            name = "stub-asr"
            model = "stub-model"

            def transcribe(self, _audio_path, *, language="auto", **_kwargs):
                return TranscriptDocument(
                    backend="stub-asr",
                    model="stub-model",
                    language="zh",
                    duration_seconds=3815.0,
                    segments=[TranscriptSegment(id=1, start=0.0, end=45.0, text="欢迎来到十字路口。")],
                )

        cap = capture_url(self.vault, first["url"], asr_adapter=_StubASR(), fetcher=fake_fetch)
        self.assertEqual(cap["source_id"], "apple-1729552193-1000807278406")
        self.assertTrue(any("Apple Podcasts directory metadata" in w for w in cap["warnings"]))
        meta = json.loads((self.vault.root / cap["metadata_path"]).read_text(encoding="utf-8"))
        self.assertIn("戴嘉润", meta["details"]["description"])
        self.assertEqual(meta["details"]["audio_url"], audio_url)

        # After capture, `list_episodes` marks that episode as captured.
        after = list_episodes(self.vault, apple_show, limit=5, fetcher=fake_fetch)
        self.assertEqual(after["items"][0]["capture_status"], "captured")
        self.assertEqual(after["items"][1]["capture_status"], "uncaptured")

        # 5. If iTunes lookup also has no episodes while RSS fails, fail cleanly with FETCH_FAILED.
        def empty_itunes(url: str, _timeout: int) -> bytes:
            if url == blocked_rss:
                raise HTTPError(url, 403, "Forbidden", {}, io.BytesIO())
            return json.dumps({"results": [show_row]}).encode("utf-8")

        with self.assertRaises(WikiError) as miss:
            list_episodes(self.vault, apple_show, fetcher=empty_itunes)
        self.assertEqual(miss.exception.error_code, ErrorCode.FETCH_FAILED)
        self.assertEqual(miss.exception.stage, "fetch_feed")

    def test_youtube_channel_filters_shorts_by_default_and_respects_opt_in(self) -> None:
        channel_url = "https://www.youtube.com/channel/UC9999999999abcdefghij"
        atom_url = "https://www.youtube.com/feeds/videos.xml?channel_id=UC9999999999abcdefghij"
        atom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
          <title>Podcast Channel</title>
          <entry>
            <yt:videoId>shortURL001</yt:videoId>
            <title>Explicit Short (2 min)</title>
            <link rel="alternate" href="https://www.youtube.com/shorts/shortURL001"/>
            <published>2026-12-15T10:00:00+00:00</published>
          </entry>
          <entry>
            <yt:videoId>clipWatch02</yt:videoId>
            <title>Promo Clip (2 min watch URL)</title>
            <link rel="alternate" href="https://www.youtube.com/watch?v=clipWatch02"/>
            <published>2026-12-14T10:00:00+00:00</published>
          </entry>
          <entry>
            <yt:videoId>fullEp00003</yt:videoId>
            <title>Full Interview (45 min)</title>
            <link rel="alternate" href="https://www.youtube.com/watch?v=fullEp00003"/>
            <published>2026-12-13T10:00:00+00:00</published>
          </entry>
          <entry>
            <yt:videoId>unknownDur4</yt:videoId>
            <title>Regular Video With Unavailable Watch Page</title>
            <link rel="alternate" href="https://www.youtube.com/watch?v=unknownDur4"/>
            <published>2026-12-12T10:00:00+00:00</published>
          </entry>
        </feed>"""
        fetched: list[str] = []

        def fake_fetch(url: str, _timeout: int) -> bytes:
            fetched.append(url)
            if url == atom_url:
                return atom_xml
            if url == "https://www.youtube.com/watch?v=clipWatch02":
                return b'<script>var ytInitialPlayerResponse = {"videoDetails":{"lengthSeconds":"120"}};</script>'
            if url == "https://www.youtube.com/watch?v=fullEp00003":
                return b'<script>var ytInitialPlayerResponse = {"videoDetails":{"lengthSeconds":"2700"}};</script>'
            if url == "https://www.youtube.com/watch?v=shortURL001":
                return b'<script>var ytInitialPlayerResponse = {"videoDetails":{"lengthSeconds":"119"}};</script>'
            raise RuntimeError("watch page unavailable")

        # Default: skips /shorts/ without even requesting its watch page, drops 120s clip, keeps full + unknown regular watch.
        listed = list_episodes(self.vault, channel_url, limit=5, fetcher=fake_fetch)
        self.assertEqual([item["video_id"] for item in listed["items"]], ["fullEp00003", "unknownDur4"])
        self.assertEqual(listed["filtered_shorts_count"], 2)
        self.assertNotIn("https://www.youtube.com/watch?v=shortURL001", fetched)

        # Opt-in via include_shorts=True returns all 4 items and marks /shorts/ as is_short_clip=True even > 90s.
        all_items = list_episodes(self.vault, channel_url, limit=5, fetcher=fake_fetch, include_shorts=True)
        self.assertEqual(
            [item["video_id"] for item in all_items["items"]],
            ["shortURL001", "clipWatch02", "fullEp00003", "unknownDur4"],
        )
        self.assertTrue(all_items["items"][0]["is_short_clip"])
        self.assertNotIn("is_youtube_short", all_items["items"][0])

        # Subscription check filters shorts by default, and includes them when min_duration_seconds=0 is configured.
        added = add_subscription(self.vault, url=channel_url, fetcher=fake_fetch)
        sid = added["subscription"]["sub_id"]
        chk_default = check_subscriptions(self.vault, sub_id=sid, fetcher=fake_fetch)["results"][0]
        self.assertEqual([item["video_id"] for item in chk_default["items"]], ["fullEp00003", "unknownDur4"])
        self.assertEqual(chk_default["filtered_shorts_count"], 2)

        update_subscription_policy(self.vault, sid, min_duration_seconds=0)
        chk_opt_in = check_subscriptions(self.vault, sub_id=sid, fetcher=fake_fetch)["results"][0]
        self.assertEqual(len(chk_opt_in["items"]), 4)


if __name__ == "__main__":
    unittest.main()
