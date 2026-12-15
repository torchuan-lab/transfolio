"""Tests for `--human` CLI terminal rendering and default JSON backward compatibility."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from knowledge_wiki.asr import write_vault_asr_config
from knowledge_wiki.human_format import render_human_response
from knowledge_wiki.vault import init_vault, load_vault

PKG_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PKG_ROOT / "src"


def _run_cli(
    args: list[str],
    *,
    env_override: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR)
    env["NO_COLOR"] = "1"
    env.pop("TRANSFOLIO_VAULT", None)
    env.pop("KW_VAULT", None)
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [sys.executable, "-m", "knowledge_wiki", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


class TestHumanFormat(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        home = self.root / "home"
        home.mkdir()
        gitconfig = home / ".gitconfig"
        gitconfig.write_text("[user]\n\tname = Human Tester\n\temail = human@example.test\n", encoding="utf-8")
        self.env = {
            "HOME": str(home),
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        self.demo_vault = self.root / "demo-vault"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_human_flag_both_positions_and_core_commands(self) -> None:
        # 1. `demo --human`
        demo_proc = _run_cli(["demo", str(self.demo_vault), "--human"], env_override=self.env)
        self.assertEqual(demo_proc.returncode, 0, demo_proc.stderr)
        self.assertIn("TransFolio Demo Vault Ready", demo_proc.stdout)
        self.assertIn(str(self.demo_vault.resolve()), demo_proc.stdout)
        self.assertIn("Try Next", demo_proc.stdout)
        self.assertIn("1. ", demo_proc.stdout)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(demo_proc.stdout)

        # 2. Default JSON mode still emits standard JSON envelope (`ok`, `contract_version`, `command`, `data`)
        json_status = _run_cli(["--vault", str(self.demo_vault), "status"], env_override=self.env)
        self.assertEqual(json_status.returncode, 0, json_status.stderr)
        payload = json.loads(json_status.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["contract_version"], "1.0")
        self.assertEqual(payload["command"], "status")
        self.assertIn("data", payload)
        proposal_id = payload["data"]["pending_proposals"][0]["proposal_id"]

        # 3. `--human` works in BOTH positions (`--human status` and `status --human`)
        status_before = _run_cli(["--vault", str(self.demo_vault), "--human", "status"], env_override=self.env)
        status_after = _run_cli(["--vault", str(self.demo_vault), "status", "--human"], env_override=self.env)
        self.assertEqual(status_before.returncode, 0, status_before.stderr)
        self.assertEqual(status_after.returncode, 0, status_after.stderr)
        self.assertEqual(status_before.stdout, status_after.stdout)
        self.assertIn("TransFolio Vault Status", status_after.stdout)
        self.assertIn("Published Topics (1)", status_after.stdout)
        self.assertIn("Pending Proposals (1)", status_after.stdout)
        self.assertIn(proposal_id, status_after.stdout)

        # 4. `doctor --human`
        doc_proc = _run_cli(["doctor", "--human"], env_override=self.env)
        self.assertEqual(doc_proc.returncode, 0, doc_proc.stderr)
        self.assertIn("TransFolio Environment Doctor", doc_proc.stdout)
        self.assertIn("Python:", doc_proc.stdout)
        self.assertIn("Git:", doc_proc.stdout)
        self.assertIn("Managed Dependencies", doc_proc.stdout)
        self.assertIn("MCP Clients", doc_proc.stdout)

        # 5. `topics --human`
        topics_proc = _run_cli(["--vault", str(self.demo_vault), "topics", "--human"], env_override=self.env)
        self.assertEqual(topics_proc.returncode, 0, topics_proc.stderr)
        self.assertIn("Published Topics (1)", topics_proc.stdout)
        self.assertIn("local-inference", topics_proc.stdout)
        self.assertIn("Local Inference Quantization", topics_proc.stdout)

        # 6. `sources --human`
        sources_proc = _run_cli(["--vault", str(self.demo_vault), "sources", "--human"], env_override=self.env)
        self.assertEqual(sources_proc.returncode, 0, sources_proc.stderr)
        self.assertIn("Registered Sources (3)", sources_proc.stdout)
        self.assertIn("demo-quantization-paper", sources_proc.stdout)

        # 7. `show --human` renders actual unescaped Markdown body (not raw JSON)
        show_proc = _run_cli(["--vault", str(self.demo_vault), "show", "local-inference", "--human"], env_override=self.env)
        self.assertEqual(show_proc.returncode, 0, show_proc.stderr)
        self.assertIn("# Local Inference Quantization", show_proc.stdout)
        self.assertIn("Quantization retained 98.4 percent of accuracy at batch size 32.", show_proc.stdout)
        self.assertIn("## Sources", show_proc.stdout)
        self.assertNotIn("\\n## Sources", show_proc.stdout)

        # 8. `search --human`
        search_proc = _run_cli(["--vault", str(self.demo_vault), "search", "quantization", "--human"], env_override=self.env)
        self.assertEqual(search_proc.returncode, 0, search_proc.stderr)
        self.assertIn("Search Results (1)", search_proc.stdout)
        self.assertIn("local-inference", search_proc.stdout)
        self.assertIn("L", search_proc.stdout)

        # 9. `proposals --human`
        props_proc = _run_cli(["--vault", str(self.demo_vault), "proposals", "--human"], env_override=self.env)
        self.assertEqual(props_proc.returncode, 0, props_proc.stderr)
        self.assertIn("Proposals (1, status=pending)", props_proc.stdout)
        self.assertIn(proposal_id, props_proc.stdout)

        # 10. `review --human`
        rev_proc = _run_cli(["--vault", str(self.demo_vault), "review", proposal_id, "--human"], env_override=self.env)
        self.assertEqual(rev_proc.returncode, 0, rev_proc.stderr)
        self.assertIn("Review Card:", rev_proc.stdout)
        self.assertIn("Verified Citations Preview", rev_proc.stdout)
        self.assertIn("Approve & Publish:", rev_proc.stdout)
        resolved_demo = str(self.demo_vault.resolve())
        self.assertIn(shlex.join(["folio", "--vault", resolved_demo, "publish", proposal_id]), rev_proc.stdout)
        self.assertIn(shlex.join(["folio", "--vault", resolved_demo, "reject", proposal_id]), rev_proc.stdout)

        # 11. `asr status --human`
        asr_proc = _run_cli(["--vault", str(self.demo_vault), "asr", "status", "--human"], env_override=self.env)
        self.assertEqual(asr_proc.returncode, 0, asr_proc.stderr)
        self.assertIn("ASR ", asr_proc.stdout)
        self.assertIn("Endpoint:", asr_proc.stdout)

        # 12. `mcp --print-config cursor --human` prints raw paste-ready snippet directly
        mcp_proc = _run_cli(["mcp", "--print-config", "cursor", "--human"], env_override=self.env)
        self.assertEqual(mcp_proc.returncode, 0, mcp_proc.stderr)
        self.assertIn("MCP Config (cursor)", mcp_proc.stdout)
        self.assertIn('"mcpServers": {', mcp_proc.stdout)
        self.assertNotIn('\\"mcpServers\\"', mcp_proc.stdout)

    def test_human_error_preserves_exit_code_and_prints_repair_hints(self) -> None:
        empty_dir = self.root / "not-a-vault"
        empty_dir.mkdir()
        proc = _run_cli(["--vault", str(empty_dir), "status", "--human"], env_override=self.env)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout.strip(), "")
        self.assertIn("Error [VAULT_NOT_INITIALIZED]", proc.stderr)
        self.assertIn("Resolution Order:", proc.stderr)
        self.assertIn("folio init", proc.stderr)

    def test_human_doctor_asr_setup_and_feed_schedule_print_config(self) -> None:
        vault_dir = self.root / "batch3-vault"
        old_env = dict(os.environ)
        try:
            os.environ.update(self.env)
            init_vault(vault_dir, attachments_dir=self.root / "batch3-attachments")
            vault = load_vault(vault_dir)

            # 1. `doctor --human` with remote ASR configured (unset env)
            write_vault_asr_config(
                vault,
                {
                    "backend": "openai-compatible",
                    "engine": "openai-compatible",
                    "endpoint": "https://api.example.invalid/v1/audio/transcriptions",
                    "model": "whisper-1",
                    "api_key_env": "DEMO_ASR_TOKEN",
                    "managed_local": False,
                },
            )
            doc_remote = _run_cli(["--vault", str(vault_dir), "doctor", "--human"], env_override=self.env)
            self.assertEqual(doc_remote.returncode, 0, doc_remote.stderr)
            self.assertIn("CONFIGURED", doc_remote.stdout)
            self.assertIn("api.example.invalid", doc_remote.stdout)
            self.assertIn("api_key_env=DEMO_ASR_TOKEN [UNSET]", doc_remote.stdout)

            # 2. `doctor --human` with local ASR configured (offline loopback)
            write_vault_asr_config(
                vault,
                {
                    "backend": "openai-compatible",
                    "engine": "whisper",
                    "endpoint": "http://127.0.0.1:19876/v1/audio/transcriptions",
                    "model": "whisper-large-v3-turbo",
                    "api_key_env": None,
                    "managed_local": True,
                },
            )
            doc_local = _run_cli(["--vault", str(vault_dir), "doctor", "--human"], env_override=self.env)
            self.assertEqual(doc_local.returncode, 0, doc_local.stderr)
            self.assertIn("OFFLINE", doc_local.stdout)
            self.assertIn("whisper @ http://127.0.0.1:19876", doc_local.stdout)

            # 3. `asr-setup` human rendering includes download_hints
            asr_setup_rendered = render_human_response(
                "asr-setup",
                {
                    "engine": "qwen3-asr",
                    "model": "mlx-community/Qwen3-ASR-1.7B-8bit",
                    "endpoint": "http://127.0.0.1:8000/v1/audio/transcriptions",
                    "platform_note": "Apple Silicon MLX",
                    "asr_venv": "/tmp/.venv-asr",
                    "vault_configured": True,
                    "download_hints": {
                        "estimated_download_size": "~2.0 GB",
                        "cache_dir": "/tmp/hf-cache",
                        "hf_endpoint": "https://huggingface.co",
                        "mirror_hint": 'Set HF_ENDPOINT="https://hf-mirror.com"',
                    },
                    "next_command": "folio asr start",
                },
            )
            self.assertIn("TransFolio Local ASR Setup", asr_setup_rendered)
            self.assertIn("Model Download Hints", asr_setup_rendered)
            self.assertIn("~2.0 GB", asr_setup_rendered)
            self.assertIn("hf-mirror.com", asr_setup_rendered)
            self.assertIn("folio asr start", asr_setup_rendered)

            # 4. `feed schedule print-config systemd --human` and `cron --human`
            sys_proc = _run_cli(
                [
                    "--vault",
                    str(vault_dir),
                    "feed",
                    "schedule",
                    "print-config",
                    "systemd",
                    "--at",
                    "00:30",
                    "--human",
                ],
                env_override=self.env,
            )
            self.assertEqual(sys_proc.returncode, 0, sys_proc.stderr)
            self.assertIn("Feed Schedule Config (systemd)", sys_proc.stdout)
            self.assertIn("[Service]", sys_proc.stdout)
            self.assertIn("OnCalendar=*-*-* 00:30:00", sys_proc.stdout)
            self.assertNotIn("\\n[Service]", sys_proc.stdout)

            cron_proc = _run_cli(
                [
                    "--vault",
                    str(vault_dir),
                    "feed",
                    "schedule",
                    "print-config",
                    "cron",
                    "--every",
                    "6h",
                    "--human",
                ],
                env_override=self.env,
            )
            self.assertEqual(cron_proc.returncode, 0, cron_proc.stderr)
            self.assertIn("Feed Schedule Config (cron)", cron_proc.stdout)
            self.assertIn("0 */6 * * *", cron_proc.stdout)
            self.assertIn("PYTHONUTF8=1", cron_proc.stdout)
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_review_human_next_actions_work_from_outside_vault(self) -> None:
        demo_proc = _run_cli(["demo", str(self.demo_vault)], env_override=self.env)
        self.assertEqual(demo_proc.returncode, 0, demo_proc.stderr)
        demo_data = json.loads(demo_proc.stdout)["data"]
        proposal_id = demo_data["pending_dream_proposal"]["proposal_id"]

        outside_dir = self.root / "outside-cwd"
        outside_dir.mkdir()
        rev_proc = _run_cli(
            ["--vault", str(self.demo_vault), "review", proposal_id, "--human"],
            env_override=self.env,
            cwd=outside_dir,
        )
        self.assertEqual(rev_proc.returncode, 0, rev_proc.stderr)

        pub_line = next(
            (line.split("Approve & Publish:", 1)[1].strip() for line in rev_proc.stdout.splitlines() if "Approve & Publish:" in line),
            None,
        )
        rej_line = next(
            (line.split("Reject:", 1)[1].strip() for line in rev_proc.stdout.splitlines() if "Reject:" in line),
            None,
        )
        self.assertIsNotNone(pub_line)
        self.assertIsNotNone(rej_line)
        assert pub_line is not None and rej_line is not None

        resolved_demo = str(self.demo_vault.resolve())
        pub_tokens = shlex.split(pub_line)
        rej_tokens = shlex.split(rej_line)
        self.assertEqual(pub_tokens[0], "folio")
        self.assertIn("--vault", pub_tokens)
        self.assertIn(resolved_demo, pub_tokens)
        self.assertEqual(rej_tokens[0], "folio")
        self.assertIn("--vault", rej_tokens)
        self.assertIn(resolved_demo, rej_tokens)

        # Execute the printed Approve & Publish command from outside the Vault.
        pub_exec = _run_cli(pub_tokens[1:], env_override=self.env, cwd=outside_dir)
        self.assertEqual(pub_exec.returncode, 0, pub_exec.stderr)
        pub_payload = json.loads(pub_exec.stdout)
        self.assertTrue(pub_payload["ok"])
        self.assertEqual(pub_payload["command"], "publish")

    def test_human_update_rendering(self) -> None:
        # 1. Git updated payload
        git_updated = render_human_response(
            "update",
            {
                "install_method": "git",
                "status": "updated",
                "updated": True,
                "check_only": False,
                "branch": "main",
                "remote": "origin",
                "remote_branch": "main",
                "previous_version": "0.1.0",
                "new_version": "0.2.0",
                "previous_commit": "1111111aaaaaaa",
                "new_commit": "2222222bbbbbbb",
                "applied_commits": [
                    {"sha": "2222222", "subject": "feat(cli): add update command"},
                ],
                "deps_sync": {"status": "synced", "reason": "pyproject.toml changed"},
                "shims_refresh": {
                    "refreshed": ["/tmp/bin/folio"],
                    "preserved": [],
                    "absent": [],
                    "removed": ["/tmp/bin/wiki", "/tmp/bin/transfolio"],
                },
                "skills_refresh": {
                    "refreshed_dirs": ["/tmp/.codex/skills"],
                    "linked": ["/tmp/.codex/skills/knowledge-wiki-capture"],
                    "skipped": [],
                },
                "note": "User Vaults, notes, attachments, and .venv-asr were not modified.",
            },
        )
        self.assertIn("TransFolio Update", git_updated)
        self.assertIn("UPDATED", git_updated)
        self.assertIn("0.1.0 -> 0.2.0", git_updated)
        self.assertIn("1111111 -> 2222222", git_updated)
        self.assertIn("Applied Commits (1)", git_updated)
        self.assertIn("feat(cli): add update command", git_updated)
        self.assertIn("Environment Sync", git_updated)
        self.assertIn("1 refreshed", git_updated)
        self.assertIn("2 removed", git_updated)
        self.assertIn("/tmp/bin/wiki", git_updated)
        self.assertIn("/tmp/bin/transfolio", git_updated)
        self.assertEqual(git_updated.count("folio mcp --print-config <client>"), 1)
        self.assertIn("User Vaults", git_updated)

        git_up_to_date = render_human_response(
            "update",
            {
                "install_method": "git",
                "status": "up_to_date",
                "shims_refresh": {"refreshed": ["/tmp/bin/folio"], "removed": []},
            },
        )
        self.assertNotIn("folio mcp --print-config <client>", git_up_to_date)

        # 2. Git check update_available with dirty warning and incoming commits
        git_check = render_human_response(
            "update",
            {
                "install_method": "git",
                "status": "update_available",
                "updated": False,
                "check_only": True,
                "update_available": True,
                "dirty": True,
                "dirty_count": 2,
                "branch": "main",
                "remote": "origin",
                "remote_branch": "main",
                "current_version": "0.1.0",
                "current_commit": "1111111aaaaaaa",
                "remote_commit": "3333333ccccccc",
                "ahead_count": 0,
                "behind_count": 2,
                "incoming_commits": [
                    {"sha": "3333333", "subject": "fix(seal): tighten check"},
                    {"sha": "2222222", "subject": "docs: update README"},
                ],
            },
        )
        self.assertIn("TransFolio Update Check", git_check)
        self.assertIn("UPDATE AVAILABLE", git_check)
        self.assertIn("2 uncommitted change(s)", git_check)
        self.assertIn("Incoming Commits (2)", git_check)
        self.assertIn("fix(seal): tighten check", git_check)
        self.assertIn("Run: folio update --human", git_check)

        # 3. Package install up_to_date and updated
        pkg_up_to_date = render_human_response(
            "update",
            {
                "install_method": "pipx",
                "status": "up_to_date",
                "updated": False,
                "check_only": False,
                "current_version": "0.2.0",
                "latest_version": "0.2.0",
                "upgrade_command": "pipx upgrade transfolio",
                "note": "User Vaults, notes, attachments, and .venv-asr were not modified.",
            },
        )
        self.assertIn("UP TO DATE", pkg_up_to_date)
        self.assertIn("pipx", pkg_up_to_date)
        self.assertIn("0.2.0 (latest: 0.2.0)", pkg_up_to_date)

        pkg_updated = render_human_response(
            "update",
            {
                "install_method": "uv_tool",
                "status": "updated",
                "updated": True,
                "check_only": False,
                "previous_version": "0.1.0",
                "new_version": "0.2.0",
                "upgrade_command": "uv tool upgrade transfolio",
            },
        )
        self.assertIn("UPDATED", pkg_updated)
        self.assertIn("uv_tool", pkg_updated)
        self.assertIn("0.1.0 -> 0.2.0", pkg_updated)

    def test_version_flag_and_refined_human_formatters(self) -> None:
        from knowledge_wiki import __version__

        for flag in ("--version", "-V"):
            proc = _run_cli([flag], env_override=self.env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), f"folio {__version__}")

        # `evidence --human` prints numbered lines once without duplicating raw `content`.
        ev_rendered = render_human_response(
            "evidence",
            {
                "source_id": "demo-paper",
                "version": "abc123",
                "title": "Demo Paper",
                "evidence_path": "sources/demo-paper/abc123/evidence.md",
                "start_line": 1,
                "end_line": 2,
                "total_lines": 10,
                "has_more": True,
                "next_start_line": 3,
                "content": "Unique body line",
                "numbered_content": "1: Unique body line\n2: Second line",
            },
        )
        self.assertEqual(ev_rendered.count("Unique body line"), 1)
        self.assertIn("Lines 1-2 of 10", ev_rendered)
        self.assertIn("--start-line 3", ev_rendered)

        # `feed-add --human` renders compact recent items without raw abstract JSON blobs.
        feed_rendered = render_human_response(
            "feed-add",
            {
                "created": True,
                "subscription": {
                    "sub_id": "sub-topic-q",
                    "kind": "research_topic",
                    "name": "quantization",
                    "mode": "notify",
                    "target": "topic:quantization",
                    "categories": ["cs.LG"],
                },
                "recent_items": [
                    {
                        "published": "2026-12-15",
                        "title": "Fast 4-bit KV Cache",
                        "source_id": "arxiv-2612.00001",
                        "abstract": "VERY_LONG_ABSTRACT_SHOULD_NOT_FLOOD_HUMAN_TERMINAL",
                    }
                ],
                "show_group_suggestions": [
                    {
                        "sub_id": "sub-peer",
                        "name": "Peer Show",
                        "canonical_show_group": "grp-1",
                    }
                ],
            },
        )
        self.assertIn("Subscription Added: quantization (sub-topic-q)", feed_rendered)
        self.assertIn("Fast 4-bit KV Cache (arxiv-2612.00001)", feed_rendered)
        self.assertNotIn("VERY_LONG_ABSTRACT_SHOULD_NOT_FLOOD_HUMAN_TERMINAL", feed_rendered)
        self.assertIn("Possible show associations", feed_rendered)

        # `status --human` renders missing kind as `?` rather than `None`.
        status_rendered = render_human_response(
            "status",
            {
                "vault_path": "/tmp/v",
                "git_head": "abcdef123456",
                "sources_count": 1,
                "topics_count": 0,
                "pending_proposals_count": 0,
                "subscriptions_count": 0,
                "sources": [
                    {
                        "source_id": "web-partial",
                        "kind": None,
                        "current_version": None,
                        "status": "partial_extract_article",
                    }
                ],
            },
        )
        self.assertIn("[? | - | partial_extract_article]", status_rendered)
        self.assertNotIn("[None |", status_rendered)


if __name__ == "__main__":
    unittest.main()
