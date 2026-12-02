"""Tests for interactive installer, environment doctor, KW_VAULT resolution, and clean uninstall."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.installer import (
    install_skills_to_dirs,
    install_wiki_shim,
    run_doctor,
    run_interactive_setup,
    uninstall_knowledge_wiki,
)

PKG_ROOT = Path(__file__).resolve().parents[1]


class TestInstaller(unittest.TestCase):
    def _git_env(self, home: Path) -> dict[str, str]:
        home.mkdir(parents=True, exist_ok=True)
        cfg = home / ".gitconfig"
        cfg.write_text("[user]\n\tname = Installer Tester\n\temail = tester@example.test\n", encoding="utf-8")
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["GIT_CONFIG_GLOBAL"] = str(cfg)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env.pop("KW_VAULT", None)
        return env

    def test_interactive_setup_shim_skills_vault_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            (fake_home / ".codex" / "skills").mkdir(parents=True)
            (fake_home / ".claude" / "skills").mkdir(parents=True)
            bin_dir = fake_home / ".local" / "bin"
            vault_dir = root / "my-research-wiki"
            attach_dir = root / "my-attachments"

            # Simulated interactive answers:
            # 1) install wiki shim -> y
            # 2) choose agent indices -> 2,3 (Codex, Claude Code)
            # 3) init vault -> y
            # 4) vault path -> vault_dir
            # 5) attachments path -> attach_dir
            # 6) open in obsidian (if detected) -> n
            answers = iter(["y", "2,3", "y", str(vault_dir), str(attach_dir), "n"])
            logs: list[str] = []

            old_env = dict(os.environ)
            try:
                os.environ.update(self._git_env(fake_home))
                result = run_interactive_setup(
                    home_dir=fake_home,
                    bin_dir=bin_dir,
                    assume_yes=False,
                    open_obsidian=False,
                    configure_mcp=False,
                    input_fn=lambda _prompt: next(answers, ""),
                    print_fn=logs.append,
                )
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            shim = bin_dir / "wiki"
            self.assertTrue(result["shim"]["installed"])
            self.assertTrue(shim.is_file())
            self.assertEqual(len(result["skills"]["linked"]), 6)  # 3 skills x 2 agents
            self.assertTrue((fake_home / ".codex" / "skills" / "knowledge-wiki-llm-wiki").is_symlink())
            self.assertTrue((fake_home / ".claude" / "skills" / "knowledge-wiki-capture").is_symlink())
            self.assertTrue((vault_dir / ".knowledge-wiki" / "config.json").is_file())

            # Execute installed `wiki` shim directly using KW_VAULT env var (no PYTHONPATH needed!).
            run_env = self._git_env(fake_home)
            run_env.pop("PYTHONPATH", None)
            run_env["KW_VAULT"] = str(vault_dir)
            proc = subprocess.run([str(shim), "topics"], capture_output=True, text=True, env=run_env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["data"]["count"], 0)

            # Re-running setup on existing vault preserves it without overwriting.
            result2 = run_interactive_setup(
                home_dir=fake_home,
                bin_dir=bin_dir,
                vault_path=vault_dir,
                attachments_dir=attach_dir,
                assume_yes=True,
                open_obsidian=False,
                configure_mcp=False,
                print_fn=lambda _msg: None,
            )
            self.assertTrue(result2["vault"]["already_initialized"])

            # Uninstall removes managed shim & symlinks while leaving Vault untouched.
            uninst = uninstall_knowledge_wiki(home_dir=fake_home, bin_dir=bin_dir)
            self.assertEqual(uninst["removed_shim"], str(shim.resolve()))
            self.assertEqual(len(uninst["removed_skills"]), 6)
            self.assertFalse(shim.exists())
            self.assertTrue((vault_dir / "wiki" / "_index.md").is_file())

    def test_refuses_to_overwrite_non_managed_shim_or_existing_user_skill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            foreign_wiki = bin_dir / "wiki"
            foreign_wiki.write_text("#!/bin/sh\necho foreign\n", encoding="utf-8")

            with self.assertRaises(WikiError) as ctx:
                install_wiki_shim(bin_dir=bin_dir)
            self.assertEqual(ctx.exception.error_code, ErrorCode.INVALID_INPUT)

            # Pre-existing user skill directory must be skipped, never deleted or overwritten.
            skills_dir = root / "agent-skills"
            existing_dir = skills_dir / "knowledge-wiki-llm-wiki"
            existing_dir.mkdir(parents=True)
            (existing_dir / "SKILL.md").write_text("user custom skill", encoding="utf-8")

            res = install_skills_to_dirs([skills_dir])
            self.assertEqual(len(res["skipped"]), 1)
            self.assertEqual(res["skipped"][0]["path"], str(existing_dir.resolve()))
            self.assertEqual((existing_dir / "SKILL.md").read_text(encoding="utf-8"), "user custom skill")

            # Uninstall also preserves foreign shim.
            uninst = uninstall_knowledge_wiki(home_dir=root, bin_dir=bin_dir)
            self.assertIsNone(uninst["removed_shim"])
            self.assertEqual(uninst["preserved_shim"], str(foreign_wiki.resolve()))
            self.assertTrue(foreign_wiki.is_file())

    def test_install_sh_non_interactive_and_uninstall_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            env = self._git_env(fake_home)
            env["KW_NO_VENV"] = "1"
            (fake_home / ".agents" / "skills").mkdir(parents=True)
            bin_dir = fake_home / ".local" / "bin"
            vault_dir = root / "trial-vault"

            install_script = PKG_ROOT / "install.sh"
            proc = subprocess.run(
                [
                    str(install_script),
                    "--yes",
                    "--json",
                    "--bin-dir",
                    str(bin_dir),
                    "--target-vault",
                    str(vault_dir),
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue((bin_dir / "wiki").is_file())
            self.assertTrue((vault_dir / ".knowledge-wiki" / "config.json").is_file())

            # Doctor check via installed binary
            doc_proc = subprocess.run(
                [str(bin_dir / "wiki"), "doctor", "--bin-dir", str(bin_dir)],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(doc_proc.returncode, 0, doc_proc.stderr)
            doc_data = json.loads(doc_proc.stdout)["data"]
            self.assertTrue(doc_data["wiki_command_installed"])

            # Clean uninstall via install.sh --uninstall --json
            u_proc = subprocess.run(
                [str(install_script), "--uninstall", "--json", "--bin-dir", str(bin_dir)],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(u_proc.returncode, 0, u_proc.stderr)
            u_data = json.loads(u_proc.stdout)["data"]
            self.assertEqual(u_data["removed_shim"], str((bin_dir / "wiki").resolve()))
            self.assertFalse((bin_dir / "wiki").exists())
            self.assertTrue((vault_dir / "wiki" / "_index.md").is_file())

    def test_doctor_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "empty-home"
            fake_home.mkdir()
            report = run_doctor(home_dir=fake_home, bin_dir=fake_home / ".local" / "bin")
            self.assertTrue(report["python_ok"])
            self.assertFalse((fake_home / ".local").exists())

    def test_default_vault_path_creates_cwd_vault_and_attachments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            work_dir = root / "workspace"
            work_dir.mkdir()
            env = self._git_env(fake_home)
            bin_dir = fake_home / ".local" / "bin"
            old_env = dict(os.environ)
            try:
                os.environ.update(env)
                logs: list[str] = []
                res = run_interactive_setup(
                    home_dir=fake_home,
                    cwd=work_dir,
                    bin_dir=bin_dir,
                    assume_yes=True,
                    open_obsidian=False,
                    configure_mcp=False,
                    print_fn=logs.append,
                )
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            expected_vault = (work_dir / "vault").resolve()
            expected_attach = (work_dir / "attachments").resolve()
            self.assertEqual(res["vault"]["vault_path"], str(expected_vault))
            self.assertEqual(res["vault"]["attachments_dir"], str(expected_attach))
            self.assertTrue((expected_vault / ".knowledge-wiki" / "config.json").is_file())
            self.assertTrue(expected_attach.is_dir())
            self.assertFalse(res["vault"]["registered_in_obsidian"])
            self.assertFalse(res["vault"]["opened_obsidian"])

            # Verify running `wiki topics` from work_dir auto-resolves ./vault without --vault or KW_VAULT.
            run_env = self._git_env(fake_home)
            run_env.pop("PYTHONPATH", None)
            proc = subprocess.run(
                [str(bin_dir / "wiki"), "topics"],
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                env=run_env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["data"]["count"], 0)

            # Verify `wiki init` with no arguments creates ./vault inside an empty directory.
            work_dir2 = root / "workspace2"
            work_dir2.mkdir()
            proc_init = subprocess.run(
                [str(bin_dir / "wiki"), "init"],
                cwd=str(work_dir2),
                capture_output=True,
                text=True,
                env=run_env,
                timeout=30,
            )
            self.assertEqual(proc_init.returncode, 0, proc_init.stderr)
            self.assertTrue((work_dir2 / "vault" / ".knowledge-wiki" / "config.json").is_file())


if __name__ == "__main__":
    unittest.main()
