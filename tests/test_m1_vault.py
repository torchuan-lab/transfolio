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
from knowledge_wiki.vault import init_vault, load_vault, run_git

SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def _run_cli(args: list[str], *, env_override: dict[str, str] | None = None) -> tuple[int, dict]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR)
    if env_override:
        env.update(env_override)
    proc = subprocess.run(
        [sys.executable, "-m", "knowledge_wiki", *args],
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


if __name__ == "__main__":
    unittest.main()
