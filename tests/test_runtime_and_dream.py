"""Tests for multi-provider ModelClient, pi 1.10.0 Runtime, verify-repair loops, and Auto-Dreaming."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from knowledge_wiki.auto_digest import PiDigestRunner, resolve_digest_runner
from knowledge_wiki.auto_dream import (
    configure_dream,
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
    parse_pi_json_stream,
    run_dream_synthesis,
    run_topic_synthesis,
)
from knowledge_wiki.vault import init_vault, load_vault


class _FakeRuntimeClient:
    """Deterministic fake client implementing the ModelClient `.chat()` protocol."""

    def __init__(self, responses: list[dict], *, model: str = "fake-strong", provider: str = "anthropic"):
        self._responses = list(responses)
        self.calls: list[list[dict]] = []
        self.endpoint = "https://api.anthropic.com/v1"
        self.model = model
        self.provider = provider
        self.slot = "llm_strong"
        self.api_key_env = None
        self.disable_thinking = False

    def chat(self, messages, **_kwargs):
        self.calls.append(list(messages))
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
            self.vault, "jepa-world-models", ["src-jepa-1"], title="JEPA World Models", client=client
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
            self.vault, "jepa-world-models", add_source_ids=["src-jepa-2"], client=dream_client
        )
        self.assertTrue(dream_res["auto_published"])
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


if __name__ == "__main__":
    unittest.main()
