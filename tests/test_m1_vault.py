"""M1 tests for vault initialization, Git isolation, and error contracts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.vault import (
    check_formal_tree_clean,
    init_vault,
    load_vault,
    resolve_vault_path,
    run_git,
)

SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def _run_cli(
    args: list[str],
    *,
    env_override: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[int, dict]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR)
    env.pop("TRANSFOLIO_VAULT", None)
    env.pop("KW_VAULT", None)
    if env_override:
        env.update(env_override)
    proc = subprocess.run(
        [sys.executable, "-m", "knowledge_wiki", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout)


class TestVaultInit(unittest.TestCase):
    def _configure_git_env(self, home_dir: Path) -> dict[str, str]:
        home_dir.mkdir(parents=True, exist_ok=True)
        gitconfig = home_dir / ".gitconfig"
        gitconfig.write_text("[user]\n\tname = Test Researcher\n\temail = test@example.com\n", encoding="utf-8")
        return {
            "HOME": str(home_dir),
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
        }

    def test_init_creates_clean_git_vault_and_attachments_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = self._configure_git_env(tmp_path / "home")
            (tmp_path / "home").mkdir(exist_ok=True)
            vault_dir = tmp_path / "my-vault"
            attach_dir = tmp_path / "my-attachments"

            code, payload = _run_cli(
                ["init", str(vault_dir), "--attachments", str(attach_dir)],
                env_override=env,
            )
            self.assertEqual(code, 0)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["command"], "init")
            self.assertEqual(payload["contract_version"], "1.0")
            self.assertTrue((vault_dir / "wiki" / "_index.md").is_file())
            self.assertTrue((vault_dir / ".knowledge-wiki" / "config.json").is_file())
            self.assertTrue(attach_dir.is_dir())

            # Verify uncommitted non-formal files are ignored by Git.
            (vault_dir / "sources" / "sample.md").write_text("raw", encoding="utf-8")
            (vault_dir / "library" / "digest.md").write_text("digest", encoding="utf-8")
            status = run_git(vault_dir, ["status", "--porcelain"]).stdout.strip()
            self.assertEqual(status, "")

            # Re-initializing the same vault fails explicitly rather than overwriting.
            code2, payload2 = _run_cli(["init", str(vault_dir)], env_override=env)
            self.assertEqual(code2, 2)
            self.assertFalse(payload2["ok"])
            self.assertEqual(payload2["error_code"], ErrorCode.VAULT_ALREADY_INITIALIZED)

    def test_init_rejects_missing_git_author(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            empty_home = tmp_path / "empty-home"
            empty_home.mkdir()
            empty_cfg = empty_home / ".gitconfig"
            empty_cfg.write_text("", encoding="utf-8")
            env = {
                "HOME": str(empty_home),
                "GIT_CONFIG_GLOBAL": str(empty_cfg),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "",
                "GIT_AUTHOR_EMAIL": "",
                "GIT_COMMITTER_NAME": "",
                "GIT_COMMITTER_EMAIL": "",
            }
            code, payload = _run_cli(["init", str(tmp_path / "vault")], env_override=env)
            self.assertEqual(code, 2)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error_code"], ErrorCode.GIT_AUTHOR_MISSING)
            self.assertIn("missing_keys", payload["repair_hints"])

    def test_init_refuses_non_empty_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "existing"
            target.mkdir()
            (target / "important.md").write_text("do not touch", encoding="utf-8")
            with self.assertRaises(WikiError) as ctx:
                init_vault(target)
            self.assertEqual(ctx.exception.error_code, ErrorCode.INVALID_INPUT)

    def test_load_uninitialized_vault_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(WikiError) as ctx:
                load_vault(Path(tmp))
            self.assertEqual(ctx.exception.error_code, ErrorCode.VAULT_NOT_INITIALIZED)
            hints = ctx.exception.repair_hints
            self.assertIn("command", hints)
            self.assertIn("resolution_order", hints)
            self.assertIn("hint", hints)

    def test_resolve_vault_path_walks_up_from_nested_subdirectories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = self._configure_git_env(tmp_path / "home")
            vault_dir = tmp_path / "nested-vault"
            code, _ = _run_cli(["init", str(vault_dir)], env_override=env)
            self.assertEqual(code, 0)

            wiki_sub = vault_dir / "wiki"
            deep_src_sub = vault_dir / "sources" / "demo-paper" / "v1"
            deep_src_sub.mkdir(parents=True, exist_ok=True)

            old_transfolio = os.environ.pop("TRANSFOLIO_VAULT", None)
            old_kw = os.environ.pop("KW_VAULT", None)
            try:
                self.assertEqual(resolve_vault_path(cwd=vault_dir), vault_dir.resolve())
                self.assertEqual(resolve_vault_path(cwd=wiki_sub), vault_dir.resolve())
                self.assertEqual(resolve_vault_path(cwd=deep_src_sub), vault_dir.resolve())
            finally:
                if old_transfolio is not None:
                    os.environ["TRANSFOLIO_VAULT"] = old_transfolio
                if old_kw is not None:
                    os.environ["KW_VAULT"] = old_kw

            # CLI `topics` works when cwd is `vault/wiki/` without --vault or env vars.
            code_topics, payload_topics = _run_cli(["topics"], env_override=env, cwd=wiki_sub)
            self.assertEqual(code_topics, 0)
            self.assertTrue(payload_topics["ok"])
            self.assertEqual(payload_topics["data"]["count"], 0)

    def test_init_creates_gitignored_start_here_and_dirty_formal_tree_hints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = self._configure_git_env(tmp_path / "home")
            vault_dir = tmp_path / "guided-vault"

            code, payload = _run_cli(["init", str(vault_dir)], env_override=env)
            self.assertEqual(code, 0)
            self.assertEqual(payload["data"]["start_here_path"], "START_HERE.md")

            start_here = vault_dir / "START_HERE.md"
            self.assertTrue(start_here.is_file())
            content = start_here.read_text(encoding="utf-8")
            self.assertIn("[[wiki/_index", content)
            self.assertIn("wiki/", content)

            # Editing START_HERE.md must leave git status completely clean.
            start_here.write_text(content + "\nCustom user note.\n", encoding="utf-8")
            status = run_git(vault_dir, ["status", "--porcelain"]).stdout.strip()
            self.assertEqual(status, "")

            # Dirtying wiki/ raises GIT_DIRTY_CONFLICT with actionable repair_hints.
            vault = load_vault(vault_dir)
            (vault_dir / "wiki" / "_index.md").write_text("accidental obsidian edit\n", encoding="utf-8")
            with self.assertRaises(WikiError) as ctx:
                check_formal_tree_clean(vault)
            self.assertEqual(ctx.exception.error_code, ErrorCode.GIT_DIRTY_CONFLICT)
            hints = ctx.exception.repair_hints
            self.assertIn("changes", hints)
            self.assertIn("action", hints)
            self.assertIn("example_commands", hints)
            self.assertTrue(any("git diff" in c or "diff -- wiki" in c for c in hints["example_commands"]))
            self.assertTrue(any("checkout -- wiki" in c for c in hints["example_commands"]))


if __name__ == "__main__":
    unittest.main()
