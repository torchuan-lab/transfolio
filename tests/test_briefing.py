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
from knowledge_wiki.briefing import (
    build_briefing,
    build_feed_briefings,
    show_briefing,
)
from knowledge_wiki.briefing_renderer import validate_briefing
from knowledge_wiki.capture import _capture_cover, import_local_file
from knowledge_wiki.cli import main
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.feed_sync import sync_state_file
from knowledge_wiki.sandbox import BRIEFING_JOURNAL
from knowledge_wiki.vault import (
    atomic_write_json,
    atomic_write_text,
    init_vault,
    load_vault,
    read_vault_config,
    save_vault_config,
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
        with (
            patch("knowledge_wiki.briefing.build_briefing") as build,
            patch("knowledge_wiki.briefing._local_client") as model,
        ):
            for action in ((), ("show",)):
                code, payload = self.cli("briefing", *action, "--week", "2026-W01")
                self.assertEqual(code, 0)
                self.assertEqual(payload["data"]["key"], "2026-W01")
                self.assertFalse(payload["data"]["exists"])
                self.assertIn("build --week", payload["data"]["command_hint"])
            build.assert_not_called()
            model.assert_not_called()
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

    def test_show_auto_build_is_explicit_and_reuses_the_existing_issue(self):
        with patch("knowledge_wiki.briefing._local_client") as model:
            head = self.vault.git_head()
            args = ("briefing", "show", "--date", "2026-01-02", "--auto-build")
            code, payload = self.cli(*args)
            self.assertEqual(code, 0)
            self.assertTrue(payload["data"]["auto_built"])
            self.assertTrue(self.issue("2026-01-02").is_file())
            before = self.snapshot()
            code, payload = self.cli(*args)
            self.assertEqual(code, 0)
            self.assertTrue(payload["data"]["exists"])
            self.assertNotIn("auto_built", payload["data"])
            model.assert_not_called()
            self.assertEqual(before, self.snapshot())
            self.assertEqual(head, self.vault.git_head())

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
        metadata["privacy_scope"] = "public"
        metadata["alternate_urls"] = ["https://www.youtube.com/watch?v=ABcd0001234", "javascript:bad()"]
        atomic_write_json(path, metadata)
        registration = self.vault.source_registry_dir / "primary.json"
        atomic_write_json(registration, {**json.loads(registration.read_text()), "privacy_scope": "public"})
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

    def test_offline_weekly_focus_questions_in_manual_and_scheduled_issues(self):
        config = read_vault_config(self.vault)
        question = "Which experiments can be reproduced?"
        config["interests"] = {"focus_questions": [question]}
        config["briefing"] = {"weekly_day": "wednesday"}
        save_vault_config(self.vault, config)

        with patch("knowledge_wiki.briefing._local_client", return_value=None):
            code, payload = self.cli("briefing", "build", "--week", "2026-W01")
        self.assertEqual(code, 0, payload)

        now = datetime(2026, 1, 7, 12).astimezone()
        with patch("knowledge_wiki.briefing._local_client", side_effect=AssertionError("unexpected local model")):
            build_feed_briefings(self.vault, now.date(), now, {})

        for key in ("2026-W01", "2026-W02"):
            with self.subTest(key=key):
                ir = json.loads(self.ir(key).read_text())
                self.assertEqual(ir["cross_source_synthesis"], {
                    "sections": [],
                    "focus_question_updates": [{"question": question, "update": "No new signal"}],
                })
                markdown = self.issue(key).read_text()
                self.assertIn("### Focus questions", markdown)
                self.assertIn(f"{question} · No new signal", markdown)

    def test_feed_issues_are_offline_and_backfill_affected_local_periods(self):
        config = read_vault_config(self.vault)
        config["briefing"] = {"weekly_day": "wednesday"}
        save_vault_config(self.vault, config)
        now = datetime(2026, 1, 7, 12).astimezone()
        day = now.date()
        version = self.source("resumed", now.isoformat()).name
        state = {"feed_entries": {
            "resumed": {"observed_at": datetime(2026, 1, 2, 12).astimezone().isoformat(), "version": version,
                        "status": "ready", "mode": "skim"},
            "notify-xyz": {"title": "A public discovery", "observed_at": now.isoformat(),
                           "status": "notify", "url": "https://example.test/episode?utm_source=test"},
            "blocked-xyz": {"title": "Restricted source", "observed_at": now.isoformat(),
                            "status": "blocked_access", "url": "https://example.test/x?token=hidden"},
        }, "runs": [{
            "synced_at": now.isoformat(), "engines": {"asr": "offline", "llm_local": "auth_required"},
            "subscription_warnings": [{"sub_id": "sub-test", "consecutive_failures": 3, "stale": True}],
        }]}
        atomic_write_json(sync_state_file(self.vault), state)
        dirty = {"2026-01-02": True}
        with patch("knowledge_wiki.briefing._local_client", side_effect=AssertionError("unexpected local model")):
            issues = build_feed_briefings(self.vault, day, now, dirty)
        self.assertEqual({(row["period"], row["key"]) for row in issues}, {
            ("daily", "2026-01-02"), ("daily", day.isoformat()), ("weekly", "2026-W01"), ("weekly", "2026-W02"),
        })
        self.assertFalse(dirty)
        self.assertEqual(show_briefing(self.vault, date_value="2026-01-02")["featured_items"][0]["source_id"], "resumed")
        current = self.issue(day.isoformat()).read_text()
        self.assertIn("[A public discovery](<https://example.test/episode>)", current)
        self.assertIn("Access restricted", current)
        self.assertIn("3 consecutive checks failed", current)
        self.assertNotIn("token=", current)

    def test_feed_entry_hides_old_public_link_when_source_becomes_local_only(self):
        day = "2026-01-02"
        stamp = datetime(2026, 1, 2, 12).astimezone().isoformat()
        source = self.source("episode", stamp)
        metadata_path = source / "metadata.json"
        registry_path = self.vault.source_registry_dir / "episode.json"
        metadata = json.loads(metadata_path.read_text())
        registration = json.loads(registry_path.read_text())
        atomic_write_json(metadata_path, {**metadata, "privacy_scope": "public"})
        atomic_write_json(registry_path, {**registration, "privacy_scope": "public"})
        url = "https://example.test/episode"
        row = {
            "title": "Recorded episode", "observed_at": stamp, "version": source.name,
            "status": "ready", "mode": "capture", "privacy_scope": "public", "url": url,
        }
        state_path = sync_state_file(self.vault)
        atomic_write_json(state_path, {"feed_entries": {"episode": row}})
        build_briefing(self.vault, date_value=day, deterministic=True)
        self.assertIn(f"<{url}>", self.issue(day).read_text())

        atomic_write_json(metadata_path, {**metadata, "privacy_scope": "local_only"})
        build_briefing(self.vault, date_value=day, deterministic=True)
        self.assertNotIn(url, self.issue(day).read_text())
        items = show_briefing(self.vault, date_value=day, show_skipped=True)["skipped_items"]
        self.assertEqual(items[0]["privacy_scope"], "local_only")
        self.assertNotIn("url", items[0])

        atomic_write_json(metadata_path, {**metadata, "privacy_scope": "public"})
        atomic_write_json(state_path, {"feed_entries": {"episode": {**row, "privacy_scope": "local_only"}}})
        build_briefing(self.vault, date_value=day, deterministic=True)
        self.assertNotIn(url, self.issue(day).read_text())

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

    def test_deterministic_weekly_build_reuses_existing_model_synthesis(self):
        week = "2026-W01"
        self.source("alpha", "2026-01-01T12:00:00+00:00")
        self.source("beta", "2026-01-02T12:00:00+00:00")
        section = {
            "title": "Shared methods",
            "resonances": ["Both studies report their measurement procedure."],
            "viewpoints": [],
            "eval_caveats": [],
        }
        synthesis = {"sections": [section], "focus_question_updates": []}
        with (
            patch("knowledge_wiki.briefing._local_client", return_value=object()),
            patch("knowledge_wiki.briefing._weekly_context", return_value=(synthesis, "test-model")) as context,
        ):
            code, report = self.cli("briefing", "build", "--week", week)
            self.assertEqual(code, 0, report)
            context.assert_called_once()

        issue, snapshot = self.issue(week), self.ir(week)
        markdown, ir = issue.read_bytes(), snapshot.read_bytes()
        self.assertIn(b"### Shared methods", markdown)
        with patch("knowledge_wiki.briefing._local_client", side_effect=AssertionError("unexpected local model")):
            scheduled = build_briefing(self.vault, week_value=week, deterministic=True)
        self.assertEqual(issue.read_bytes(), markdown)
        self.assertEqual(snapshot.read_bytes(), ir)
        self.assertTrue(scheduled["reused"])

        revised = {**synthesis, "sections": [{**section, "title": "Updated overview"}]}
        with (
            patch("knowledge_wiki.briefing._local_client", return_value=object()),
            patch("knowledge_wiki.briefing._weekly_context", return_value=(revised, "test-model")) as context,
        ):
            code, report = self.cli("briefing", "build", "--week", week, "--force")
            self.assertEqual(code, 0, report)
            context.assert_called_once()
        self.assertIn(b"### Updated overview", issue.read_bytes())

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

    def test_host_agent_triage_digest_and_include_captured_without_local_llm(self):
        from knowledge_wiki.human_format import render_human_response
        from knowledge_wiki.triage import record_triage

        day = "2026-01-03"
        stamp = f"{day}T10:00:00+00:00"

        def capture_only(name: str, body: str) -> dict[str, str]:
            raw = self.root / f"{name}.md"
            raw.write_text(body, encoding="utf-8")
            with patch("knowledge_wiki.capture.utc_now_iso", return_value=stamp):
                return import_local_file(
                    self.vault, raw, kind="paper", title=name, source_id=name
                )

        # 1) Host-Agent recorded triage (no local LLM card.json)
        s_triage = capture_only("jepa-triage", "I-JEPA predicts missing representations in latent space.\n")
        record_triage(
            self.vault,
            s_triage["source_id"],
            {
                "evidence_cue": "CVPR 2023 foundational image JEPA paper.",
                "relevance": 5,
                "novelty": 5,
                "rigor_utility": 5,
                "section_id": None,
                "matched_focus_questions": [],
                "one_liner": "Foundational image JEPA latent prediction.",
                "archive_reason": None,
            },
            model_id="codex-host",
        )

        # 2) Host-Agent curated digest.md without triage.json or card.json
        s_digest = capture_only("awq-digest", "AWQ protects 1% salient weights for 4-bit quantization.\n")
        digest_dir = self.vault.library_dir / s_digest["source_id"] / s_digest["version"]
        atomic_write_text(
            digest_dir / "digest.md",
            "---\ntitle: AWQ Digest\nsummary: Protecting 1% salient weights preserves 4-bit LLM accuracy.\n---\n\n# AWQ\n",
        )

        # 3) Raw captured source with neither triage nor digest
        s_raw = capture_only("raw-paper", "Freshly captured paper awaiting review.\n")

        # Default build includes Host-Agent triage + curated digest automatically, skips raw-paper
        built = build_briefing(self.vault, date_value=day)
        featured_ids = {item["source_id"] for item in built["featured_items"]}
        self.assertEqual(featured_ids, {"jepa-triage", "awq-digest"})
        shown = show_briefing(self.vault, date_value=day, show_skipped=True)
        self.assertEqual([item["source_id"] for item in shown["skipped_items"]], ["raw-paper"])
        md = self.issue(day).read_text(encoding="utf-8")
        self.assertIn("digest.md", md)
        self.assertIn("Foundational image JEPA latent prediction", md)

        # --include-captured via CLI also includes raw-paper (0 local LLM required)
        code, payload = self.cli("briefing", "build", "--date", day, "--include-captured")
        self.assertEqual(code, 0)
        self.assertEqual(
            {item["source_id"] for item in payload["data"]["featured_items"]},
            {"jepa-triage", "awq-digest", s_raw["source_id"]},
        )

        # --include-captured + --rerender-only rejected cleanly
        code_err, err = self.cli("briefing", "build", "--date", day, "--include-captured", "--rerender-only")
        self.assertEqual(code_err, 2)
        self.assertEqual(err["error_code"], ErrorCode.INVALID_INPUT)

        # Empty briefing human rendering gives actionable Host-Agent tip
        rendered = render_human_response(
            "briefing-show",
            {
                "period": "daily",
                "key": day,
                "exists": True,
                "index_path": f"briefings/daily/{day}.md",
                "collection_summary": {"sources_discovered": 2, "sources_curated": 0},
                "featured_items": [],
            },
        )
        self.assertIn("--include-captured", rendered)


if __name__ == "__main__":
    unittest.main()
