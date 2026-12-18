"""Tests for multi-provider ModelClient, pi 1.10.0 Runtime, verify-repair loops, and Auto-Dreaming."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from knowledge_wiki.auto_digest import PiDigestRunner, resolve_digest_runner
from knowledge_wiki.auto_dream import (
    _ai_route_candidates,
    configure_dream,
    dream_queue_path,
    dream_state_path,
    run_auto_dream,
    scan_dream_candidates,
)
from knowledge_wiki.capture import import_local_file
from knowledge_wiki.cli import main
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.model_client import ModelClient, configure_model_slot
from knowledge_wiki.proposals import prepare_ingest
from knowledge_wiki.publish import seal_and_publish
from knowledge_wiki.runtime import (
    PiModelClient,
    chat_with_model_context,
    parse_pi_json_stream,
    resolve_runtime_client,
    run_dream_synthesis,
    run_topic_synthesis,
)
from knowledge_wiki.vault import (
    atomic_write_json,
    init_vault,
    load_vault,
    utc_now_iso,
)


class _FakeRuntimeClient:
    """Deterministic fake client implementing the ModelClient `.chat()` protocol."""

    def __init__(self, responses: list[dict], *, model: str = "fake-strong", provider: str = "anthropic"):
        self._responses = list(responses)
        self.calls: list[list[dict]] = []
        self.privacy_scopes: list[str] = []
        self.endpoint = "https://api.anthropic.com/v1"
        self.model = model
        self.provider = provider
        self.slot = "llm_strong"
        self.api_key_env = None
        self.disable_thinking = False

    def chat(self, messages, **_kwargs):
        self.calls.append(list(messages))
        self.privacy_scopes.append(_kwargs["privacy_scope"])
        if not self._responses:
            raise AssertionError("FakeRuntimeClient ran out of scripted responses")
        return self._responses.pop(0)


class TestRuntimeAndAutoDream(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.vault_path = self.root / "vault"
        init_vault(
            self.vault_path,
            attachments_dir=self.root / "attachments",
            preferred_language="zh-CN",
            autonomy_mode="autonomous",
        )
        self.vault = load_vault(self.vault_path)

    def _cli(self, *args: str) -> tuple[int, dict]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--vault", str(self.vault_path), *args])
        return code, json.loads(out.getvalue())

    def _add_source(self, source_id: str, title: str, body: str, *, local_only: bool = False) -> dict:
        path = self.root / f"{source_id}.md"
        path.write_text(body, encoding="utf-8")
        return import_local_file(
            self.vault,
            path,
            kind="article",
            title=title,
            source_id=source_id,
            public_safe=not local_only,
            local_only=local_only,
        )

    def test_anthropic_gemini_and_cloud_openai_wire_protocols_and_privacy_gate(self) -> None:
        captured: list[tuple[str, dict, dict]] = []

        def fake_post(self_client, url, payload, headers):
            captured.append((url, payload, headers))
            if self_client.provider == "anthropic":
                return {"content": [{"type": "text", "text": '{"ok": true, "provider": "anthropic"}'}]}
            if self_client.provider == "gemini":
                return {"candidates": [{"content": {"parts": [{"text": '{"ok": true, "provider": "gemini"}'}]}}]}
            return {"choices": [{"message": {"content": '{"ok": true, "provider": "openai"}'}}]}

        with (
            patch.dict(os.environ, {"ANTHROPIC_KEY": "ant-test", "GEMINI_KEY": "gem-test", "OPENAI_KEY": "oai-test"}),
            patch.object(ModelClient, "_post_json", fake_post),
        ):
            ant = ModelClient("https://api.anthropic.com/v1", "claude-sonnet-4-5", slot="llm_strong", api_key_env="ANTHROPIC_KEY")
            self.assertEqual(ant.provider, "anthropic")
            res_a = ant.chat([{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}], json_schema={"type": "object"})
            self.assertEqual(res_a["provider"], "anthropic")
            self.assertTrue(captured[-1][0].endswith("/v1/messages"))
            self.assertEqual(captured[-1][2]["x-api-key"], "ant-test")
            self.assertEqual(captured[-1][1]["system"], "Be brief.")

            gem = ModelClient("https://generativelanguage.googleapis.com/v1beta", "gemini-2.5-pro", slot="llm_strong", api_key_env="GEMINI_KEY")
            self.assertEqual(gem.provider, "gemini")
            res_g = gem.chat([{"role": "system", "content": "Sys"}, {"role": "user", "content": "hello"}], json_schema={"type": "object"})
            self.assertEqual(res_g["provider"], "gemini")
            self.assertIn("/models/gemini-2.5-pro:generateContent", captured[-1][0])
            self.assertEqual(captured[-1][2]["x-goog-api-key"], "gem-test")
            self.assertEqual(captured[-1][1]["generationConfig"]["responseMimeType"], "application/json")

            oai = ModelClient("https://api.openai.com/v1", "gpt-5", slot="llm_strong", api_key_env="OPENAI_KEY")
            oai.chat([{"role": "user", "content": "hi"}], json_schema={"type": "object"})
            self.assertNotIn("chat_template_kwargs", captured[-1][1])
            self.assertNotIn("X-oMLX-Cache-Store", captured[-1][2])

            # PrivacyGate blocks local_only on all cloud providers.
            for cloud in (ant, gem, oai):
                with self.assertRaises(WikiError) as ctx:
                    cloud.chat([{"role": "user", "content": "secret"}], privacy_scope="local_only")
                self.assertEqual(ctx.exception.error_code, ErrorCode.PRIVACY_BLOCKED)

    def test_pi_model_client_1_10_isolation_ndjson_parsing_and_error_on_exit_zero(self) -> None:
        recorded_argv: list[list[str]] = []

        def fake_runner_ok(argv, **_kw):
            recorded_argv.append(argv)
            ndjson = "\n".join(
                [
                    json.dumps({"type": "agent_start"}),
                    json.dumps(
                        {
                            "type": "message_end",
                            "message": {
                                "role": "assistant",
                                "provider": "anthropic",
                                "model": "claude-sonnet-4-5",
                                "stopReason": "stop",
                                "content": [{"type": "text", "text": '{"answer": "verified"}'}],
                            },
                        }
                    ),
                ]
            )
            return subprocess.CompletedProcess(argv, 0, ndjson, "")

        client = PiModelClient(model="anthropic/claude-sonnet-4-5", thinking="low", runner=fake_runner_ok)
        res = client.chat([{"role": "system", "content": "Return JSON"}, {"role": "user", "content": "go"}], json_schema={"type": "object"})
        self.assertEqual(res, {"answer": "verified"})
        argv = recorded_argv[0]
        for flag in ("--mode", "json", "--no-session", "--no-extensions", "--no-mcp", "--no-skills", "--no-context-files", "--no-approve", "--no-tools", "--offline"):
            self.assertIn(flag, argv)

        # local_only is always blocked on external pi runtime.
        with self.assertRaises(WikiError) as priv_ctx:
            client.chat([{"role": "user", "content": "private"}], privacy_scope="local_only")
        self.assertEqual(priv_ctx.exception.error_code, ErrorCode.PRIVACY_BLOCKED)

        # pi 1.10.0 exits 0 even when stopReason == "error" — must still raise MODEL_UNAVAILABLE!
        err_ndjson = json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "provider": "zai-coding-cn",
                    "model": "glm-5.3",
                    "stopReason": "error",
                    "errorMessage": "Connection error.: unable to get local issuer certificate",
                    "content": [],
                },
            }
        )
        parsed = parse_pi_json_stream(err_ndjson)
        self.assertEqual(parsed["stop_reason"], "error")
        err_client = PiModelClient(runner=lambda a, **_kw: subprocess.CompletedProcess(a, 0, err_ndjson, ""))
        with self.assertRaises(WikiError) as err_ctx:
            err_client.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(err_ctx.exception.error_code, ErrorCode.MODEL_UNAVAILABLE)

        # Auto-digest runner supports `--backend pi`.
        with patch("knowledge_wiki.auto_digest.shutil.which", return_value="/opt/homebrew/bin/pi"):
            runner = resolve_digest_runner("pi")
            self.assertIsInstance(runner, PiDigestRunner)

    def test_runtime_synthesis_self_repairs_fabricated_quote_and_dream_flags_conflict(self) -> None:
        quote1 = "Deterministic citation sealing prevents fabricated quotes from entering formal wiki."
        quote2 = "New benchmark results contradict the earlier latency assumption under batch size 64."
        src1 = self._add_source("src-jepa-1", "JEPA World Models", f"# JEPA\n\n{quote1}\n")
        src2 = self._add_source("src-jepa-2", "JEPA Latency Benchmark", f"# Benchmark\n\n{quote2}\n")

        bad_md = (
            "---\ntype: synthesis\ntitle: \"JEPA World Models\"\nsummary: \"Initial.\"\n"
            "tags: [jepa, world-models]\nstatus: active\ntimestamp: \"2026-12-17\"\n---\n\n"
            "# JEPA World Models\n\nClaim [S1].\n\n## Sources\n\n"
            f"- [S1] `src-jepa-1` (`{src1['version']}`): \"Fabricated sentence that does not exist\"\n"
        )
        good_md = bad_md.replace("Fabricated sentence that does not exist", quote1)
        client = _FakeRuntimeClient(
            [
                {"candidate_markdown": bad_md, "summary_markdown": "- Draft 1", "has_conflict": False, "conflict_reason": ""},
                {"candidate_markdown": good_md, "summary_markdown": "- Verified JEPA synthesis.", "has_conflict": False, "conflict_reason": ""},
            ]
        )
        synth = run_topic_synthesis(
            self.vault, "jepa-world-models", ["src-jepa-1"], title="JEPA World Models", client=client, auto_publish=True,
        )
        self.assertTrue(synth["auto_published"])
        self.assertEqual(synth["runtime"]["attempts"], 2)
        self.assertIn("QUOTE_NOT_FOUND", str(client.calls[1][-1]["content"]))

        # Dreaming with conflict forces frontmatter status: needs_review and auto-publishes.
        dream_md = (
            "---\ntype: synthesis\ntitle: \"JEPA World Models\"\nsummary: \"Updated with conflict.\"\n"
            "tags: [jepa, world-models]\nstatus: active\ntimestamp: \"2026-12-17\"\n---\n\n"
            "# JEPA World Models\n\n- superseded 2026-12-17: earlier assumption [S1]\n- new evidence [S2]\n\n"
            "## Sources\n\n"
            f"- [S1] `src-jepa-1` (`{src1['version']}`): \"{quote1}\"\n"
            f"- [S2] `src-jepa-2` (`{src2['version']}`): \"{quote2}\"\n"
        )
        dream_client = _FakeRuntimeClient(
            [
                {
                    "candidate_markdown": dream_md,
                    "summary_markdown": "- Added contradicting latency benchmark.",
                    "has_conflict": True,
                    "conflict_reason": "Batch-64 latency contradicts earlier claim.",
                }
            ]
        )
        dream_res = run_dream_synthesis(
            self.vault, "jepa-world-models", add_source_ids=["src-jepa-2"], client=dream_client, auto_publish=True,
        )
        self.assertTrue(dream_res["auto_published"])
        self.assertTrue(dream_res["needs_review"])
        self.assertTrue(dream_res["runtime"]["has_conflict"])
        published_text = (self.vault.wiki_dir / "jepa-world-models.md").read_text(encoding="utf-8")
        self.assertIn("status: needs_review", published_text)

    def test_two_stage_auto_dream_rules_ai_router_cooldown_and_briefing_refresh(self) -> None:
        q_safety1 = "OpenAI and Anthropic issued joint frontier safety warnings."
        q_safety2 = "Anthropic policy lobbying sparked open-source regulatory backlash."
        q_c1 = "Quantum error correction reduced logical qubit error rate by half."
        q_c2 = "Quantum error correction surface codes scaled to 105 physical qubits."
        q_c3 = "Quantum error correction decoding latency dropped below one microsecond."

        s_base = self._add_source("safety-1", "AI Safety Warnings", f"# Safety\n\n{q_safety1}\n")
        # Publish initial stale topic.
        prep = prepare_ingest(self.vault, "ai-safety", ["safety-1"], title="AI Safety")
        run_dir = self.vault.runs_dir / prep["run_id"]
        cand = run_dir / "candidate.md"
        summ = run_dir / "summary.md"
        cand.write_text(
            "---\ntype: synthesis\ntitle: \"AI Safety\"\nsummary: \"Safety overview.\"\n"
            "tags: [ai-safety, anthropic]\nstatus: active\ntimestamp: \"2026-01-01\"\nstale_after: \"2026-01-15\"\n---\n\n"
            f"# AI Safety\n\nSummary [S1].\n\n## Sources\n\n- [S1] `safety-1` (`{s_base['version']}`): \"{q_safety1}\"\n",
            encoding="utf-8",
        )
        summ.write_text("- Initial safety topic.\n", encoding="utf-8")
        seal_and_publish(self.vault, prep["run_id"], cand, summ)

        # Add a matching public source, a local_only source (must NOT match public topic), and a 3-source emerging cluster.
        s_match = self._add_source("safety-2", "Anthropic Regulatory Backlash", f"# Backlash\n\n{q_safety2}\n")
        self._add_source("safety-private", "Anthropic Private Memo", "Private anthropic ai-safety notes.\n", local_only=True)
        s_q1 = self._add_source("qec-1", "Quantum Error Correction Breakthrough", f"# Q1\n\n{q_c1}\n")
        s_q2 = self._add_source("qec-2", "Quantum Error Correction Surface Codes", f"# Q2\n\n{q_c2}\n")
        s_q3 = self._add_source("qec-3", "Quantum Error Correction Fast Decoding", f"# Q3\n\n{q_c3}\n")

        # Stage 1 deterministic scan (0 LLM tokens).
        scan = scan_dream_candidates(self.vault, use_ai_router=False)
        by_topic = {c["topic_id"]: c for c in scan["candidates"]}
        self.assertIn("ai-safety", by_topic)
        self.assertIn("STALE_DUE", by_topic["ai-safety"]["triggers"])
        self.assertIn("ENTITY_TAG_MATCH", by_topic["ai-safety"]["triggers"])
        self.assertIn("safety-2", by_topic["ai-safety"]["add_source_ids"])
        self.assertNotIn("safety-private", by_topic["ai-safety"]["add_source_ids"])
        cluster_items = [c for c in scan["candidates"] if c["operation"] == "synthesize"]
        self.assertTrue(cluster_items, scan["candidates"])
        self.assertIn("EMERGING_CLUSTER", cluster_items[0]["triggers"])

        # Execute autonomous Dreaming with scripted synthesis + briefing refresh.
        updated_safety_md = (
            "---\ntype: synthesis\ntitle: \"AI Safety\"\nsummary: \"Updated with backlash.\"\n"
            "tags: [ai-safety, anthropic]\nstatus: needs_review\ntimestamp: \"2026-12-17\"\n---\n\n"
            f"# AI Safety\n\nUpdated [S1] [S2].\n\n## Sources\n\n"
            f"- [S1] `safety-1` (`{s_base['version']}`): \"{q_safety1}\"\n"
            f"- [S2] `safety-2` (`{s_match['version']}`): \"{q_safety2}\"\n"
        )
        new_qec_md = (
            "---\ntype: synthesis\ntitle: \"Quantum Error Correction\"\nsummary: \"QEC progress.\"\n"
            "tags: [quantum]\nstatus: active\ntimestamp: \"2026-12-17\"\n---\n\n"
            f"# Quantum Error Correction\n\nProgress [S1] [S2] [S3].\n\n## Sources\n\n"
            f"- [S1] `qec-1` (`{s_q1['version']}`): \"{q_c1}\"\n"
            f"- [S2] `qec-2` (`{s_q2['version']}`): \"{q_c2}\"\n"
            f"- [S3] `qec-3` (`{s_q3['version']}`): \"{q_c3}\"\n"
        )
        synth_client = _FakeRuntimeClient(
            [
                {"candidate_markdown": updated_safety_md, "summary_markdown": "- Added regulatory backlash.", "has_conflict": True, "conflict_reason": "Regulatory tension"},
                {"candidate_markdown": new_qec_md, "summary_markdown": "- Created Quantum Error Correction topic.", "has_conflict": False, "conflict_reason": ""},
            ]
        )
        run_res = run_auto_dream(
            self.vault,
            max_topics=2,
            use_ai_router=False,
            build_briefing_after=True,
            auto_publish=True,
            client=synth_client,
        )
        self.assertEqual(len(run_res["executed"]), 2, run_res)
        self.assertTrue(run_res["briefing_refreshed"])
        briefing_md = (self.vault.root / run_res["briefing_path"]).read_text(encoding="utf-8")
        self.assertIn("ai-safety.md", briefing_md)
        self.assertIn("待复核", briefing_md)

        # Cooldown prevents immediate redundant re-dreaming of the same topic+sources.
        scan2 = scan_dream_candidates(self.vault, use_ai_router=False)
        self.assertNotIn("ai-safety", {c["topic_id"] for c in scan2["candidates"]})

    def _dream_cluster(self) -> dict:
        for index in range(3):
            self._add_source(f"crystal-{index}", "Crystal Lattice Measurements", "Crystal lattice observations.\n")
        return scan_dream_candidates(self.vault, use_ai_router=False)["candidates"][0]

    def _dream_snapshot(self) -> tuple[str, dict]:
        return self.vault.git_head(), {
            p.relative_to(self.vault.root): p.read_bytes()
            for p in self.vault.root.rglob("*")
            if p.is_file() and ".git" not in p.parts
        }

    def test_default_cli_dream_previews_are_read_only_and_use_no_model(self) -> None:
        self._dream_cluster()
        configure_dream(self.vault, enabled=False, max_topics_per_day=0)
        before = self._dream_snapshot()
        with patch("knowledge_wiki.auto_dream._ai_route_candidates", return_value=([], [], {"status": "ok"})) as router:
            for args in (("scan",), ("run", "--dry-run")):
                code, result = self._cli("dream", *args)
                self.assertEqual(code, 0, result)
                data = result["data"].get("scanned", result["data"])
                self.assertGreater(data["candidates_count"], 0)
            router.assert_not_called()
            for args in (("scan",), ("run", "--dry-run")):
                code, result = self._cli("dream", *args, "--ai-router")
                self.assertEqual(code, 0, result)
                data = result["data"].get("scanned", result["data"])
                self.assertEqual(data["ai_router"]["status"], "ok")
            self.assertEqual(router.call_count, 2)
        self.assertEqual(self._dream_snapshot(), before)

    def test_auto_dream_rejects_disabled_exhausted_and_cooled_before_models(self) -> None:
        candidate = self._dream_cluster()
        with (
            patch("knowledge_wiki.auto_dream._ai_route_candidates", return_value=([], [], {"status": "ok"})) as router,
            patch("knowledge_wiki.auto_dream.run_topic_synthesis", return_value={"status": "pending"}) as synth,
        ):
            configure_dream(self.vault, enabled=False)
            before = self._dream_snapshot()
            self.assertEqual(run_auto_dream(self.vault, use_ai_router=True, force=True)["executed"], [])
            self.assertEqual(self._dream_snapshot(), before)

            configure_dream(self.vault, enabled=True, max_topics_per_day=5)
            local_day = datetime.now().astimezone().date().isoformat()
            atomic_write_json(dream_state_path(self.vault), {"daily_counts": {local_day: 5}})
            before = self._dream_snapshot()
            self.assertEqual(run_auto_dream(self.vault, use_ai_router=True)["executed"], [])
            self.assertEqual(self._dream_snapshot(), before)

            atomic_write_json(dream_state_path(self.vault), {"topic_cooldowns": {candidate["cooldown_key"]: utc_now_iso()}})
            result = run_auto_dream(self.vault, use_ai_router=True)
            self.assertEqual(result["executed"], [])
            router.assert_not_called()
            synth.assert_not_called()
            self.assertFalse((self.vault.state_dir / "dream-queue.json").exists())

            configure_dream(self.vault, max_topics_per_day=0)
            forced = run_auto_dream(self.vault, use_ai_router=False, force=True)
            self.assertEqual(len(forced["executed"]), 1)
            self.assertEqual(forced["budget"]["daily_used"], 1)

    def test_auto_dream_rejects_corrupt_admission_data_without_model_or_writes(self) -> None:
        self._dream_cluster()
        state_path = dream_state_path(self.vault)
        config_path = self.vault.config_path
        config = json.loads(config_path.read_text(encoding="utf-8"))
        today = datetime.now().astimezone().date().isoformat()
        cases = (
            (state_path, "{"),
            (state_path, json.dumps({"daily_counts": 5})),
            (state_path, json.dumps({"daily_counts": {today: -1}})),
            (state_path, json.dumps({"daily_counts": {today: "NaN"}})),
            (state_path, json.dumps({"daily_counts": {today: True}})),
            (state_path, json.dumps({"topic_cooldowns": []})),
            (state_path, json.dumps({"topic_cooldowns": {"dream:crystal:": "invalid"}})),
            (config_path, "{"),
            (config_path, json.dumps({**config, "dream": None})),
            (config_path, json.dumps({**config, "dream": {"enabled": "false"}})),
            (config_path, json.dumps({**config, "dream": {"max_topics_per_day": -1}})),
        )
        with (
            patch("knowledge_wiki.auto_dream._ai_route_candidates", return_value=([], [], {"status": "ok"})) as router,
            patch("knowledge_wiki.auto_dream.run_topic_synthesis", return_value={"status": "pending"}) as synth,
        ):
            for index, (path, contents) in enumerate(cases):
                with self.subTest(path=path.name, case=index):
                    try:
                        path.write_text(contents, encoding="utf-8")
                        before = self._dream_snapshot()
                        for options in ({}, {"force": True}, {"dry_run": True}):
                            with self.assertRaises(WikiError) as blocked:
                                run_auto_dream(self.vault, use_ai_router=True, **options)
                            self.assertIn(blocked.exception.error_code, {ErrorCode.INVALID_INPUT, ErrorCode.VAULT_NOT_INITIALIZED})
                        with self.assertRaises(WikiError):
                            scan_dream_candidates(self.vault, use_ai_router=True)
                        self.assertEqual(self._dream_snapshot(), before)
                    finally:
                        if path == state_path:
                            state_path.unlink()
                        else:
                            atomic_write_json(config_path, config)
            router.assert_not_called()
            synth.assert_not_called()

    def test_semantic_router_uses_only_source_ids_sent_to_model(self) -> None:
        sources = [{
            "source_id": f"src-{i}", "title": f"Test source {i}", "kind": "article",
            "tags": [], "one_liner": "Synthetic excerpt", "privacy_scope": "local_only" if i == 30 else "public",
        } for i in range(31)]
        client = _FakeRuntimeClient([{
            "topic_matches": [{"topic_id": "crystal", "source_ids": ["src-3", "src-30"], "reason": "related"}],
            "new_topic_candidates": [{"topic_id": "novel", "source_ids": ["src-3", "src-30"]}],
        }])
        matches, clusters, _ = _ai_route_candidates(
            self.vault, [{"topic_id": "crystal"}], sources,
            topic_meta={"crystal": (set(), "public")}, client=client,
        )
        metadata = json.loads(client.calls[0][1]["content"])["recent_sources"]
        self.assertEqual(len(metadata), 30)
        self.assertEqual(client.privacy_scopes, ["public"])
        self.assertNotIn("src-30", {row["source_id"] for row in metadata})
        self.assertEqual(matches[0]["source_ids"], ["src-3"])
        self.assertEqual(clusters, [])

    def test_semantic_preview_blocks_external_backend_with_historical_private_topic(self) -> None:
        secret = "SYNTHETIC_PRIVATE_TOPIC_46"
        source = self._add_source("private-history", "Historical evidence", "Excerpt from a public note.\n")
        candidate = (
            "---\ntype: synthesis\ntitle: Private project\nsummary: " + secret + "\n"
            "tags: [private]\nstatus: active\ntimestamp: 2026-12-17\n---\n"
            "# Private project\n\nPrivate claim [S1].\n\n## Sources\n\n"
            f'- [S1] `private-history` (`{source["version"]}`): "Excerpt from a public note."\n'
        )
        local = _FakeRuntimeClient([{"candidate_markdown": candidate, "summary_markdown": "Private topic."}])
        local.endpoint = "http://127.0.0.1:8001/v1"
        run_topic_synthesis(
            self.vault, "private-project", ["private-history"], title="Private project",
            client=local, promote_topic_local_only=True, auto_publish=True,
        )
        relation_path = self.vault.topic_relations_dir / "private-project.json"
        relation = json.loads(relation_path.read_text(encoding="utf-8"))
        self.assertEqual(relation.pop("privacy_scope"), "local_only")
        atomic_write_json(relation_path, relation)
        self._add_source("public-update", "New public update", "A public source from today.\n")
        external = _FakeRuntimeClient([])
        before = self._dream_snapshot()
        from knowledge_wiki.auto_dream import _recent_ready_sources

        def public_only(vault, **kwargs):
            return [s for s in _recent_ready_sources(vault, **kwargs) if s["source_id"] == "public-update"]

        with patch("knowledge_wiki.auto_dream._recent_ready_sources", side_effect=public_only):
            blocked = scan_dream_candidates(self.vault, use_ai_router=True, client=external)
        self.assertEqual(blocked["ai_router"]["error_code"], ErrorCode.PRIVACY_BLOCKED)
        self.assertEqual(external.calls, [])
        self.assertEqual(self._dream_snapshot(), before)
        local = _FakeRuntimeClient([{"topic_matches": [], "new_topic_candidates": []}])
        local.endpoint = "http://127.0.0.1:8001/v1"
        with patch("knowledge_wiki.auto_dream._recent_ready_sources", side_effect=public_only):
            allowed = scan_dream_candidates(self.vault, use_ai_router=True, client=local)
            with patch("knowledge_wiki.runtime.detect_pi_runtime") as pi:
                no_model = scan_dream_candidates(self.vault, use_ai_router=True)
        self.assertEqual(allowed["ai_router"]["status"], "ok")
        self.assertEqual(local.privacy_scopes, ["local_only"])
        self.assertIn(secret, json.dumps(local.calls))
        self.assertEqual(no_model["ai_router"]["error_code"], ErrorCode.PRIVACY_BLOCKED)
        self.assertIn("folio evidence", " ".join(no_model["ai_router"]["suggested_actions"]))
        pi.assert_not_called()

    def test_synthesis_excludes_unused_local_metadata_and_rechecks_source_on_repair(self) -> None:
        marker = "SYNTHETIC_UNUSED_SOURCE_CONTEXT_59"
        quote = "Public lattice observation at https://example.org/paper#results."
        source = self._add_source(
            "public-lattice", "Public lattice experiment", f"---\nprivate_notes: {marker}\n---\n{quote}\n",
        )
        sid, version = source["source_id"], source["version"]
        library = self.vault.library_dir / sid / version
        library.mkdir(parents=True)
        (library / "digest.md").write_text(marker, encoding="utf-8")
        atomic_write_json(self.vault.state_dir / "glossary.json", {"private": marker})
        metadata = (self.vault.root / source["evidence_path"]).with_name("metadata.json")
        fields = json.loads(metadata.read_text(encoding="utf-8"))
        atomic_write_json(metadata, {**fields, "details": {"annotation": marker}})
        bad = (
            "---\ntitle: Public lattice\nsummary: Measured lattice.\ntags: [lattice]\n---\n"
            f'An observation [S1].\n\n## Sources\n\n- [S1] `{sid}` (`{version}`): "Invented lattice quote."\n'
        )
        remote = _FakeRuntimeClient([
            {"candidate_markdown": bad, "summary_markdown": "Draft."},
            {"candidate_markdown": bad.replace("Invented lattice quote.", quote), "summary_markdown": "Verified."},
        ])
        run_topic_synthesis(
            self.vault, "public-lattice", [sid], title="Public lattice", backend="api",
            client=remote, auto_publish=False,
        )
        self.assertEqual(remote.privacy_scopes, ["public", "public"])
        self.assertNotIn(marker, json.dumps(remote.calls))
        self.assertIn(quote, json.dumps(remote.calls))
        self.assertIn("QUOTE_NOT_FOUND", json.dumps(remote.calls[1]))

        remote = _FakeRuntimeClient([{"candidate_markdown": bad, "summary_markdown": "Draft."}])
        original_chat = remote.chat

        def change_scope(messages, **options):
            result = original_chat(messages, **options)
            atomic_write_json(metadata, {**fields, "privacy_scope": "local_only"})
            return result

        with patch.object(remote, "chat", side_effect=change_scope), self.assertRaises(WikiError) as blocked:
            run_topic_synthesis(
                self.vault, "race-lattice", [sid], title="Changing permissions", backend="api",
                client=remote, auto_publish=False,
            )
        self.assertEqual(blocked.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        self.assertEqual(remote.privacy_scopes, ["public"])

    def test_final_http_and_pi_payloads_are_checked_on_retry(self) -> None:
        messages = [{"role": "user", "content": "Use findings from https://example.org/article#public."}]
        schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
        marker = "SYNTHETIC_LOCAL_REPAIR_38"
        model = ModelClient("https://model.example.invalid/v1", "fake")
        response = {"choices": [{"message": {"content": '{"answer": "first draft"}'}}]}
        schema_error = HTTPError(model.endpoint, 400, "Unknown schema", {}, io.BytesIO())
        http_payloads = []

        def post_json(payload, _headers):
            http_payloads.append(json.loads(json.dumps(payload)))
            if len(http_payloads) == 1:
                raise schema_error
            return response

        with patch.object(model, "_post_chat", side_effect=post_json) as wire:
            with self.assertRaises(WikiError) as blocked:
                chat_with_model_context(
                    model, messages, privacy_scope="public", stage="qa", json_schema=schema,
                    validator=lambda _: [f"Remove /tmp/{marker} from the reply."],
                )
        self.assertEqual(blocked.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        self.assertEqual(wire.call_count, 2)
        self.assertIn("response_format", http_payloads[0])
        self.assertNotIn("response_format", http_payloads[1])
        self.assertNotIn(marker, json.dumps(http_payloads))

        seen = []

        def run_pi(argv, *, cwd, timeout):
            self.assertFalse(cwd.is_relative_to(self.vault.root))
            self.assertEqual(list(cwd.iterdir()), [])
            self.assertGreater(timeout, 0)
            seen.append((argv, cwd))
            output = json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop",
                "content": [{"type": "text", "text": f"Invalid JSON with /tmp/{marker}"}],
            }})
            return subprocess.CompletedProcess(argv, 0, output, "")

        pi = PiModelClient(cwd=self.vault.root, executable="pi", runner=run_pi)
        with self.assertRaises(WikiError) as blocked:
            chat_with_model_context(pi, messages, privacy_scope="public", stage="qa", json_schema=schema)
        self.assertEqual(blocked.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        self.assertEqual(len(seen), 1)
        self.assertNotIn(marker, json.dumps(seen[0][0]))
        self.assertFalse(seen[0][1].exists())

    def test_auto_dream_rechecks_admission_after_resolving_semantic_backend(self) -> None:
        self._dream_cluster()
        router = _FakeRuntimeClient([])

        def disable_after_resolving(*args, **kwargs):
            resolved = resolve_runtime_client(*args, **kwargs)
            configure_dream(self.vault, enabled=False)
            return resolved

        with patch("knowledge_wiki.auto_dream.resolve_runtime_client", side_effect=disable_after_resolving):
            result = run_auto_dream(self.vault, use_ai_router=True, router_client=router)
        self.assertEqual(result["skipped_reason"], "dream_disabled")
        self.assertEqual(router.calls, [])
        self.assertFalse((self.vault.state_dir / "dream-queue.json").exists())

    def test_auto_dream_rechecks_admission_before_router_fallback_and_repair(self) -> None:
        self._dream_cluster()
        head = self.vault.git_head()
        router_reply = json.dumps({"topic_matches": [], "new_topic_candidates": []})

        def check_case(status: int | None, *, preview: bool) -> None:
            with self.subTest(status=status, preview=preview):
                configure_dream(self.vault, enabled=not preview)
                router = ModelClient("https://model.example.invalid/v1", "fake", timeout_seconds=1)
                schema_attempts = []

                def send(payload, _headers):
                    schema_attempts.append("response_format" in payload)
                    if len(schema_attempts) == 1:
                        configure_dream(self.vault, enabled=False)
                        if status:
                            raise HTTPError(router.endpoint, status, "Schema rejected", {}, None)
                        return {"choices": [{"message": {"content": "Invalid JSON"}}]}
                    return {"choices": [{"message": {"content": router_reply}}]}

                with patch.object(router, "_post_chat", side_effect=send):
                    result = run_auto_dream(self.vault, use_ai_router=True, router_client=router, dry_run=preview)
                if preview:
                    self.assertEqual(schema_attempts, [True, False])
                    self.assertEqual(result["scanned"]["ai_router"]["status"], "ok")
                    self.assertTrue(result["planned"])
                else:
                    self.assertEqual(schema_attempts, [True])
                    self.assertEqual(result["skipped_reason"], "dream_disabled")
                self.assertEqual(result["executed"], [])
                self.assertFalse(dream_queue_path(self.vault).exists())
                self.assertFalse(dream_state_path(self.vault).exists())
                self.assertEqual(self.vault.git_head(), head)

        for status, preview in ((400, False), (422, False), (None, False), (400, True)):
            check_case(status, preview=preview)

    def test_auto_dream_rechecks_admission_before_first_pi_send_and_repair(self) -> None:
        self._dream_cluster()

        def check_case(*, disable_before_first_send: bool) -> None:
            with self.subTest(disable_before_first_send=disable_before_first_send):
                configure_dream(self.vault, enabled=True)
                calls = []

                def run_pi(argv, *, cwd, timeout):
                    calls.append(argv)
                    self.assertFalse(cwd.is_relative_to(self.vault.root))
                    self.assertGreater(timeout, 0)
                    configure_dream(self.vault, enabled=False)
                    output = json.dumps({"type": "message_end", "message": {
                        "role": "assistant", "stopReason": "stop",
                        "content": [{"type": "text", "text": "Invalid JSON"}],
                    }})
                    return subprocess.CompletedProcess(argv, 0, output, "")

                router = PiModelClient(cwd=self.vault.root, executable="pi", runner=run_pi)
                build_argv = router._build_argv

                def prepare_argv(*args, **kwargs):
                    argv = build_argv(*args, **kwargs)
                    if disable_before_first_send:
                        configure_dream(self.vault, enabled=False)
                    return argv

                with patch.object(router, "_build_argv", side_effect=prepare_argv):
                    result = run_auto_dream(self.vault, use_ai_router=True, router_client=router)
                self.assertEqual(len(calls), 0 if disable_before_first_send else 1)
                self.assertEqual(result["skipped_reason"], "dream_disabled")
                self.assertFalse(dream_queue_path(self.vault).exists())
                self.assertFalse(dream_state_path(self.vault).exists())

        check_case(disable_before_first_send=True)
        check_case(disable_before_first_send=False)

    def test_auto_dream_rechecks_synthesis_retries_and_counts_success_once(self) -> None:
        quote = "Crystal lattice observations are independently reproducible."
        sources = [
            self._add_source(f"crystal-{index}", "Crystal Lattice Measurements", quote + "\n")
            for index in range(3)
        ]
        topic_id = scan_dream_candidates(self.vault)["candidates"][0]["topic_id"]
        candidate = (
            f"---\ntype: synthesis\ntitle: {topic_id.title()}\nsummary: Measured lattice.\n"
            "tags: [lattice]\nstatus: active\ntimestamp: \"2026-12-17\"\n---\n\n"
            "Crystal lattice measurements [S1].\n\n## Sources\n\n"
            f"- [S1] `crystal-0` (`{sources[0]['version']}`): \"{quote}\"\n"
        )
        reply = json.dumps({
            "candidate_markdown": candidate, "summary_markdown": "Verified.",
            "has_conflict": False, "conflict_reason": "",
        })
        head = self.vault.git_head()

        def check_case(status: int | None, *, disable: bool) -> None:
            with self.subTest(status=status, disable=disable):
                configure_dream(self.vault, enabled=True, max_topics_per_day=1)
                model = ModelClient("http://127.0.0.1:11434/v1", "fake", timeout_seconds=1)
                schema_attempts = []
                queue_at_first_send = []

                def send(payload, _headers):
                    schema_attempts.append("response_format" in payload)
                    if len(schema_attempts) == 1:
                        queue_at_first_send.append(dream_queue_path(self.vault).read_bytes())
                        if disable:
                            configure_dream(self.vault, enabled=False)
                        if status:
                            raise HTTPError(model.endpoint, status, "Schema rejected", {}, None)
                    if len(schema_attempts) == 1 or (not disable and len(schema_attempts) == 2):
                        return {"choices": [{"message": {"content": "Invalid JSON"}}]}
                    return {"choices": [{"message": {"content": reply}}]}

                with patch.object(model, "_post_chat", side_effect=send):
                    result = run_auto_dream(self.vault, use_ai_router=False, client=model, auto_publish=True)
                self.assertEqual(dream_queue_path(self.vault).read_bytes(), queue_at_first_send[0])
                state = json.loads(dream_state_path(self.vault).read_text(encoding="utf-8"))
                if disable:
                    self.assertEqual(schema_attempts, [True])
                    self.assertEqual(result["failed"][0]["error_code"], ErrorCode.RESOURCE_GUARD_BLOCKED)
                    self.assertEqual(result["executed"], [])
                    self.assertEqual(result["budget"]["daily_used"], 0)
                    self.assertEqual(state["daily_counts"], {})
                    self.assertEqual(state["topic_cooldowns"], {})
                    self.assertEqual(state["recent_runs"][-1]["executed_count"], 0)
                    self.assertFalse(list(self.vault.runs_dir.glob("*/candidate.md")))
                    self.assertEqual(self.vault.git_head(), head)
                else:
                    self.assertEqual(schema_attempts, [True, False, False])
                    self.assertEqual(result["failed"], [])
                    self.assertEqual(len(result["executed"]), 1)
                    self.assertTrue(result["executed"][0]["auto_published"])
                    self.assertEqual(result["budget"]["daily_used"], 1)
                    self.assertEqual(list(state["daily_counts"].values()), [1])
                    self.assertNotEqual(self.vault.git_head(), head)

        for status, disable in ((422, True), (None, True), (400, False)):
            check_case(status, disable=disable)

    def test_auto_dream_cross_process_lease_releases_after_failed_synthesis(self) -> None:
        self._dream_cluster()
        child_code = """\
import json, sys
from pathlib import Path
from unittest.mock import patch
from knowledge_wiki.auto_dream import run_auto_dream
from knowledge_wiki.vault import load_vault
with patch('knowledge_wiki.auto_dream._ai_route_candidates', side_effect=AssertionError('router called')):
    print(json.dumps(run_auto_dream(load_vault(Path(sys.argv[1])), use_ai_router=True, force=True)))
"""

        def fail_after_competitor(*args, **kwargs):
            child = subprocess.run(
                [sys.executable, "-c", child_code, str(self.vault_path)],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual(json.loads(child.stdout)["skipped_reason"], "dream_in_progress")
            raise WikiError(ErrorCode.MODEL_FAILED, "Simulated synthesis failure.")

        with patch("knowledge_wiki.auto_dream.run_topic_synthesis", side_effect=fail_after_competitor) as synth:
            result = run_auto_dream(self.vault, use_ai_router=False)
            self.assertEqual(result["failed"][0]["error_code"], ErrorCode.MODEL_FAILED)
            self.assertEqual(result["budget"]["daily_used"], 0)
            synth.assert_called_once()
        with patch("knowledge_wiki.auto_dream.run_topic_synthesis", return_value={"status": "pending"}):
            result = run_auto_dream(self.vault, use_ai_router=False)
            self.assertEqual(len(result["executed"]), 1)
        state = json.loads(dream_state_path(self.vault).read_text(encoding="utf-8"))
        self.assertEqual(list(state["daily_counts"].values()), [1])
        self.assertEqual(len(state["topic_cooldowns"]), 1)

    def test_auto_dream_rechecks_configuration_after_model_before_writing(self) -> None:
        self._dream_cluster()
        head = self.vault.git_head()
        client = _FakeRuntimeClient([])

        def disable(*args, **kwargs):
            configure_dream(self.vault, enabled=False)
            return {"candidate_markdown": "Guard must prevent writing this.", "summary_markdown": ""}

        with patch.object(client, "chat", side_effect=disable) as chat:
            result = run_auto_dream(self.vault, use_ai_router=False, client=client)
            chat.assert_called_once()
        self.assertEqual(result["failed"][0]["error_code"], ErrorCode.RESOURCE_GUARD_BLOCKED)
        self.assertEqual(result["budget"]["daily_used"], 0)
        self.assertFalse(list(self.vault.runs_dir.glob("*/candidate.md")))
        self.assertFalse(list(self.vault.reviews_dir.glob("*")))
        self.assertEqual(self.vault.git_head(), head)

    def test_cli_model_provider_and_dream_config(self) -> None:
        cfg = configure_model_slot(
            self.vault,
            slot="llm_strong",
            provider="anthropic",
            model="claude-sonnet-4-5",
            api_key_env="ANTHROPIC_API_KEY",
        )
        self.assertEqual(cfg["config"]["provider"], "anthropic")
        self.assertEqual(cfg["config"]["endpoint"], "https://api.anthropic.com/v1")

        code, res = self._cli("dream", "config", "--backend", "pi", "--pi-model", "anthropic/claude-sonnet-4-5", "--max-per-run", "2")
        self.assertEqual(code, 0, res)
        self.assertEqual(res["data"]["runtime_backend"], "pi")
        self.assertEqual(res["data"]["pi_model"], "anthropic/claude-sonnet-4-5")
        self.assertEqual(res["data"]["max_topics_per_run"], 2)

        updated = configure_dream(self.vault, cooldown_hours=6)
        self.assertEqual(updated["cooldown_hours"], 6)


    def test_schema_fallback_rechecks_linked_topic_privacy_before_resending(self) -> None:
        linked_topic = "linked-private-canary-913"
        referring_topic = "public-chronology"

        def publish_topic(topic: str, source_id: str, related: str = "") -> dict:
            quote = f"Verified synthetic report for {source_id}."
            source = self._add_source(source_id, topic, quote + "\n")
            prep = prepare_ingest(self.vault, topic, [source_id], title=topic)
            run_dir = self.vault.runs_dir / prep["run_id"]
            candidate = run_dir / "candidate.md"
            candidate.write_text(
                f"---\ntitle: {topic}\nsummary: Synthetic chronology.\ntags: [chronology]\n---\n\n"
                f"Claim [S1].\n\n{related}\n\n## Sources\n\n"
                f'- [S1] `{source_id}` (`{source["version"]}`): "{quote}"\n',
                encoding="utf-8",
            )
            summary = run_dir / "summary.md"
            summary.write_text("Initial revision.\n", encoding="utf-8")
            seal_and_publish(self.vault, prep["run_id"], candidate, summary)
            return source

        linked = publish_topic(linked_topic, "referenced-source")
        publish_topic(referring_topic, "public-source", f"Related history [[wiki/{linked_topic}]]")
        metadata_path = (self.vault.root / linked["evidence_path"]).with_name("metadata.json")
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        head = self.vault.git_head()
        client = ModelClient("https://model.example.invalid/v1", "synthetic")

        def reject_schema_after_privacy_change(payload, _headers):
            if "response_format" not in payload:
                self.fail("The schema fallback resent a link after its target became local-only.")
            self.assertIn(linked_topic, json.dumps(payload))
            atomic_write_json(metadata_path, {**metadata, "privacy_scope": "local_only"})
            raise HTTPError(client.endpoint, 400, "Unknown schema", {}, io.BytesIO())

        with (
            patch.object(client, "_post_chat", side_effect=reject_schema_after_privacy_change) as wire,
            self.assertRaises(WikiError) as blocked,
        ):
            run_topic_synthesis(
                self.vault, referring_topic, ["public-source"], title=referring_topic, backend="api", client=client,
            )
        self.assertEqual(blocked.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        wire.assert_called_once()
        self.assertEqual(self.vault.git_head(), head)


if __name__ == "__main__":
    unittest.main()
