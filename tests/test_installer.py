"""Tests for interactive installer, environment doctor, KW_VAULT resolution, and clean uninstall."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

from knowledge_wiki.asr import write_vault_asr_config
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.installer import (
    install_skills_to_dirs,
    install_wiki_shim,
    run_doctor,
    run_interactive_setup,
    uninstall_knowledge_wiki,
)
from knowledge_wiki.vault import init_vault, load_vault

PKG_ROOT = Path(__file__).resolve().parents[1]
SEARCH_SKILL_NAME = "knowledge-wiki-search-capture-digest"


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
            self.assertEqual(len(result["skills"]["linked"]), 8)  # 4 skills x 2 agents
            self.assertTrue((fake_home / ".codex" / "skills" / "knowledge-wiki-llm-wiki").is_symlink())
            self.assertTrue((fake_home / ".claude" / "skills" / "knowledge-wiki-capture").is_symlink())
            search_skill_links = [
                fake_home / agent / "skills" / SEARCH_SKILL_NAME
                for agent in (".codex", ".claude")
            ]
            for skill_link in search_skill_links:
                self.assertTrue(skill_link.is_symlink())
                self.assertEqual(skill_link.resolve(), PKG_ROOT / "skills" / "search-capture-digest")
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
            self.assertEqual(len(uninst["removed_skills"]), 8)
            for skill_link in search_skill_links:
                self.assertFalse(skill_link.is_symlink())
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
            skills_dir = root / ".codex" / "skills"
            existing_dir = skills_dir / SEARCH_SKILL_NAME
            existing_dir.mkdir(parents=True)
            (existing_dir / "SKILL.md").write_text("user custom skill", encoding="utf-8")

            res = install_skills_to_dirs([skills_dir])
            self.assertEqual(len(res["skipped"]), 1)
            self.assertEqual(res["skipped"][0]["path"], str(existing_dir.resolve()))
            self.assertEqual((existing_dir / "SKILL.md").read_text(encoding="utf-8"), "user custom skill")

            # Uninstall preserves both the foreign shim and the user skill.
            uninst = uninstall_knowledge_wiki(home_dir=root, bin_dir=bin_dir)
            self.assertIsNone(uninst["removed_shim"])
            self.assertEqual(uninst["preserved_shim"], str(foreign_wiki.resolve()))
            self.assertTrue(foreign_wiki.is_file())
            self.assertEqual(uninst["preserved_skills"], [str(existing_dir.resolve())])
            self.assertEqual((existing_dir / "SKILL.md").read_text(encoding="utf-8"), "user custom skill")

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
            setup_output = "\n".join(logs)
            self.assertIn("wiki demo", setup_output)
            self.assertIn("wiki agent", setup_output)
            self.assertIn("wiki mcp --print-config", setup_output)
            self.assertIn("TRANSFOLIO_VAULT", setup_output)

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

    def test_dual_shims_install_execute_doctor_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            bin_dir = fake_home / ".local" / "bin"
            vault_dir = root / "dual-vault"
            env = self._git_env(fake_home)
            env.pop("PYTHONPATH", None)

            res = install_wiki_shim(bin_dir=bin_dir)
            wiki_shim = bin_dir / "wiki"
            transfolio_shim = bin_dir / "transfolio"
            self.assertTrue(res["installed"])
            self.assertEqual(res["path"], str(wiki_shim.resolve()))
            self.assertEqual(res["transfolio_path"], str(transfolio_shim.resolve()))
            self.assertEqual(res["installed_shims"], [str(wiki_shim.resolve()), str(transfolio_shim.resolve())])
            self.assertTrue(wiki_shim.is_file())
            self.assertTrue(transfolio_shim.is_file())

            report = run_doctor(home_dir=fake_home, bin_dir=bin_dir)
            self.assertTrue(report["wiki_command_installed"])
            self.assertEqual(report["wiki_command_path"], str(wiki_shim.resolve()))
            self.assertTrue(report["transfolio_command_installed"])
            self.assertEqual(report["transfolio_command_path"], str(transfolio_shim.resolve()))

            # Both `wiki` and `transfolio` shims execute cleanly without PYTHONPATH.
            p_init = subprocess.run(
                [str(transfolio_shim), "init", str(vault_dir)],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(p_init.returncode, 0, p_init.stderr)
            self.assertTrue(json.loads(p_init.stdout)["ok"])

            for shim_bin in (wiki_shim, transfolio_shim):
                p_topics = subprocess.run(
                    [str(shim_bin), "--vault", str(vault_dir), "topics"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )
                self.assertEqual(p_topics.returncode, 0, p_topics.stderr)
                self.assertEqual(json.loads(p_topics.stdout)["data"]["count"], 0)

            # Uninstall removes both managed shims cleanly.
            uninst = uninstall_knowledge_wiki(home_dir=fake_home, bin_dir=bin_dir)
            self.assertEqual(uninst["removed_shim"], str(wiki_shim.resolve()))
            self.assertEqual(
                uninst["removed_shims"],
                [str(wiki_shim.resolve()), str(transfolio_shim.resolve())],
            )
            self.assertEqual(uninst["preserved_shims"], [])
            self.assertFalse(wiki_shim.exists())
            self.assertFalse(transfolio_shim.exists())

    def test_interactive_setup_falls_back_to_transfolio_when_foreign_wiki_exists_and_prints_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            work_dir = root / "workspace"
            work_dir.mkdir()
            bin_dir = fake_home / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            foreign_wiki = bin_dir / "wiki"
            foreign_wiki.write_text("#!/bin/sh\necho foreign-wiki\n", encoding="utf-8")

            env = self._git_env(fake_home)
            old_env = dict(os.environ)
            logs: list[str] = []
            try:
                os.environ.update(env)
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

            transfolio_shim = bin_dir / "transfolio"
            self.assertTrue(res["shim"]["installed"])
            self.assertEqual(res["shim"]["path"], str(transfolio_shim.resolve()))
            self.assertEqual(res["shim"]["transfolio_path"], str(transfolio_shim.resolve()))
            self.assertEqual(res["shim"]["installed_shims"], [str(transfolio_shim.resolve())])
            self.assertEqual(len(res["shim"]["skipped_shims"]), 1)
            self.assertEqual(res["shim"]["skipped_shims"][0]["name"], "wiki")
            self.assertEqual(foreign_wiki.read_text(encoding="utf-8"), "#!/bin/sh\necho foreign-wiki\n")
            self.assertTrue(transfolio_shim.is_file())

            output = "\n".join(logs)
            self.assertIn("transfolio demo", output)
            self.assertIn("transfolio agent", output)
            self.assertIn("transfolio mcp --print-config", output)
            self.assertIn("TRANSFOLIO_VAULT", output)
            self.assertNotIn("wiki demo", output)
            self.assertNotIn("wiki agent", output)
            self.assertNotIn("wiki mcp --print-config", output)

            # Uninstall removes managed `transfolio` while preserving foreign `wiki`.
            uninst = uninstall_knowledge_wiki(home_dir=fake_home, bin_dir=bin_dir)
            self.assertIsNone(uninst["removed_shim"])
            self.assertEqual(uninst["preserved_shim"], str(foreign_wiki.resolve()))
            self.assertEqual(uninst["removed_shims"], [str(transfolio_shim.resolve())])
            self.assertEqual(uninst["preserved_shims"], [str(foreign_wiki.resolve())])
            self.assertTrue(foreign_wiki.is_file())
            self.assertFalse(transfolio_shim.exists())

    def test_doctor_inspects_vault_asr_local_and_remote_without_leaking_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            vault_dir = root / "asr-vault"
            env = self._git_env(fake_home)
            old_env = dict(os.environ)
            try:
                os.environ.update(env)
                init_vault(vault_dir, attachments_dir=root / "attachments")
                vault = load_vault(vault_dir)

                # 1. Local custom-port loopback ASR: online while listening, offline once closed.
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                port = listener.getsockname()[1]
                try:
                    write_vault_asr_config(
                        vault,
                        {
                            "backend": "openai-compatible",
                            "engine": "whisper",
                            "endpoint": f"http://127.0.0.1:{port}/v1/audio/transcriptions",
                            "model": "whisper-large-v3-turbo",
                            "api_key_env": None,
                            "managed_local": True,
                        },
                    )
                    report_online = run_doctor(home_dir=fake_home, bin_dir=fake_home / ".local" / "bin", vault_path=vault_dir)
                    self.assertTrue(report_online["asr"]["configured"])
                    self.assertEqual(report_online["asr"]["status"], "online")
                    self.assertTrue(report_online["asr"]["reachable"])
                    self.assertEqual(report_online["asr"]["engine"], "whisper")
                finally:
                    listener.close()

                report_offline = run_doctor(home_dir=fake_home, bin_dir=fake_home / ".local" / "bin", vault_path=vault_dir)
                self.assertTrue(report_offline["asr"]["configured"])
                self.assertEqual(report_offline["asr"]["status"], "offline")
                self.assertFalse(report_offline["asr"]["reachable"])

                # 2. Remote endpoint: offline-safe (reachable=None), checks api_key_env presence only, never leaks secret.
                secret_env_name = "TRANSFOLIO_TEST_ASR_SECRET_KEY"
                secret_value = "sk-super-secret-value-never-leak-987654"
                os.environ.pop(secret_env_name, None)
                write_vault_asr_config(
                    vault,
                    {
                        "backend": "openai-compatible",
                        "engine": "openai-compatible",
                        "endpoint": "https://asr.example.invalid/v1/audio/transcriptions",
                        "model": "whisper-1",
                        "api_key_env": secret_env_name,
                        "managed_local": False,
                    },
                )
                report_unset = run_doctor(home_dir=fake_home, bin_dir=fake_home / ".local" / "bin", vault_path=vault_dir)
                self.assertEqual(report_unset["asr"]["status"], "configured_remote")
                self.assertIsNone(report_unset["asr"]["reachable"])
                self.assertEqual(report_unset["asr"]["api_key_env"], secret_env_name)
                self.assertFalse(report_unset["asr"]["api_key_env_set"])

                os.environ[secret_env_name] = secret_value
                report_set = run_doctor(home_dir=fake_home, bin_dir=fake_home / ".local" / "bin", vault_path=vault_dir)
                self.assertEqual(report_set["asr"]["status"], "configured_remote")
                self.assertIsNone(report_set["asr"]["reachable"])
                self.assertTrue(report_set["asr"]["api_key_env_set"])
                self.assertNotIn(secret_value, json.dumps(report_set))
            finally:
                os.environ.clear()
                os.environ.update(old_env)


if __name__ == "__main__":
    unittest.main()
