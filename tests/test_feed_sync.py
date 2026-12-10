"""Offline tests for subscription policy, sync, and scheduler behavior."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

from knowledge_wiki.auto_digest import configure_auto_digest
from knowledge_wiki.capture import capture_url, import_local_file
from knowledge_wiki.cli import main
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.feed_scheduler import (
    MacOSLaunchdScheduler,
    ScheduleSpec,
    parse_daily_time,
    parse_every_interval,
    resolve_scheduler,
)
from knowledge_wiki.feed_sync import (
    _extract_item_date,
    acquire_sync_lock,
    inbox_updates_file,
    is_within_time_window,
    parse_time_window,
    sync_state_file,
    sync_subscriptions,
)
from knowledge_wiki.feeds import (
    add_subscription,
    list_subscriptions,
    update_subscription_policy,
)
from knowledge_wiki.mcp_server import KnowledgeWikiMcpServer
from knowledge_wiki.privacy import effective_source_privacy_by_id
from knowledge_wiki.vault import init_vault, load_vault


class TestFeedSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / ".gitconfig").write_text(
            "[user]\n name = Tester\n email = test@example.test\n", encoding="utf-8"
        )
        self.old_env = dict(os.environ)
        os.environ["HOME"] = str(self.home)
        init_vault(self.root / "vault")
        self.vault = load_vault(self.root / "vault")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def fetcher(self, url, timeout=25):
        return b"""<rss><channel><title>Test</title><item><title>Fresh Episode</title><guid>fresh-1</guid><pubDate>Tue, 01 Dec 2026 08:00:00 GMT</pubDate><enclosure url="https://audio.example/fresh.mp3" type="audio/mpeg"/><itunes:duration xmlns:itunes="x">00:40:00</itunes:duration></item></channel></rss>"""

    def add_sub(self, mode="capture"):
        result = add_subscription(
            self.vault,
            url="https://feed.example/rss",
            name="Test",
            mode=mode,
            fetcher=self.fetcher,
        )
        return result["subscription"]["sub_id"]

    def _run_cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--vault", str(self.vault.root), *args])
        return code, json.loads(output.getvalue())

    def _snapshot(self, path):
        return {
            item.relative_to(path).as_posix(): hashlib.sha256(item.read_bytes()).hexdigest()
            for item in path.rglob("*") if item.is_file() and not item.is_symlink()
        }

    def test_clippings_only_dry_run_and_idempotent_private_import(self):
        clippings = self.vault.notes_dir / "clippings"
        clippings.mkdir()
        markdown = clippings / "private-notes.md"
        markdown.write_bytes(b"# Private research notes\n\nFindings that remain local.\n")
        html = clippings / "saved-article.html"
        html.write_bytes(
            b"<!doctype html><html><head><title>Saved article</title></head>"
            b"<body><article><h1>Saved findings</h1><p>These recorded findings "
            b"describe the result from a controlled benchmark in detail.</p>"
            b"<p>The authors explain how the results were evaluated and note the "
            b"limits of the evidence.</p></article></body></html>"
        )
        outside = self.root / "outside.md"
        outside.write_text("Must stay outside the import.", encoding="utf-8")
        (clippings / "alias.md").symlink_to(outside)
        snapshot, head = self._snapshot(self.vault.root), self.vault.git_head()
        originals = self._snapshot(clippings)
        with (
            patch("knowledge_wiki.feed_sync.list_subscriptions", side_effect=AssertionError("subscription I/O")),
            patch("knowledge_wiki.feed_sync.check_subscriptions", side_effect=AssertionError("network discovery")),
            patch("knowledge_wiki.feed_sync.resolve_asr_adapter", side_effect=AssertionError("ASR setup")),
            patch("knowledge_wiki.auto_digest.run_auto_digest", side_effect=AssertionError("LLM invocation")),
        ):
            code, preview = self._run_cli("feed", "sync", "--clippings-only", "--dry-run")
            self.assertEqual(code, 0)
            planned = preview["data"]["clippings"]["planned"]
            self.assertEqual({item["sha256"] for item in planned}, set(originals.values()))
            human = io.StringIO()
            with contextlib.redirect_stdout(human):
                code = main([
                    "--vault", str(self.vault.root), "feed", "sync",
                    "--clippings-only", "--dry-run", "--human",
                ])
            self.assertEqual(code, 0)
            self.assertIn("2 planned", human.getvalue())
            self.assertNotIn(markdown.name, human.getvalue())
            self.assertEqual(self._snapshot(self.vault.root), snapshot)

            code, result = self._run_cli("feed", "sync", "--clippings-only")
            self.assertEqual(code, 0)
            imports = result["data"]["clippings"]["imported"]
            self.assertEqual({item["source_id"] for item in imports}, {
                "clip-" + digest for digest in originals.values()
            })
            self.assertTrue(all(item["privacy_scope"] == "local_only" for item in imports))
            self.assertTrue(all(
                effective_source_privacy_by_id(self.vault, item["source_id"]) == "local_only"
                for item in imports
            ))
            self.assertEqual(self._snapshot(clippings), originals)
            self.assertEqual(self.vault.git_head(), head)
            self.assertFalse(inbox_updates_file(self.vault).exists())

            moved = markdown.with_name("renamed-notes.md")
            markdown.rename(moved)
            repeated = sync_subscriptions(self.vault, clippings_only=True)["clippings"]
            self.assertFalse(repeated["imported"])
            self.assertEqual(sum(row["reason"] == "already_imported" for row in repeated["skipped"]), 2)
            moved.write_bytes(moved.read_bytes() + b"\nAn updated observation.\n")
            edited = sync_subscriptions(self.vault, clippings_only=True)["clippings"]["imported"]
            self.assertEqual([item["source_id"] for item in edited], [
                "clip-" + hashlib.sha256(moved.read_bytes()).hexdigest()
            ])
            self.assertEqual(outside.read_text(encoding="utf-8"), "Must stay outside the import.")

    def test_only_unscoped_sync_imports_clippings_without_reporting_private_details(self):
        sid = self.add_sub(mode="notify")
        clipping = self.vault.notes_dir / "clippings" / "private-reading-name.md"
        clipping.parent.mkdir()
        clipping.write_text("# Private reading title\n\nDo not put this in the sync report.", encoding="utf-8")
        snapshot = self._snapshot(self.vault.root)
        with patch("knowledge_wiki.feeds.default_http_get", self.fetcher):
            code, scoped = self._run_cli("feed", "sync", sid, "--dry-run")
            self.assertEqual(code, 0)
            self.assertNotIn("clippings", scoped["data"])
            self.assertEqual(self._snapshot(self.vault.root), snapshot)
            code, preview = self._run_cli("feed", "sync", "--dry-run")
            self.assertEqual(code, 0)
            self.assertEqual(len(preview["data"]["clippings"]["planned"]), 1)
            self.assertEqual(self._snapshot(self.vault.root), snapshot)
            code, full = self._run_cli("feed", "sync")
            self.assertEqual(code, 0, full)
        result = full["data"]
        item, = result["clippings"]["imported"]
        self.assertEqual([row["sub_id"] for row in result["notify_items"]], [sid])
        self.assertEqual(result["captured"], [])
        report = inbox_updates_file(self.vault).read_text(encoding="utf-8")
        log = (self.vault.state_dir / "sync.log").read_text(encoding="utf-8")
        for detail in (clipping.name, "Private reading title", item["source_id"], item["evidence_path"]):
            self.assertNotIn(detail, report + log)
        self.assertTrue(clipping.is_file())

    def test_clippings_only_rejects_subscription_and_auto_digest(self):
        for args in (("sub-target",), ("--with-digest",)):
            with self.subTest(args=args):
                code, payload = self._run_cli("feed", "sync", "--clippings-only", *args)
                self.assertEqual(code, 2)
                self.assertEqual(payload["error_code"], ErrorCode.INVALID_INPUT)
        self.assertFalse(sync_state_file(self.vault).exists())

    def test_feed_cli_passes_subscription_options(self):
        for action, function, target in (
            ("add", "add_subscription", "https://podcasts.apple.com/ca/podcast/id1"),
            ("policy", "update_subscription_policy", "sub-target"),
        ):
            for option, key, value in (
                ("--region", "region", "jp"),
                ("--rss-fallback", "rss_fallback", "https://publisher.example/channel.rss"),
            ):
                with self.subTest(action=action, option=option):
                    with patch(f"knowledge_wiki.cli.{function}", return_value={}) as invoke:
                        code, _ = self._run_cli("feed", action, target, option, value)
                        self.assertEqual(code, 0)
                        self.assertEqual(invoke.call_args.kwargs[key], value)

    def test_bilibili_cools_each_channel_and_reuses_rss_while_others_continue(self):
        native = "https://space.bilibili.com/"
        fallback = "https://publisher.example/channel.rss"
        other = self.add_sub(mode="notify")
        video = "BV1abcdefghi"
        responses = Mock()
        rss = (
            f'<rss><channel><title>Public mirror</title><item><title>Mirror entry</title>'
            f'<link>https://www.bilibili.com/video/{video}</link>'
            f'<guid>{video}</guid></item></channel></rss>'
        ).encode()

        def fetch(url, timeout):
            responses(url, timeout)
            if url == fallback:
                return rss
            if url.startswith(native) and url.endswith("/upload/video"):
                mid = urlsplit(url).path.split("/")[1]
                if blocked and mid == "701":
                    return b'{"code":-352}'
                if blocked and mid == "702":
                    raise HTTPError(url, 412, "Publisher restricted request", {}, None)
                page_data = json.dumps({
                    "data": {"list": {"vlist": [
                        {"bvid": video, "title": "Native entry", "created": 1796784000, "length": "10:00"},
                    ]}},
                }).encode()
                return b"<script>window.__INITIAL_STATE__ = " + page_data + b";</script>"
            return self.fetcher(url, timeout)

        blocked = False
        with_mirror = add_subscription(
            self.vault, url="https://space.bilibili.com/701", rss_fallback=fallback, fetcher=fetch,
        )["subscription"]["sub_id"]
        no_mirror = add_subscription(
            self.vault, url="https://space.bilibili.com/702", fetcher=fetch,
        )["subscription"]["sub_id"]

        blocked = True
        first = sync_subscriptions(self.vault, now_iso="2026-12-09T09:00:00Z", fetcher=fetch)
        outlook = {row["sub_id"]: row for row in first["discovery"]}
        self.assertEqual(outlook[with_mirror]["discovery_route"], "rss_fallback")
        self.assertFalse(outlook[no_mirror]["ok"])
        self.assertIn(other, [item["sub_id"] for item in first["notify_items"]])
        state = json.loads(sync_state_file(self.vault).read_text(encoding="utf-8"))
        self.assertEqual(state["discovery_cooldowns"], {
            with_mirror: "2026-12-09T09:30:00+00:00",
            no_mirror: "2026-12-09T09:30:00+00:00",
        })

        responses.reset_mock()
        second = sync_subscriptions(
            self.vault, now_iso="2026-12-09T09:05:00Z", retry_failed=True, fetcher=fetch,
        )
        urls = [call.args[0] for call in responses.call_args_list]
        self.assertTrue(all(not url.startswith(native) for url in urls))
        self.assertIn(fallback, urls)
        self.assertIn("https://feed.example/rss", urls)
        self.assertIn(other, [item["sub_id"] for item in second["notify_items"]])
        self.assertEqual(json.loads(sync_state_file(self.vault).read_text(encoding="utf-8"))["discovery_cooldowns"], state["discovery_cooldowns"])

        blocked = False
        responses.reset_mock()
        later = sync_subscriptions(self.vault, now_iso="2026-12-09T09:31:00Z", fetcher=fetch)
        self.assertEqual(sum(call.args[0].startswith(native) for call in responses.call_args_list), 2)
        self.assertTrue(all(row["discovery_route"] == "native" for row in later["discovery"]))
        self.assertEqual(json.loads(sync_state_file(self.vault).read_text(encoding="utf-8"))["discovery_cooldowns"], {})


    def test_grouped_bilibili_uses_exact_rss_fallback_and_records_mirror(self):
        video = "https://www.bilibili.com/video/BV1abcdefghi/"
        rss = "https://publisher.example/show.rss"
        guid = "episode-full"
        per_episode = "https://publisher.example/episode/full"
        page = b'<script>window.__INITIAL_STATE__ = {"data":{"list":{"vlist":[{"bvid":"BV1abcdefghi","title":"The Full Interview","created":1796784000,"length":"10:00"}]}}};</script>'
        feed = f'''<rss xmlns:podcast="https://podcastindex.org/namespace/1.0" xmlns:itunes="x"><channel>
          <title>Public Show</title><item><title>159. The Full Interview</title>
          <guid>{guid}</guid><link>{per_episode}</link>
          <pubDate>Wed, 09 Dec 2026 00:00:00 GMT</pubDate><itunes:duration>10:00</itunes:duration>
          <podcast:transcript url="https://publisher.example/full.vtt" type="text/vtt"/>
          </item></channel></rss>'''.encode()
        responses = {
            "https://space.bilibili.com/701/upload/video": page,
            rss: feed,
            "https://publisher.example/full.vtt": b"WEBVTT\n\n00:00.000 --> 00:01.000\nThe full interview.\n",
        }

        def fetch(url, _timeout):
            return responses[url]

        options = dict(mode="capture", auto_since="2026-12-01", canonical_show_group="public-show", fetcher=fetch)
        bid = add_subscription(self.vault, url="https://space.bilibili.com/701", **options)["subscription"]["sub_id"]
        added = add_subscription(self.vault, url=rss, **options)
        aid = added["recent_items"][0]["source_id"]

        def capture(vault, url, **kwargs):
            if url == video:
                self.assertIsNone(kwargs["asr_adapter"])
                raise WikiError(
                    ErrorCode.ASR_UNAVAILABLE, "Subtitles unavailable.", stage="asr",
                    repair_hints={"failure_category": "subtitle_login_required"},
                )
            self.assertEqual(kwargs["episode_guid"], guid)
            return capture_url(vault, url, **kwargs)

        capture_mock = Mock(side_effect=capture)
        sync_options = dict(fetcher=fetch, asr_name="none", capture_fn=capture_mock, max_items=1)
        snapshot = self._snapshot(self.vault.root)
        review = sync_subscriptions(self.vault, dry_run=True, **sync_options)
        self.assertEqual(len(review["planned_captures"]), 1)
        self.assertEqual(self._snapshot(self.vault.root), snapshot)
        capture_mock.assert_not_called()

        failed_capture = Mock(side_effect=[
            WikiError(ErrorCode.ASR_UNAVAILABLE, "Captions require login.", stage="asr",
                      repair_hints={"failure_category": "subtitle_login_required"}),
            WikiError(ErrorCode.FETCH_FAILED, "Temporary RSS fetch error.", stage="fetch_audio"),
        ])
        failed = sync_subscriptions(self.vault, **{**sync_options, "capture_fn": failed_capture})
        self.assertEqual(failed["captured"], [])
        self.assertEqual(len(failed["failed"]), 1)
        self.assertNotIn("deduped_to", json.loads(sync_state_file(self.vault).read_text()))
        self.assertTrue(all(not sub["seen_item_ids"] for sub in list_subscriptions(self.vault)))
        report = sync_subscriptions(self.vault, retry_failed=True, **sync_options)
        self.assertEqual([call.args[1] for call in capture_mock.call_args_list], [video, rss])
        self.assertEqual(report["failed"], [])
        self.assertEqual(report["captured"][0]["source_id"], aid)
        state = json.loads(sync_state_file(self.vault).read_text())
        self.assertEqual(state["deduped_to"], {"bilibili-BV1abcdefghi": aid})
        evidence = self.vault.root / report["captured"][0]["evidence_path"]
        metadata = evidence.with_name("metadata.json")
        self.assertEqual(json.loads(metadata.read_text())["alternate_urls"], [video])
        original = evidence.read_bytes()
        capture_mock.reset_mock()
        again = sync_subscriptions(self.vault, sub_id=bid, **sync_options)
        self.assertEqual(again["captured"], [])
        capture_mock.assert_not_called()
        self.assertEqual(evidence.read_bytes(), original)

        # A fresh video discovery can reuse an already-ready podcast's evidence.
        sync_state_file(self.vault).unlink()
        subs_path = self.vault.state_dir / "subscriptions.json"
        stored = json.loads(subs_path.read_text())
        for sub in stored["subscriptions"]:
            sub["seen_item_ids"] = []
        subs_path.write_text(json.dumps(stored))
        reused = sync_subscriptions(self.vault, **sync_options)
        self.assertEqual(reused["captured"], [])
        self.assertEqual([item["reason"] for item in reused["skipped"]], ["already_captured_mirror"])
        capture_mock.assert_not_called()
        self.assertEqual(evidence.read_bytes(), original)
        self.assertEqual(json.loads(metadata.read_text())["alternate_urls"], [video])

        update_subscription_policy(self.vault, bid, mode="notify")
        update_subscription_policy(self.vault, added["subscription"]["sub_id"], mode="notify")
        sync_state_file(self.vault).unlink()
        clean_metadata = json.loads(metadata.read_text())
        clean_metadata.pop("alternate_urls")
        metadata.write_text(json.dumps(clean_metadata))
        sync_subscriptions(self.vault, **sync_options)
        self.assertNotIn("alternate_urls", json.loads(metadata.read_text()))
        capture_mock.assert_not_called()

        # Both media variants can predate the association. Digest only the first ready one.
        raw_video = self.root / "video.md"
        raw_video.write_text("Local fixture transcript.\n")
        with patch("knowledge_wiki.capture.utc_now_iso", return_value="2099-01-01T00:00:00Z"):
            import_local_file(
                self.vault, raw_video, kind="transcript", source_id="bilibili-BV1abcdefghi",
                original_url=video, public_safe=True,
            )
        update_subscription_policy(self.vault, bid, mode="digest")
        update_subscription_policy(self.vault, added["subscription"]["sub_id"], mode="digest")
        configure_auto_digest(self.vault, enabled=True)
        digest_mock = Mock(return_value={"ok": False, "message": "Transient digest error"})
        digest_options = {**sync_options, "with_digest": True, "digest_fn": digest_mock}
        snap = self._snapshot(self.vault.root)
        planned = sync_subscriptions(self.vault, dry_run=True, **digest_options)
        self.assertEqual([row["source_id"] for row in planned["planned_digests"]], [aid])
        self.assertEqual(self._snapshot(self.vault.root), snap)
        sync_subscriptions(self.vault, **digest_options)
        sync_subscriptions(self.vault, retry_failed=True, **digest_options)
        self.assertEqual([call.args[1] for call in digest_mock.call_args_list], [aid, aid])
        capture_mock.assert_not_called()
        digest_mock.reset_mock()
        update_subscription_policy(self.vault, added["subscription"]["sub_id"], mode="capture")
        sync_subscriptions(self.vault, retry_failed=True, **digest_options)
        digest_mock.assert_not_called()

    def test_arxiv_dedup_screen_skip_and_retry_reuse_one_verdict(self):
        def fetch(url, _timeout):
            self.assertTrue(url.startswith("https://arxiv.org/api/query?"), url)
            version = "v2" if "second" in url else "v1"
            return f"""<feed xmlns="http://www.w3.org/2005/Atom">
              <entry><id>https://arxiv.org/abs/2612.12345{version}</id>
                <title>One paper</title><summary>A complete abstract about reproducible systems.</summary>
                <author><name>Alex Example</name></author><category term="cs.AI"/>
                <published>2026-12-09T00:00:00Z</published><updated>2026-12-09T00:00:00Z</updated>
              </entry></feed>""".encode()

        ids = [
            add_subscription(self.vault, query=query, mode="digest", auto_since="2026-12-01", fetcher=fetch)["subscription"]["sub_id"]
            for query in ("first", "second")
        ]
        capture_mock = Mock()
        digest_mock = Mock()
        opts = dict(fetcher=fetch, capture_fn=capture_mock, digest_fn=digest_mock, max_items=1)
        with patch("knowledge_wiki.triage.run_arxiv_abstract_triage", return_value={
            "decision": "skip", "archive_reason": "Outside the selected research scope.",
        }) as scan:
            locked = sync_subscriptions(self.vault, dry_run=True, with_digest=True, **opts)
            self.assertEqual(len(locked["planned_captures"]), 1)
            self.assertNotIn("arxiv_triage_pending", locked["planned_captures"][0])
            scan.assert_not_called()
            configure_auto_digest(self.vault, enabled=True)
            snapshot = self._snapshot(self.vault.root)
            plan = sync_subscriptions(self.vault, dry_run=True, with_digest=True, **opts)
            self.assertEqual(plan["planned_captures"][0]["matched_sub_ids"], sorted(ids))
            self.assertTrue(plan["planned_captures"][0]["arxiv_triage_pending"])
            self.assertEqual(snapshot, self._snapshot(self.vault.root))
            scan.assert_not_called()
            skipped = sync_subscriptions(self.vault, with_digest=True, **opts)
            self.assertEqual(skipped["captured"], [])
            self.assertEqual(skipped["skipped"][0]["reason"], "arxiv_triage_skip")
            self.assertEqual(scan.call_args.args[1]["resolved_id"], "2612.12345v2")
            self.assertEqual(scan.call_args.kwargs["matched_sub_ids"], sorted(ids))
            sync_subscriptions(self.vault, with_digest=True, **opts)
            scan.assert_called_once()
        capture_mock.assert_not_called()
        digest_mock.assert_not_called()
        self.assertFalse((self.vault.sources_dir / "arxiv-2612.12345").exists())
        archive_file = sync_state_file(self.vault)
        archive = json.loads(archive_file.read_text())
        rejection = archive["arxiv_triage"]["arxiv-2612.12345"]
        self.assertEqual(rejection["verdict"]["decision"], "skip")
        self.assertEqual(rejection["title"], "One paper")

        archive.pop("arxiv_triage")
        archive_file.write_text(json.dumps(archive))
        capture_mock.side_effect = [
            WikiError(ErrorCode.FETCH_FAILED, "Temporary full text error."),
            {"source_id": "arxiv-2612.12345", "version": "v2"},
        ]
        with (
            patch("knowledge_wiki.triage.run_arxiv_abstract_triage", return_value={"decision": "skim_only"}) as scan,
            patch("knowledge_wiki.triage.persist_arxiv_abstract_triage") as persist,
        ):
            failed = sync_subscriptions(self.vault, with_digest=True, **opts)
            self.assertEqual(len(failed["failed"]), 1)
            succeeded = sync_subscriptions(self.vault, with_digest=True, retry_failed=True, **opts)
            self.assertEqual(len(succeeded["captured"]), 1)
            self.assertFalse(succeeded["captured"][0]["pending_digest"])
            scan.assert_called_once()
            persist.assert_called_once()
            self.assertEqual(persist.call_args.kwargs["matched_sub_ids"], sorted(ids))
        self.assertEqual(
            [call.args[1] for call in capture_mock.call_args_list],
            ["https://arxiv.org/abs/2612.12345v2", "https://arxiv.org/abs/2612.12345v2"],
        )
        digest_mock.assert_not_called()

    def _same_title_feed(self, feed_url):
        feed = b"""<rss xmlns:podcast="https://podcastindex.org/namespace/1.0">
          <channel><title>Weekly Show</title>
            <item><title>Weekly Update</title><guid>release-20</guid>
              <podcast:transcript url="https://publisher.example/20.vtt" type="text/vtt"/>
            </item>
            <item><title>Weekly Update</title><guid>release-2</guid>
              <podcast:transcript url="https://publisher.example/2.vtt" type="text/vtt"/>
            </item>
          </channel></rss>"""
        return {
            feed_url: feed,
            "https://publisher.example/20.vtt": b"WEBVTT\n\n00:00.000 --> 00:01.000\nEpisode twenty.\n",
            "https://publisher.example/2.vtt": b"WEBVTT\n\n00:00.000 --> 00:01.000\nEpisode two.\n",
        }

    def test_sync_captures_both_rss_episodes_with_the_same_title(self):
        feed_url = "https://publisher.example/rss"
        responses = self._same_title_feed(feed_url)

        def fetch(url, _timeout):
            return responses[url]

        added = add_subscription(self.vault, url=feed_url, mode="capture", fetcher=fetch)
        sid = added["subscription"]["sub_id"]
        expected_ids = [item["source_id"] for item in added["recent_items"]]
        result = sync_subscriptions(self.vault, sub_id=sid, fetcher=fetch, asr_name="none")

        self.assertEqual(result["failed"], [])
        self.assertEqual([item["source_id"] for item in result["captured"]], expected_ids)
        for item, expected_text in zip(result["captured"], ("Episode twenty.", "Episode two."), strict=True):
            self.assertIn(item["source_id"], Path(item["evidence_path"]).parts)
            evidence = (self.vault.root / item["evidence_path"]).read_text(encoding="utf-8")
            self.assertIn(expected_text, evidence)
        self.assertEqual(list_subscriptions(self.vault)[0]["seen_item_ids"], expected_ids)
        next_sync = sync_subscriptions(self.vault, sub_id=sid, fetcher=fetch, asr_name="none")
        self.assertEqual(next_sync["captured"], [])
        self.assertEqual(next_sync["failed"], [])
        manual_capture = capture_url(self.vault, feed_url, episode_hint="release-2", fetcher=fetch)
        self.assertEqual(manual_capture["source_id"], expected_ids[1])

    def test_sync_does_not_substitute_a_same_title_episode_that_disappeared(self):
        feed_url = "https://publisher.example/weekly"
        responses = self._same_title_feed(feed_url)
        added = add_subscription(
            self.vault, url=feed_url, mode="capture",
            fetcher=lambda url, _timeout: responses[url],
        )
        sid = added["subscription"]["sub_id"]
        retained, removed = [item["source_id"] for item in added["recent_items"]]
        rotated = ET.fromstring(responses[feed_url])
        channel = rotated.find("channel")
        channel.remove(channel.findall("item")[1])

        def fetch(url, _timeout):
            response = responses[url]
            if url == feed_url:
                responses[feed_url] = ET.tostring(rotated)
            return response

        result = sync_subscriptions(self.vault, sub_id=sid, fetcher=fetch, asr_name="none")
        self.assertEqual([item["source_id"] for item in result["captured"]], [retained])
        failure, = result["failed"]
        self.assertEqual((failure["source_id"], failure["error_code"]), (removed, ErrorCode.FETCH_FAILED))
        self.assertEqual(list_subscriptions(self.vault)[0]["seen_item_ids"], [retained])

    def test_sync_does_not_mark_an_rss_episode_seen_on_mismatched_capture_receipt(self):
        sid = self.add_sub()
        update_subscription_policy(self.vault, sid, clear_auto_since=True)
        result = sync_subscriptions(
            self.vault, sub_id=sid, fetcher=self.fetcher,
            capture_fn=lambda *_args, **_kwargs: {"source_id": "another-episode"},
        )
        self.assertEqual(result["captured"], [])
        failure, = result["failed"]
        self.assertEqual(failure["error_code"], ErrorCode.FETCH_FAILED)
        self.assertEqual(list_subscriptions(self.vault)[0]["seen_item_ids"], [])

    def test_policy_update_validation(self):
        sid = self.add_sub()
        self.assertEqual(
            update_subscription_policy(self.vault, sid, mode="digest")["mode"], "digest"
        )
        for kw in ({"mode": "bad"}, {"auto_since": "2026-13-01"}):
            with self.assertRaises(WikiError):
                update_subscription_policy(self.vault, sid, **kw)

    def test_time_windows_entry_guard_backfill_and_ac_guard(self):
        from datetime import datetime

        normal = parse_time_window("00:00-06:00")
        overnight = parse_time_window("23:00-06:00")
        self.assertTrue(is_within_time_window(datetime(2026, 1, 1, 3, 0), normal))
        self.assertTrue(is_within_time_window(datetime(2026, 1, 1, 23, 30), overnight))
        self.assertFalse(is_within_time_window(datetime(2026, 1, 1, 12, 0), overnight))
        with self.assertRaises(WikiError):
            parse_time_window("06:00-06:00")
        sid = self.add_sub()
        outside = sync_subscriptions(
            self.vault,
            sub_id=sid,
            window="00:00-06:00",
            now_iso="2026-12-02T12:00:00+00:00",
            capture_fn=lambda *a, **k: self.fail("capture must not run"),
        )
        self.assertTrue(outside["skipped_outside_window"])
        battery = sync_subscriptions(
            self.vault, sub_id=sid, ac_only=True, power_check_fn=lambda: False
        )
        self.assertTrue(battery["skipped_on_battery"])

    def test_backfill_ignores_auto_since_and_window_deadline_stops(self):
        sid = self.add_sub()
        update_subscription_policy(
            self.vault, sid, clear_auto_since=True, mode="capture", backfill_limit=2
        )
        # A deterministic deadline crossing before the first item prevents capture.
        checks = iter([True, False])
        result_payload = {
            "ok": True,
            "sub_id": sid,
            "name": "Test",
            "kind": "podcast",
            "new_items": [
                {
                    "source_id": f"episode-{number}",
                    "title": "Old",
                    "url": f"https://audio.example/{number}",
                    "published": "2026-12-01",
                    "duration_seconds": 2400,
                }
                for number in (1, 2)
            ],
        }
        with patch(
            "knowledge_wiki.feed_sync.check_subscriptions",
            return_value={"results": [result_payload]},
        ):
            result = sync_subscriptions(
                self.vault,
                sub_id=sid,
                window="00:00-06:00",
                include_backfill=True,
                now_iso="2026-12-02T02:00:00+00:00",
                clock_fn=lambda: __import__("datetime").datetime(
                    2026, 12, 2, 2 if next(checks) else 7
                ),
                fetcher=self.fetcher,
                capture_fn=lambda *a, **k: {
                    "version": "v1",
                    "evidence_path": "sources/x/evidence.md",
                },
            )
        self.assertTrue(result["stopped_window_end"], result)

    def test_include_backfill_bypasses_since_and_caps_each_subscription(self):
        sid = self.add_sub(mode="capture")
        update_subscription_policy(
            self.vault, sid, auto_since="2026-12-02", backfill_limit=1
        )
        items = [
            {
                "source_id": f"old-{number}",
                "title": f"Old {number}",
                "url": f"https://example.test/{number}",
                "published": "2026-11-01",
                "duration_seconds": 1800,
            }
            for number in (1, 2)
        ]
        result_payload = {
            "ok": True,
            "sub_id": sid,
            "name": "Test",
            "kind": "podcast",
            "new_items": items,
        }
        with patch(
            "knowledge_wiki.feed_sync.check_subscriptions",
            return_value={"results": [result_payload]},
        ) as check:
            result = sync_subscriptions(
                self.vault, sub_id=sid, include_backfill=True, dry_run=True, limit=0
            )
        self.assertEqual(len(result["planned_captures"]), 1)
        self.assertEqual(check.call_args.kwargs["limit"], 1)
        self.assertTrue(
            any(item["reason"] == "backfill_limit" for item in result["skipped"])
        )

    def test_policy_filters_and_legacy_normalization(self):
        sid = self.add_sub()
        update_subscription_policy(
            self.vault,
            sid,
            auto_since="2026-12-02",
            min_duration_seconds=300,
            exclude_keywords=["FRESH"],
        )
        record = next(s for s in list_subscriptions(self.vault) if s["sub_id"] == sid)
        self.assertEqual(record["mode"], "capture")
        self.assertEqual(record["exclude_keywords"], ["FRESH"])
        self.assertEqual(
            _extract_item_date("Tue, 01 Dec 2026 08:00:00 GMT"), "2026-12-01"
        )

    def test_schedule_spec_emits_nighttime_flags(self):
        from knowledge_wiki.feed_scheduler import _spec

        spec = _spec(
            self.vault,
            at="02:00",
            window="00:00-06:00",
            include_backfill=True,
            ac_only=True,
            prevent_sleep=True,
            with_digest=True,
            max_digests=1,
            digest_backend="codex",
        )
        argv = spec.command_argv()
        for flag in (
            "--window",
            "--include-backfill",
            "--ac-only",
            "--prevent-sleep",
            "--with-digest",
            "--max-digests",
            "--digest-backend",
        ):
            self.assertIn(flag, argv)

    def test_digest_global_switch_daily_quota_and_persisted_pending_source(self):
        sid = self.add_sub(mode="digest")
        update_subscription_policy(self.vault, sid, clear_auto_since=True)
        source = {
            "source_id": "source-digest",
            "title": "精读测试",
            "url": "https://audio.example/digest",
            "published": "2026-12-01",
            "duration_seconds": 2400,
        }
        check_result = {
            "ok": True,
            "sub_id": sid,
            "name": "Test",
            "kind": "podcast",
            "new_items": [source],
            "items": [{**source, "already_captured": False}],
        }
        calls = []

        def capture(vault, url, **kwargs):
            calls.append(url)
            version_dir = vault.sources_dir / "source-digest" / "v1"
            version_dir.mkdir(parents=True, exist_ok=True)
            (version_dir / "evidence.md").write_text("evidence", encoding="utf-8")
            vault.source_registry_dir.mkdir(parents=True, exist_ok=True)
            (vault.source_registry_dir / "source-digest.json").write_text(
                json.dumps(
                    {
                        "source_id": "source-digest",
                        "current_version": "v1",
                        "title": "精读测试",
                    }
                ),
                encoding="utf-8",
            )
            return {
                "version": "v1",
                "evidence_path": "sources/source-digest/v1/evidence.md",
            }

        digest_calls = []

        def digest_fn(vault, source_id):
            digest_calls.append(source_id)
            return {
                "ok": True,
                "digest_path": "library/source-digest/v1/digest.md",
                "quality_metrics": {"retention_ratio": 0.9},
            }

        configure_auto_digest(self.vault, enabled=False)
        with patch(
            "knowledge_wiki.feed_sync.check_subscriptions", return_value={"results": []}
        ):
            disabled = sync_subscriptions(
                self.vault,
                sub_id=sid,
                now_iso="2026-12-02T02:00:00+00:00",
                capture_fn=capture,
                with_digest=True,
                digest_fn=digest_fn,
            )
        self.assertEqual(digest_calls, [])
        self.assertEqual(
            disabled["digest_budget"]["skipped_reason"], "auto_digest_disabled"
        )

        configure_auto_digest(self.vault, enabled=True, max_digests_per_day=1)
        with patch(
            "knowledge_wiki.feed_sync.check_subscriptions",
            return_value={"results": [check_result]},
        ):
            first = sync_subscriptions(
                self.vault,
                sub_id=sid,
                now_iso="2026-12-02T03:00:00+00:00",
                capture_fn=capture,
                with_digest=True,
                digest_fn=digest_fn,
            )
        self.assertEqual(len(first["digested"]), 1)
        self.assertIn(
            "[[library/source-digest/v1/digest|",
            Path(first["inbox_report_path"]).read_text(encoding="utf-8"),
        )
        captured_result = {
            "ok": True,
            "sub_id": sid,
            "name": "Test",
            "kind": "podcast",
            "new_items": [],
            "items": [{**source, "already_captured": True}],
        }
        with patch(
            "knowledge_wiki.feed_sync.check_subscriptions",
            return_value={"results": [captured_result]},
        ):
            second = sync_subscriptions(
                self.vault,
                sub_id=sid,
                now_iso="2026-12-02T04:00:00+00:00",
                with_digest=True,
                digest_fn=digest_fn,
            )
        self.assertEqual(len(calls), 1)
        self.assertTrue(
            any(
                item["reason"] == "budget_daily_digests"
                for item in second["digest_skipped"]
            )
        )

    def test_dry_run_no_state_or_inbox_and_budget_filter(self):
        sid = self.add_sub()
        result = sync_subscriptions(
            self.vault,
            sub_id=sid,
            dry_run=True,
            fetcher=self.fetcher,
            now_iso="2026-12-02T10:00:00+00:00",
        )
        self.assertTrue(result["dry_run"])
        self.assertFalse(sync_state_file(self.vault).exists())
        self.assertFalse(inbox_updates_file(self.vault).exists())
        self.assertEqual(result["planned_captures"], [])
        update_subscription_policy(
            self.vault, sid, min_duration_seconds=0, clear_auto_since=True
        )
        result = sync_subscriptions(
            self.vault, sub_id=sid, dry_run=True, fetcher=self.fetcher, max_items=0
        )
        self.assertTrue(
            any(x["reason"] == "budget_max_items" for x in result["skipped"])
        )

    def test_mixed_ir_dry_run_applies_asr_and_digest_budgets(self):
        fixtures = Path(__file__).parent / "fixtures" / "capture_p1" / "earnings_ir"
        feed_url = "https://nvidianews.nvidia.com/cats/press_release.xml"
        filing_url = "https://investor.example.test/quarterly.pdf"
        audio_title = "NVIDIA Q3 FY2027 Earnings Call"
        feed = ET.fromstring((fixtures / "newsroom-rss.xml").read_bytes())
        channel = feed.find("channel")
        release_url = channel.findtext("item/link")
        channel.append(ET.fromstring(f"""<item xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
          <title>{audio_title}</title><guid>earnings-call</guid>
          <enclosure url="https://media.example.test/call.mp3" type="audio/mpeg"/>
          <itunes:duration>00:30:00</itunes:duration>
        </item>"""))
        channel.append(ET.fromstring(f"""<item>
          <title>NVIDIA Q3 FY2027 Form 10-Q</title><guid>filing</guid>
          <enclosure url="{filing_url}" type="application/pdf"/>
        </item>"""))
        responses = {
            feed_url: ET.tostring(feed),
            release_url: (fixtures / "financial-release.html").read_bytes(),
        }

        def fetcher(url, timeout):
            return responses[url]

        sub = add_subscription(
            self.vault, url=feed_url, mode="digest", fetcher=fetcher
        )["subscription"]
        sid = sub["sub_id"]
        self.assertEqual(sub["kind"], "ir_rss")
        release = capture_url(self.vault, release_url, fetcher=fetcher)
        capture = Mock()
        digest = Mock()

        def plan(*, with_digest=True, max_digests=None):
            return sync_subscriptions(
                self.vault, sub_id=sid, fetcher=fetcher, dry_run=True,
                include_backfill=True, max_asr_minutes=15, now_iso="2026-12-02T12:00:00+00:00",
                with_digest=with_digest, max_digests=max_digests,
                capture_fn=capture, digest_fn=digest,
            )

        disabled = plan()
        self.assertEqual(disabled["budgets"]["planned_asr_minutes"], 0)
        self.assertEqual(len(disabled["planned_captures"]), 2)
        self.assertIn(filing_url, [item["url"] for item in disabled["planned_captures"]])
        self.assertEqual(
            [(item["title"], item["reason"]) for item in disabled["skipped"]],
            [(audio_title, "budget_max_asr_minutes")],
        )
        self.assertEqual(disabled["planned_digests"], [])
        self.assertEqual(disabled["digest_budget"]["skipped_reason"], "auto_digest_disabled")

        configure_auto_digest(self.vault, enabled=True, max_digests_per_run=1, max_digests_per_day=3)
        self.assertEqual(plan(with_digest=False)["planned_digests"], [])
        per_run = plan()
        self.assertEqual(len(per_run["planned_digests"]), 1)
        self.assertEqual(
            [item["reason"] for item in per_run["digest_skipped"]],
            ["budget_max_digests_per_run"] * 2,
        )
        allowed = plan(max_digests=3)
        self.assertEqual(len(allowed["planned_digests"]), 3)
        self.assertIn(
            release["source_id"], [item["source_id"] for item in allowed["planned_digests"]]
        )

        configure_auto_digest(self.vault, max_digests_per_day=0)
        daily = plan()
        self.assertEqual(daily["planned_digests"], [])
        self.assertEqual(
            [item["reason"] for item in daily["digest_skipped"]],
            ["budget_daily_digests"] * 3,
        )
        update_subscription_policy(
            self.vault, sid, min_duration_seconds=2000, exclude_keywords=["developer guide"]
        )
        filtered = plan(with_digest=False)
        self.assertEqual([item["url"] for item in filtered["planned_captures"]], [filing_url])
        self.assertCountEqual(
            [item["reason"] for item in filtered["skipped"]],
            ["below_min_duration", "excluded_keyword"],
        )

        configure_auto_digest(self.vault, max_digests_per_day=3)
        update_subscription_policy(self.vault, sid, mode="notify")
        notification = plan()
        self.assertEqual(len(notification["notify_items"]), 3)
        self.assertEqual(notification["planned_captures"], [])
        self.assertEqual(notification["planned_digests"], [])
        capture.assert_not_called()
        digest.assert_not_called()
        self.assertFalse(sync_state_file(self.vault).exists())
        self.assertFalse(inbox_updates_file(self.vault).exists())

    def test_lock_contention(self):
        from knowledge_wiki.feed_sync import sync_lock_file

        with acquire_sync_lock(sync_lock_file(self.vault)) as acquired:
            self.assertTrue(acquired)
            result = sync_subscriptions(self.vault, dry_run=False)
            self.assertTrue(result["skipped_locked"])

    def test_failure_ledger_backoff_exhaustion_and_manual_retry(self):
        from datetime import datetime, timedelta, timezone

        sid = self.add_sub()
        update_subscription_policy(
            self.vault, sid, clear_auto_since=True, min_duration_seconds=0
        )
        calls = {"count": 0}

        def fail(vault, url, **kwargs):
            calls["count"] += 1
            raise RuntimeError("offline capture failure")

        base = datetime(2026, 12, 2, 10, tzinfo=timezone.utc)
        first = sync_subscriptions(
            self.vault,
            sub_id=sid,
            fetcher=self.fetcher,
            capture_fn=fail,
            now_iso=base.isoformat(),
        )
        self.assertEqual(first["failed"][0]["attempts"], 1)
        entry = next(
            iter(
                json.loads(sync_state_file(self.vault).read_text())["retries"].values()
            )
        )
        self.assertEqual(entry["last_error_code"], "CAPTURE_FAILED")
        waiting = sync_subscriptions(
            self.vault,
            sub_id=sid,
            fetcher=self.fetcher,
            capture_fn=fail,
            now_iso=(base + timedelta(seconds=20)).isoformat(),
        )
        self.assertTrue(any(x["reason"] == "retry_backoff" for x in waiting["skipped"]))
        sync_subscriptions(
            self.vault,
            sub_id=sid,
            fetcher=self.fetcher,
            capture_fn=fail,
            now_iso=(base + timedelta(seconds=1801)).isoformat(),
        )
        exhausted = sync_subscriptions(
            self.vault,
            sub_id=sid,
            fetcher=self.fetcher,
            capture_fn=fail,
            now_iso=(base + timedelta(seconds=9002)).isoformat(),
        )
        self.assertEqual(exhausted["failed"][0]["attempts"], 3)
        entry = next(
            iter(
                json.loads(sync_state_file(self.vault).read_text())["retries"].values()
            )
        )
        self.assertTrue(entry["exhausted"])
        retry = sync_subscriptions(
            self.vault,
            sub_id=sid,
            fetcher=self.fetcher,
            capture_fn=lambda vault, url, **kw: {
                "source_id": exhausted["failed"][0]["source_id"],
                "version": "v1",
                "evidence_path": "sources/x/v1/evidence.md",
            },
            retry_failed=True,
            now_iso=(base + timedelta(seconds=11000)).isoformat(),
        )
        self.assertEqual(len(retry["captured"]), 1)
        self.assertTrue(inbox_updates_file(self.vault).is_file())
        self.assertIn(
            "[[sources/x/v1/evidence.md|Fresh Episode]]",
            inbox_updates_file(self.vault).read_text(),
        )

    def test_launchd_artifact_and_unsupported_backends(self):
        spec = ScheduleSpec(
            self.vault.root,
            "test",
            21600,
            None,
            3,
            180,
            "auto",
            "python",
            "src",
            self.root / "sync.log",
            "00:00-06:00",
            True,
            True,
            True,
            True,
            1,
            "codex",
        )
        artifact = self.root / "artifacts"
        scheduler = MacOSLaunchdScheduler()
        status = scheduler.install(self.vault, spec, load=False, artifact_dir=artifact)
        path = Path(status["artifact_path"])
        self.assertIn(b"plist", path.read_bytes())
        self.assertTrue(status["installed"])
        self.assertIn("wake_hint", status)
        plist_text = path.read_text(encoding="utf-8")
        for flag in (
            "--window",
            "--include-backfill",
            "--ac-only",
            "--prevent-sleep",
            "--with-digest",
            "--max-digests",
            "--digest-backend",
        ):
            self.assertIn(flag, plist_text)
        scheduler.uninstall(self.vault, unload=False, artifact_dir=artifact)
        self.assertFalse(path.exists())
        daily_spec = ScheduleSpec(
            self.vault.root,
            "knowledge-wiki-feed-sync-a1b2c3d4",
            None,
            (7, 30),
            3,
            180,
            "auto",
            "python",
            "src",
            self.root / "sync.log",
        )
        for system, needle in (("Linux", "systemd"), ("Windows", "schtasks")):
            adapter = resolve_scheduler(system)
            self.assertFalse(adapter.status(self.vault)["supported"])
            with self.assertRaises(WikiError) as ctx:
                adapter.install(self.vault, spec)
            self.assertEqual(ctx.exception.error_code, ErrorCode.ADAPTER_UNSUPPORTED)
            self.assertIn(needle, ctx.exception.repair_hints["manual_hint"])
            for flag in (
                "--window",
                "--include-backfill",
                "--ac-only",
                "--prevent-sleep",
                "--with-digest",
                "--max-digests",
                "--digest-backend",
            ):
                self.assertIn(flag, ctx.exception.repair_hints["manual_hint"])
            with self.assertRaises(WikiError) as daily_ctx:
                adapter.install(self.vault, daily_spec)
            daily_hint = daily_ctx.exception.repair_hints["manual_hint"]
            self.assertIn(
                (
                    "OnCalendar=*-*-* 07:30:00"
                    if system == "Linux"
                    else "/SC DAILY /ST 07:30"
                ),
                daily_hint,
            )

    def test_launchctl_calls_are_bounded_and_timeout_safe(self):
        scheduler = MacOSLaunchdScheduler()
        spec = ScheduleSpec(self.vault.root, "timeout-test", 3600, None, 1, 1, "auto", "python", "src", self.root / "timeout.log")
        with patch("knowledge_wiki.feed_scheduler.platform.system", return_value="Darwin"), patch(
            "knowledge_wiki.feed_scheduler.subprocess.run", side_effect=subprocess.TimeoutExpired("launchctl", 15)
        ) as run:
            status = scheduler.install(self.vault, spec, load=True, artifact_dir=self.root / "timeout-artifacts")
            self.assertIsNone(status["running"])
            self.assertEqual(len(run.call_args_list), 3)
            self.assertEqual(
                [call.args[0][1] for call in run.call_args_list],
                ["bootout", "bootstrap", "load"],
            )
            self.assertTrue(all(call.kwargs["timeout"] == 15 for call in run.call_args_list))
        with patch("knowledge_wiki.feed_scheduler.platform.system", return_value="Darwin"), patch(
            "knowledge_wiki.feed_scheduler.subprocess.run", side_effect=subprocess.TimeoutExpired("launchctl", 15)
        ) as run:
            self.assertIsNone(scheduler.status(self.vault)["running"])
            self.assertEqual(run.call_args.kwargs["timeout"], 15)
        artifact = Path(status["artifact_path"])
        with patch("knowledge_wiki.feed_scheduler.platform.system", return_value="Darwin"), patch(
            "knowledge_wiki.feed_scheduler.subprocess.run", side_effect=subprocess.TimeoutExpired("launchctl", 15)
        ) as run:
            scheduler.uninstall(self.vault, artifact_dir=self.root / "timeout-artifacts")
            self.assertEqual(len(run.call_args_list), 2)
            self.assertTrue(all(call.kwargs["timeout"] == 15 for call in run.call_args_list))
        self.assertFalse(artifact.exists())

    def test_mcp_digest_config_and_schedule_tools(self):
        server = KnowledgeWikiMcpServer(default_vault=self.vault.root)
        read = server.call_tool("wiki_feed_digest_config", {})
        self.assertFalse(json.loads(read["content"][0]["text"])["data"]["enabled"])
        changed = server.call_tool(
            "wiki_feed_digest_config", {"enabled": True, "max_digests_per_day": 2}
        )
        self.assertTrue(json.loads(changed["content"][0]["text"])["data"]["enabled"])
        status = server.call_tool("wiki_feed_schedule", {"action": "status"})
        self.assertIn("sync_status", json.loads(status["content"][0]["text"])["data"])
        artifact = self.root / "mcp-schedule.plist"
        with (
            patch.object(MacOSLaunchdScheduler, "_path", return_value=artifact),
            patch(
                "knowledge_wiki.feed_scheduler.resolve_scheduler",
                return_value=MacOSLaunchdScheduler(),
            ),
        ):
            installed = server.call_tool(
                "wiki_feed_schedule",
                {
                    "action": "install",
                    "at": "02:00",
                    "window": "00:00-06:00",
                    "with_digest": True,
                    "load": False,
                },
            )
        payload = json.loads(installed["content"][0]["text"])
        self.assertFalse(installed.get("isError", False))
        self.assertTrue(payload["ok"])
        self.assertTrue(artifact.is_file())
        self.assertIn("--with-digest", artifact.read_text(encoding="utf-8"))

    def test_two_wave_ordering_asr_budget_and_wiki_readonly_invariant(self):
        sid = self.add_sub()
        sub = next(
            item for item in list_subscriptions(self.vault) if item["sub_id"] == sid
        )
        items = [
            {
                "source_id": "wave1",
                "title": "Publisher transcript",
                "url": "https://example.test/1",
                "duration_seconds": 600,
                "has_publisher_transcript": True,
            },
            {
                "source_id": "wave2",
                "title": "Needs ASR",
                "url": "https://example.test/2",
                "duration_seconds": 600,
                "has_publisher_transcript": False,
            },
            {
                "source_id": "too-long",
                "title": "Over budget",
                "url": "https://example.test/3",
                "duration_seconds": 3600,
                "has_publisher_transcript": False,
            },
        ]
        check_result = {
            "results": [
                {
                    "ok": True,
                    "sub_id": sid,
                    "name": sub["name"],
                    "kind": "podcast_rss",
                    "new_items": items,
                }
            ]
        }
        head_before = subprocess.check_output(
            ["git", "-C", str(self.vault.root), "rev-parse", "HEAD"], text=True
        ).strip()
        wiki_root = self.vault.root / "wiki"

        def wiki_snapshot():
            if not wiki_root.exists():
                return {}
            return {
                str(path.relative_to(wiki_root)): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for path in wiki_root.rglob("*")
                if path.is_file()
            }

        wiki_before = wiki_snapshot()
        captured_order = []

        def capture(vault, url, **kwargs):
            source_id = next(item["source_id"] for item in items if item["url"] == url)
            captured_order.append(source_id)
            return {
                "version": "v1",
                "evidence_path": f"sources/{source_id}/evidence.md",
            }

        with patch(
            "knowledge_wiki.feed_sync.check_subscriptions", return_value=check_result
        ) as check_mock:
            result = sync_subscriptions(
                self.vault,
                sub_id=sid,
                max_items=5,
                max_asr_minutes=30,
                capture_fn=capture,
                now_iso="2026-12-02T10:00:00+00:00",
            )
        self.assertEqual(check_mock.call_count, 1)
        self.assertEqual(captured_order, ["wave1", "wave2"])
        budget_skip = next(
            item for item in result["skipped"] if item["source_id"] == "too-long"
        )
        self.assertEqual(budget_skip["reason"], "budget_max_asr_minutes")
        self.assertEqual(
            subprocess.check_output(
                ["git", "-C", str(self.vault.root), "rev-parse", "HEAD"], text=True
            ).strip(),
            head_before,
        )
        self.assertEqual(wiki_snapshot(), wiki_before)

    def test_parse_helpers(self):
        self.assertEqual(parse_every_interval("30m"), 1800)
        self.assertEqual(parse_daily_time("07:30"), (7, 30))
        with self.assertRaises(WikiError):
            parse_every_interval("1m")

    def test_mcp_dry_run_roundtrip(self):
        server = KnowledgeWikiMcpServer(
            default_vault=self.vault.root, fetcher=self.fetcher
        )
        sid = self.add_sub()
        response = server.call_tool(
            "wiki_feed_policy", {"sub_id": sid, "mode": "capture"}
        )
        self.assertFalse(response["isError"])
        response = server.call_tool("wiki_feed_sync", {"sub_id": sid, "dry_run": True})
        self.assertFalse(response["isError"])
        private_clip = self.vault.notes_dir / "clippings" / "private-mcp-clipping.md"
        private_clip.parent.mkdir()
        private_clip.write_text("# Private clipping\n", encoding="utf-8")
        snapshot = self._snapshot(self.vault.root)
        response = server.call_tool("wiki_feed_sync", {"dry_run": True})
        self.assertFalse(response["isError"])
        data = json.loads(response["content"][0]["text"])["data"]
        self.assertNotIn("clippings", data)
        self.assertNotIn(private_clip.name, json.dumps(data))
        self.assertEqual(snapshot, self._snapshot(self.vault.root))
        response = server.call_tool("wiki_feed_schedule_status", {})
        self.assertFalse(response["isError"])

    def test_feed_schedule_print_config_systemd_and_cron_are_readonly(self):
        src_dir = Path(__file__).resolve().parents[1] / "src"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(src_dir)
        env["HOME"] = str(self.home)

        def snapshot_tree() -> set[str]:
            return {str(p.relative_to(self.root)) for p in self.root.rglob("*")}

        before = snapshot_tree()

        # 1. systemd daily with nighttime flags
        proc_sys = subprocess.run(
            [
                sys.executable,
                "-m",
                "knowledge_wiki",
                "--vault",
                str(self.vault.root),
                "feed",
                "schedule",
                "print-config",
                "systemd",
                "--at",
                "00:30",
                "--window",
                "00:00-06:00",
                "--include-backfill",
                "--with-digest",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc_sys.returncode, 0, proc_sys.stderr)
        sys_data = json.loads(proc_sys.stdout)["data"]
        self.assertEqual(sys_data["target"], "systemd")
        self.assertIn('Environment="PYTHONPATH=', sys_data["service_unit"])
        self.assertIn('Environment="PYTHONUTF8=1"', sys_data["service_unit"])
        self.assertIn("--window 00:00-06:00", sys_data["service_unit"])
        self.assertIn("--include-backfill", sys_data["service_unit"])
        self.assertIn("--with-digest", sys_data["service_unit"])
        self.assertIn("OnCalendar=*-*-* 00:30:00", sys_data["timer_unit"])
        self.assertIn("systemctl --user enable --now", sys_data["enable_command"])

        # 2. cron daily & interval (--every 6h)
        proc_cron_daily = subprocess.run(
            [
                sys.executable,
                "-m",
                "knowledge_wiki",
                "--vault",
                str(self.vault.root),
                "feed",
                "schedule",
                "print-config",
                "cron",
                "--at",
                "00:30",
                "--window",
                "00:00-06:00",
                "--include-backfill",
                "--with-digest",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc_cron_daily.returncode, 0, proc_cron_daily.stderr)
        cron_daily = json.loads(proc_cron_daily.stdout)["data"]
        self.assertEqual(cron_daily["schedule_expression"], "30 0 * * *")
        self.assertIn("PYTHONPATH=", cron_daily["crontab_line"])
        self.assertIn("PYTHONUTF8=1", cron_daily["crontab_line"])
        self.assertIn("--with-digest", cron_daily["crontab_line"])

        proc_cron_every = subprocess.run(
            [
                sys.executable,
                "-m",
                "knowledge_wiki",
                "--vault",
                str(self.vault.root),
                "feed",
                "schedule",
                "print-config",
                "cron",
                "--every",
                "6h",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc_cron_every.returncode, 0, proc_cron_every.stderr)
        cron_every = json.loads(proc_cron_every.stdout)["data"]
        self.assertEqual(cron_every["schedule_expression"], "0 */6 * * *")
        self.assertIn("PYTHONPATH=", cron_every["crontab_line"])
        self.assertIn("PYTHONUTF8=1", cron_every["crontab_line"])

        # Strictly read-only: zero files created or modified on disk.
        self.assertEqual(snapshot_tree(), before)


if __name__ == "__main__":
    unittest.main()
