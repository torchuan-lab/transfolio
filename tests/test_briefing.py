from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from knowledge_wiki import CONTRACT_VERSION
from knowledge_wiki.briefing import build_briefing, show_briefing
from knowledge_wiki.briefing_renderer import validate_briefing
from knowledge_wiki.capture import _capture_cover, import_local_file
from knowledge_wiki.cli import main
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.sandbox import BRIEFING_JOURNAL
from knowledge_wiki.vault import (
    atomic_write_json,
    atomic_write_text,
    init_vault,
    load_vault,
)


class BriefingTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "vault"
        init_vault(
            self.path,
            attachments_dir=self.root / "attachments",
            preferred_language="en",
        )
        self.vault = load_vault(self.path)

    def snapshot(self):
        return {
            p.relative_to(self.path).as_posix(): hashlib.sha256(
                p.read_bytes()
            ).hexdigest()
            for p in self.path.rglob("*")
            if p.is_file()
        }

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--vault", str(self.path), *args])
        return code, json.loads(output.getvalue())

    def source(
        self,
        name,
        retrieved_at,
        *,
        score=4.8,
        summary="A source-grounded statement.",
        quote="Result: 30 units.",
        verified=True,
        include_card=True,
    ):
        raw = self.root / f"{name}.md"
        raw.write_text(
            "Two forms were compared.\nResult: 30 units.\n", encoding="utf-8"
        )
        with patch(
            "knowledge_wiki.capture.utc_now_iso", return_value=retrieved_at
        ):
            src = import_local_file(
                self.vault, raw, kind="paper", title=name, source_id=name
            )
        version = src["version"]
        library = self.vault.library_dir / name / version
        fields = {
            "schema_version": 1,
            "contract_version": CONTRACT_VERSION,
            "source_id": name,
            "source_version": version,
            "evidence_sha256": src["sha256"],
            "category": "paper",
        }
        atomic_write_json(
            library / "triage.json",
            {
                **fields,
                "overall_score": score,
                "scores": {"relevance": 5, "novelty": 4, "rigor_utility": 5},
                "decision": "skip" if score < 3 else "recommend_deep",
                "one_liner": "A comparison.",
                "archive_reason": "Not relevant to the review.",
            },
        )
        if include_card:
            atomic_write_json(
                library / "card.json",
                {
                    **fields,
                    "summary": summary,
                    "validation": {"passed": True},
                    "featured_quote": {
                        "verbatim_text": quote,
                        "verified_in_evidence": verified,
                    },
                },
            )
            atomic_write_text(library / "skim.md", "# Reviewed\n")
        return self.vault.sources_dir / name / version

    def issue(self, key):
        period = "weekly" if "-W" in key else "daily"
        return self.path / f"briefings/{period}/{key}.md"

    def ir(self, key):
        period = "weekly" if "-W" in key else "daily"
        return self.path / f".knowledge-wiki/briefings/{period}/{key}.json"

    def test_read_alias_and_missing_are_read_only(self):
        head, before = self.vault.git_head(), self.snapshot()
        code, payload = self.cli(
            "briefing", "--period", "weekly", "--week", "2026-W01"
        )
        self.assertEqual(code, 0)
        self.assertEqual(payload["data"]["key"], "2026-W01")
        self.assertFalse(payload["data"]["exists"])
        self.assertIn("build --week", payload["data"]["command_hint"])
        self.assertEqual(before, self.snapshot())
        self.assertEqual(head, self.vault.git_head())
        for args in (
            ("--period", "weekly", "--date", "2025-12-31"),
            ("--week", "2026-W54"),
            ("--period", "daily", "--week", "2026-W01"),
            ("--date", "20251231"),
        ):
            code, error = self.cli("briefing", "show", *args)
            self.assertEqual(code, 2)
            self.assertEqual(error["error_code"], ErrorCode.INVALID_INPUT)

    def test_builds_week_from_versioned_records_and_reads_pinned_view(self):
        ready = self.source("alpha", "2025-12-29T12:00:00+00:00")
        self.source("outside", "2025-12-28T11:00:00+00:00")
        self.source("waiting", "2025-12-30T11:00:00+00:00", include_card=False)
        self.source("filtered", "2025-12-30T11:00:00+00:00", score=2.0)
        cover = ready / "visuals/cover.jpg"
        cover.parent.mkdir()
        cover.write_bytes(b"cover fixture")
        result = build_briefing(self.vault, week_value="2026-W01")
        self.assertEqual(result["index_path"], "briefings/weekly/2026-W01.md")
        self.assertEqual(result["category_files"], [])
        self.assertEqual(result["collection_summary"]["sources_discovered"], 3)
        self.assertEqual(result["featured_items"][0]["source_id"], "alpha")
        markdown = self.issue("2026-W01").read_text()
        self.assertIn(
            "> [!quote] From the source\n> Result: 30 units.", markdown
        )
        self.assertIn("visuals/cover.jpg", markdown)
        self.assertNotIn("YouTube videos", markdown)
        before, head = self.snapshot(), self.vault.git_head()
        _, base = self.cli("briefing", "show", "--week", "2026-W01")
        _, full = self.cli("briefing", "--week", "2026-W01", "--show-skipped")
        self.assertNotIn("skipped_items", base["data"])
        self.assertEqual(
            {row["source_id"] for row in full["data"]["skipped_items"]},
            {"waiting", "filtered"},
        )
        self.assertEqual(before, self.snapshot())
        self.assertEqual(head, self.vault.git_head())


    def test_grouped_media_and_metadata_only_rejected_arxiv_render_once(self):
        day = "2026-01-02"
        stamp = f"{day}T13:00:00+00:00"
        primary = self.source("primary", stamp)
        self.source("mirror", stamp)
        path = primary / "metadata.json"
        metadata = json.loads(path.read_text())
        metadata["alternate_urls"] = ["https://www.youtube.com/watch?v=ABcd0001234", "javascript:bad()"]
        atomic_write_json(path, metadata)
        atomic_write_json(self.vault.state_dir / "sync-state.json", {
            "deduped_to": {"mirror": "primary"},
            "arxiv_triage": {
                "arxiv-2601.01234": {
                    "verdict": {"decision": "skip", "archive_reason": "Outside the research scope."},
                    "title": "Paper excluded before downloading",
                    "reviewed_at": stamp,
                    "privacy_scope": "public",
                },
            },
        })
        result = build_briefing(self.vault, date_value=day)
        self.assertEqual(result["collection_summary"]["sources_discovered"], 2)
        self.assertEqual([item["source_id"] for item in result["featured_items"]], ["primary"])
        content = self.issue(day).read_text()
        self.assertIn("https://www.youtube.com/watch?v=ABcd0001234", content)
        self.assertNotIn("javascript:", content)
        self.assertIn("Paper excluded before downloading · Outside the research scope.", content)
        shown = show_briefing(self.vault, date_value=day, show_skipped=True)
        archived, = shown["skipped_items"]
        self.assertEqual(archived["source_id"], "arxiv-2601.01234")
        self.assertNotIn("evidence_path", archived)

        state_path = self.vault.state_dir / "sync-state.json"
        broken = json.loads(state_path.read_text())
        broken["deduped_to"]["primary"] = "mirror"
        atomic_write_json(state_path, broken)
        recovered = build_briefing(self.vault, date_value=day, force=True)
        self.assertEqual({row["source_id"] for row in recovered["featured_items"]}, {"primary", "mirror"})

    def test_rerender_only_is_pinned_and_strips_unverified_quotes(self):
        ready = self.source(
            "alpha",
            "2026-01-02T09:00:00+00:00",
            quote="A sentence never in this source.",
        )
        build_briefing(self.vault, date_value="2026-01-02")
        self.assertNotIn("[!quote]", self.issue("2026-01-02").read_text())
        snapshot_before = json.loads(self.ir("2026-01-02").read_text())
        (self.vault.library_dir / "alpha" / ready.name / "card.json").unlink()
        with (
            patch(
                "knowledge_wiki.briefing._collect",
                side_effect=AssertionError("unexpected collection"),
            ),
            patch(
                "knowledge_wiki.briefing._local_client",
                side_effect=AssertionError("unexpected inference"),
            ),
        ):
            result = build_briefing(
                self.vault, date_value="2026-01-02", rerender_only=True
            )
        self.assertTrue(result["rerender_only"])
        self.assertEqual(
            snapshot_before, json.loads(self.ir("2026-01-02").read_text())
        )

    def test_rerender_blocks_overlong_or_unbound_snapshot(self):
        self.source("alpha", "2026-01-02T09:00:00+00:00")
        build_briefing(self.vault, date_value="2026-01-02")
        snapshot = json.loads(self.ir("2026-01-02").read_text())
        item = next(iter(snapshot["items"].values()))
        document = self.issue("2026-01-02").read_text()
        item["summary"] = "x" * 201
        atomic_write_json(self.ir("2026-01-02"), snapshot)
        with self.assertRaises(WikiError) as exc:
            build_briefing(
                self.vault, date_value="2026-01-02", rerender_only=True
            )
        self.assertEqual(exc.exception.error_code, ErrorCode.INVALID_INPUT)
        self.assertEqual(document, self.issue("2026-01-02").read_text())
        item["summary"] = "Test"
        item["evidence_path"] = "notes/other-source.md"
        atomic_write_json(self.ir("2026-01-02"), snapshot)
        with self.assertRaises(WikiError) as exc:
            build_briefing(
                self.vault, date_value="2026-01-02", rerender_only=True
            )
        self.assertEqual(exc.exception.error_code, ErrorCode.SCOPE_VIOLATION)

    def test_same_quote_count_cannot_hide_fabricated_text(self):
        self.source("alpha", "2026-01-02T09:00:00+00:00")
        build_briefing(self.vault, date_value="2026-01-02")
        snapshot = json.loads(self.ir("2026-01-02").read_text())
        markdown = (
            self.issue("2026-01-02")
            .read_text()
            .replace("Result: 30 units.", "Result: 300 units.")
        )
        with self.assertRaises(WikiError) as exc:
            validate_briefing(
                self.vault, snapshot, {snapshot["rendered_files"][0]: markdown}
            )
        self.assertEqual(exc.exception.error_code, ErrorCode.QUOTE_NOT_FOUND)

    def test_same_day_merges_and_next_issue_includes_late_captures(self):
        old_tz = os.environ.get("TZ")
        self.addCleanup(time.tzset)
        self.addCleanup(
            lambda: os.environ.pop("TZ", None)
            if old_tz is None
            else os.environ.__setitem__("TZ", old_tz)
        )
        os.environ["TZ"] = "Asia/Shanghai"
        time.tzset()
        self.source("early", "2026-01-02T22:00:00+00:00")
        with patch("knowledge_wiki.briefing.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(
                2026, 1, 3, 0, tzinfo=timezone.utc
            )
            first = build_briefing(self.vault, date_value="2026-01-03")
            self.assertEqual(
                [item["source_id"] for item in first["featured_items"]],
                ["early"],
            )
            self.source("same", "2026-01-03T01:00:00+00:00")
            clock.now.return_value = datetime(
                2026, 1, 3, 2, tzinfo=timezone.utc
            )
            merged = build_briefing(self.vault, date_value="2026-01-03")
            self.assertEqual(
                {item["source_id"] for item in merged["featured_items"]},
                {"early", "same"},
            )
            self.assertTrue(
                build_briefing(self.vault, date_value="2026-01-03")["reused"]
            )
            self.source("late", "2026-01-03T11:00:00+00:00")
            clock.now.return_value = datetime(
                2026, 1, 4, 0, tzinfo=timezone.utc
            )
            second = build_briefing(self.vault, date_value="2026-01-04")
        self.assertEqual(
            [item["source_id"] for item in second["featured_items"]], ["late"]
        )

    def test_healthy_cache_restores_edited_output_without_model(self):
        build_briefing(self.vault, date_value="2026-01-02")
        original = self.issue("2026-01-02").read_text()
        self.issue("2026-01-02").write_text(original + "\nEdited\n")
        with patch(
            "knowledge_wiki.briefing._local_client",
            side_effect=AssertionError("unexpected inference"),
        ):
            build_briefing(self.vault, date_value="2026-01-02")
        self.assertEqual(self.issue("2026-01-02").read_text(), original)

    def test_interrupted_commit_requires_writer_and_recovers(self):
        def interrupt(path, content):
            if path.suffix == ".json":
                raise OSError("synthetic partial write")
            atomic_write_text(path, content)

        with (
            patch(
                "knowledge_wiki.sandbox.atomic_write_text",
                side_effect=interrupt,
            ),
            self.assertRaises(OSError),
        ):
            build_briefing(self.vault, date_value="2026-01-02")
        self.assertTrue((self.path / BRIEFING_JOURNAL).is_file())
        before = self.snapshot()
        with self.assertRaises(WikiError) as exc:
            show_briefing(self.vault, date_value="2026-01-02")
        self.assertEqual(exc.exception.error_code, ErrorCode.GIT_DIRTY_CONFLICT)
        self.assertEqual(before, self.snapshot())
        build_briefing(self.vault, date_value="2026-01-02")
        self.assertFalse((self.path / BRIEFING_JOURNAL).exists())
        self.assertTrue(
            show_briefing(self.vault, date_value="2026-01-02")["exists"]
        )

    def test_cover_fetch_and_resize_are_optional(self):
        source = self.source("alpha", "2026-01-02T09:00:00+00:00")
        url = "https://example.invalid/cover.png"
        jpeg = b"\xff\xd8\xffsample\xff\xd9"

        def fetcher(_url, _timeout):
            return b"\x89PNG\r\n\x1a\n" + b"sample"

        with patch("knowledge_wiki.capture.shutil.which", return_value=None):
            _capture_cover(self.vault, "alpha", source.name, url, fetcher)
        self.assertFalse((source / "visuals/cover.jpg").exists())
        with (
            patch(
                "knowledge_wiki.capture.shutil.which",
                return_value="/fake/ffmpeg",
            ),
            patch(
                "knowledge_wiki.capture.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    [],
                    0,
                    stdout=jpeg,
                ),
            ) as resize,
        ):
            _capture_cover(self.vault, "alpha", source.name, url, fetcher)
        self.assertEqual((source / "visuals/cover.jpg").read_bytes(), jpeg)
        self.assertIn("800", " ".join(resize.call_args.args[0]))


if __name__ == "__main__":
    unittest.main()
