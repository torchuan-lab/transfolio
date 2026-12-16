"""Tests for interactive installer, environment doctor, KW_VAULT resolution, and clean uninstall."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from knowledge_wiki.asr import write_vault_asr_config
from knowledge_wiki.feed_sync import sync_state_file
from knowledge_wiki.installer import (
    _render_shim,
    install_cli_shims,
    install_skills_to_dirs,
    run_doctor,
    run_interactive_setup,
    uninstall_knowledge_wiki,
)
from knowledge_wiki.vault import init_vault, load_vault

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
            bin_dir = fake_home / "custom $bin's directory"
            vault_dir = root / "my-research-wiki"
            attach_dir = root / "my-attachments"

            # Simulated interactive answers:
            # 1) install folio shim -> y
            # 2) choose agent indices -> 2,3 (Codex, Claude Code)
            # 3) init vault -> y
            # 4) vault path -> vault_dir
            # 5) attachments path -> attach_dir
            # 6) preferred language -> "" (default)
            # 7) ASR mode -> "" (default skip)
            # 8) confirm setup plan -> y
            answers = iter(["y", "2,3", "y", str(vault_dir), str(attach_dir), "", "", "y"])
            logs: list[str] = []

            old_env = dict(os.environ)
            try:
                os.environ.update(self._git_env(fake_home))
                with mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False):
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

            shim = bin_dir / "folio"
            self.assertTrue(result["shim"]["installed"])
            self.assertTrue(shim.is_file())
            self.assertEqual(len(result["skills"]["linked"]), 8)  # 4 skills x 2 agents
            self.assertTrue((fake_home / ".codex" / "skills" / "knowledge-wiki-llm-wiki").is_symlink())
            self.assertTrue((fake_home / ".claude" / "skills" / "knowledge-wiki-capture").is_symlink())
            self.assertTrue((fake_home / ".claude" / "skills" / "knowledge-wiki-briefing").is_symlink())
            self.assertTrue((vault_dir / ".knowledge-wiki" / "config.json").is_file())

            # Execute the folio launcher directly using KW_VAULT.
            run_env = self._git_env(fake_home)
            run_env.pop("PYTHONPATH", None)
            run_env["KW_VAULT"] = str(vault_dir)
            proc = subprocess.run([str(shim), "topics"], capture_output=True, text=True, env=run_env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["data"]["count"], 0)

            # Re-running setup on existing vault preserves it without overwriting.
            with mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False):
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

            # The printed command works even when the custom bin is outside PATH.
            uninstall_hint = logs[-1].strip()
            proc = subprocess.run(
                ["/bin/sh", "-c", f"{uninstall_hint} --json"],
                cwd=root, env=run_env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            uninst = json.loads(proc.stdout)["data"]
            self.assertEqual(uninst["removed_shim"], str(shim.resolve()))
            self.assertEqual(uninst["removed_shims"], [str(shim.resolve())])
            self.assertEqual(len(uninst["removed_skills"]), 8)
            removed_briefing = fake_home / ".claude" / "skills" / "knowledge-wiki-briefing"
            self.assertIn(str(removed_briefing.resolve()), uninst["removed_skills"])
            self.assertFalse(shim.exists())
            self.assertTrue((vault_dir / "wiki" / "_index.md").is_file())

    def test_refuses_to_overwrite_non_managed_shim_or_existing_user_skill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            foreign_folio = bin_dir / "folio"
            foreign_folio.write_text("#!/bin/sh\necho foreign\n", encoding="utf-8")

            install_result = install_cli_shims(bin_dir=bin_dir)
            self.assertFalse(install_result["installed"])
            self.assertEqual(install_result["skipped_shims"][0]["path"], str(foreign_folio.resolve()))
            self.assertEqual(foreign_folio.read_text(encoding="utf-8"), "#!/bin/sh\necho foreign\n")

            # Pre-existing user skill directory must be skipped, never deleted or overwritten.
            skills_dir = root / ".claude" / "skills"
            existing_dir = skills_dir / "knowledge-wiki-briefing"
            existing_dir.mkdir(parents=True)
            (existing_dir / "SKILL.md").write_text("user custom skill", encoding="utf-8")

            res = install_skills_to_dirs([skills_dir])
            self.assertEqual(len(res["skipped"]), 1)
            self.assertEqual(res["skipped"][0]["path"], str(existing_dir.resolve()))
            self.assertEqual((existing_dir / "SKILL.md").read_text(encoding="utf-8"), "user custom skill")

            # Uninstall also preserves foreign shim.
            uninst = uninstall_knowledge_wiki(home_dir=root, bin_dir=bin_dir)
            self.assertIsNone(uninst["removed_shim"])
            self.assertEqual(uninst["preserved_shim"], str(foreign_folio.resolve()))
            self.assertEqual(uninst["preserved_shims"], [str(foreign_folio.resolve())])
            self.assertTrue(foreign_folio.is_file())
            self.assertIn(str(existing_dir.resolve()), uninst["preserved_skills"])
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
            self.assertTrue((bin_dir / "folio").is_file())
            self.assertTrue((vault_dir / ".knowledge-wiki" / "config.json").is_file())

            # Doctor check via installed binary
            doc_proc = subprocess.run(
                [str(bin_dir / "folio"), "doctor", "--bin-dir", str(bin_dir)],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(doc_proc.returncode, 0, doc_proc.stderr)
            doc_data = json.loads(doc_proc.stdout)["data"]
            self.assertTrue(doc_data["folio_command_installed"])
            self.assertFalse(doc_data["wiki_command_installed"])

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
            self.assertEqual(u_data["removed_shims"], [str((bin_dir / "folio").resolve())])
            self.assertFalse((bin_dir / "folio").exists())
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
            self.assertIn("folio demo", setup_output)
            self.assertIn("folio agent", setup_output)
            self.assertIn("folio mcp --print-config", setup_output)
            self.assertIn("TRANSFOLIO_VAULT", setup_output)

            # Verify running `folio topics` from work_dir auto-resolves ./vault without --vault or KW_VAULT.
            run_env = self._git_env(fake_home)
            run_env.pop("PYTHONPATH", None)
            proc = subprocess.run(
                [str(bin_dir / "folio"), "topics"],
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                env=run_env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["data"]["count"], 0)

            # Verify `folio init` with no arguments creates ./vault inside an empty directory.
            work_dir2 = root / "workspace2"
            work_dir2.mkdir()
            proc_init = subprocess.run(
                [str(bin_dir / "folio"), "init"],
                cwd=str(work_dir2),
                capture_output=True,
                text=True,
                env=run_env,
                timeout=30,
            )
            self.assertEqual(proc_init.returncode, 0, proc_init.stderr)
            self.assertTrue((work_dir2 / "vault" / ".knowledge-wiki" / "config.json").is_file())

    def test_obsidian_open_timeout_is_reported_as_not_opened(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            vault = root / "vault"
            env = self._git_env(home)
            old_env = dict(os.environ)
            try:
                os.environ.update(env)
                init_vault(vault)
                real_run = subprocess.run
                observed = []

                def run(*args, **kwargs):
                    if args[0][0] == "open":
                        observed.append(kwargs)
                        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
                    return real_run(*args, **kwargs)

                with mock.patch("knowledge_wiki.installer._detect_obsidian", return_value=True), mock.patch(
                    "knowledge_wiki.installer.is_vault_registered_in_obsidian", return_value=True
                ), mock.patch("knowledge_wiki.installer.platform.system", return_value="Darwin"), mock.patch(
                    "knowledge_wiki.installer.subprocess.run", side_effect=run
                ):
                    result = run_interactive_setup(
                        home_dir=home, cwd=root, bin_dir=home / ".local" / "bin",
                        vault_path=vault, assume_yes=True, open_obsidian=True, configure_mcp=False,
                        print_fn=lambda _line: None,
                    )
            finally:
                os.environ.clear()
                os.environ.update(old_env)
            self.assertEqual(observed[0]["timeout"], 10)
            self.assertFalse(result["vault"]["opened_obsidian"])

    def test_folio_install_retires_managed_legacy_shims(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = root / "home"
            bin_dir = fake_home / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            folio = bin_dir / "folio"
            legacy = [bin_dir / name for name in ("wiki", "transfolio")]
            for path in legacy:
                path.write_text(_render_shim(sys.executable, PKG_ROOT / "src"), encoding="utf-8")
                path.chmod(0o755)

            failed = install_cli_shims(bin_dir=bin_dir, python_exe=str(root / "missing-python"))
            self.assertFalse(failed["installed"])
            self.assertEqual(failed["removed_shims"], [])
            self.assertCountEqual(bin_dir.iterdir(), legacy)

            res = install_cli_shims(bin_dir=bin_dir)
            self.assertTrue(res["installed"])
            self.assertEqual(res["path"], str(folio))
            self.assertIsNone(res["transfolio_path"])
            self.assertEqual(res["installed_shims"], [str(folio)])
            self.assertEqual(res["removed_shims"], [str(path) for path in legacy])
            self.assertEqual(list(bin_dir.iterdir()), [folio])

            upgraded = run_doctor(home_dir=fake_home, bin_dir=bin_dir)
            self.assertTrue(upgraded["folio_command_installed"])
            self.assertEqual(upgraded["folio_command_path"], str(folio))
            self.assertFalse(upgraded["wiki_command_installed"])
            self.assertFalse(upgraded["transfolio_command_installed"])

            env = self._git_env(fake_home)
            env.pop("PYTHONPATH", None)
            proc = subprocess.run(
                [str(folio), "--help"], cwd=root, env=env,
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(proc.stdout.startswith("usage: folio "))

            retry = install_cli_shims(bin_dir=bin_dir)
            self.assertEqual(retry["installed_shims"], [str(folio)])
            self.assertEqual(retry["removed_shims"], [])
            self.assertEqual(list(bin_dir.iterdir()), [folio])

    def test_launcher_probe_requires_the_shims_own_pythonpath_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "src"
            module = source / "knowledge_wiki"
            module.mkdir(parents=True)
            (module / "__main__.py").write_text('print("usage: folio --help")\n', encoding="utf-8")

            # Disable site-packages so an installed TransFolio cannot mask a broken shim.
            python = root / "python"
            python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -S "$@"\n', encoding="utf-8")
            python.chmod(0o755)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            content = _render_shim(str(python), source)
            legacy = bin_dir / "wiki"
            legacy.write_text(content, encoding="utf-8")
            legacy.chmod(0o755)

            # An inherited PYTHONPATH or a module in the working directory must not make the probe pass.
            shadow = bin_dir / "knowledge_wiki.py"
            shadow.write_text('print("usage: folio from shadow")\n', encoding="utf-8")
            broken = "\n".join(line for line in content.split("\n") if not line.startswith("export PYTHONPATH="))
            with mock.patch.dict(os.environ, {"PYTHONPATH": str(source)}):
                with mock.patch("knowledge_wiki.installer._render_shim", return_value=broken):
                    failed = install_cli_shims(bin_dir=bin_dir, python_exe=str(python), src_dir=source)
                self.assertFalse(failed["installed"])
                self.assertEqual(failed["removed_shims"], [])
                self.assertEqual(legacy.read_text(encoding="utf-8"), content)
                self.assertFalse((bin_dir / "folio").exists())

                installed = install_cli_shims(bin_dir=bin_dir, python_exe=str(python), src_dir=source)
            self.assertTrue(installed["installed"])
            self.assertEqual(installed["removed_shims"], [str(legacy)])

    def test_uninstall_cleans_managed_legacy_shims_without_folio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = root / "home"
            bin_dir = fake_home / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            legacy = [bin_dir / name for name in ("wiki", "transfolio")]
            for path in legacy:
                path.write_text(_render_shim(sys.executable, PKG_ROOT / "src"), encoding="utf-8")
                path.chmod(0o755)

            uninst = uninstall_knowledge_wiki(home_dir=fake_home, bin_dir=bin_dir)
            self.assertEqual(uninst["removed_shim"], str(legacy[0]))
            self.assertEqual(uninst["removed_shims"], [str(path) for path in legacy])
            self.assertEqual(uninst["preserved_shims"], [])
            self.assertEqual(list(bin_dir.iterdir()), [])

    def test_packaged_setup_reuses_existing_console_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            bin_dir = home / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            console = root / "venv" / "bin" / "folio"
            console.parent.mkdir(parents=True)
            source = f"#!{sys.executable}\nfrom knowledge_wiki.cli import main\n"
            console.write_text(source, encoding="utf-8")
            console.chmod(0o755)
            shim = bin_dir / "folio"
            shim.symlink_to(console)
            vault = root / "vault"
            log: list[str] = []
            env = self._git_env(home)
            env["PATH"] = os.pathsep.join((str(bin_dir), env["PATH"]))

            with (
                mock.patch.dict(os.environ, env),
                mock.patch("knowledge_wiki.installer.package_root", return_value=root / "installed"),
                mock.patch("knowledge_wiki.installer._detect_mcp_clients", return_value=[
                    {"id": "codex", "label": "Codex", "cli_available": True},
                ]),
                mock.patch("knowledge_wiki.installer.register_mcp_servers", return_value={
                    "registered": ["codex"], "skipped": [], "errors": [],
                }) as register,
            ):
                result = run_interactive_setup(
                    home_dir=home, bin_dir=bin_dir, vault_path=vault, assume_yes=True,
                    open_obsidian=False, configure_mcp=True, print_fn=log.append,
                )
                register.assert_called_once_with(["codex"], home_dir=home, folio_bin=shim, vault_path=vault)
                uninstall = uninstall_knowledge_wiki(home_dir=home, bin_dir=bin_dir)

            self.assertTrue(result["shim"]["installed"])
            self.assertEqual(result["shim"]["path"], str(shim))
            self.assertEqual(result["shim"]["installed_shims"], [])
            self.assertEqual(result["shim"]["skipped_shims"], [])
            self.assertIn("    folio demo --human", log)
            self.assertEqual(uninstall["preserved_shim"], str(shim))
            self.assertEqual(uninstall["preserved_shims"], [str(shim)])
            self.assertTrue(shim.is_symlink())
            self.assertEqual(console.read_text(encoding="utf-8"), source)

            # Source setup must still refuse to replace the package manager's launcher.
            self.assertFalse(install_cli_shims(bin_dir=bin_dir)["installed"])

    def test_packaged_setup_prints_working_uninstall_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._git_env(root / "home")
            env.pop("PYTHONPATH", None)
            env["PATH"] = os.defpath
            venv = root / "venv"
            subprocess.run(
                [sys.executable, "-m", "venv", "--without-pip", str(venv)],
                cwd=root, env=env, capture_output=True, text=True, timeout=30, check=True,
            )
            python = venv / "bin" / "python"
            site_packages = subprocess.check_output(
                [str(python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                cwd=root, env=env, text=True, timeout=30,
            ).strip()
            shutil.copytree(PKG_ROOT / "src" / "knowledge_wiki", Path(site_packages) / "knowledge_wiki")
            setup = subprocess.run(
                [str(python), "-m", "knowledge_wiki", "setup", "--yes"],
                cwd=root, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(setup.returncode, 0, setup.stderr)
            shim = root / "home" / ".local" / "bin" / "folio"
            self.assertTrue(shim.is_file())
            uninstall_hint = setup.stdout.strip().splitlines()[-1].strip()
            uninstall = subprocess.run(
                ["/bin/sh", "-c", uninstall_hint],
                cwd=root, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(uninstall.returncode, 0, uninstall.stderr)
            self.assertFalse(shim.exists())
            self.assertTrue((root / "vault" / "wiki" / "_index.md").is_file())

    def test_interactive_setup_shows_direct_module_command_when_folio_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            work_dir = root / "workspace"
            work_dir.mkdir()
            bin_dir = fake_home / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            foreign_folio = bin_dir / "folio"
            foreign_folio.write_text("#!/bin/sh\necho foreign-folio\n", encoding="utf-8")
            old_wiki = bin_dir / "wiki"
            old_content = _render_shim(sys.executable, PKG_ROOT / "src")
            old_wiki.write_text(old_content, encoding="utf-8")
            old_wiki.chmod(0o755)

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

            self.assertFalse(res["shim"]["installed"])
            self.assertEqual(res["shim"]["path"], str(foreign_folio.resolve()))
            self.assertIsNone(res["shim"]["transfolio_path"])
            self.assertEqual(res["shim"]["installed_shims"], [])
            self.assertEqual(res["shim"]["removed_shims"], [])
            self.assertEqual(len(res["shim"]["skipped_shims"]), 1)
            self.assertEqual(res["shim"]["skipped_shims"][0]["name"], "folio")
            self.assertEqual(foreign_folio.read_text(encoding="utf-8"), "#!/bin/sh\necho foreign-folio\n")
            self.assertEqual(old_wiki.read_text(encoding="utf-8"), old_content)
            self.assertCountEqual(bin_dir.iterdir(), [foreign_folio, old_wiki])

            output = "\n".join(logs)
            self.assertIn("-m knowledge_wiki demo", output)
            self.assertIn("-m knowledge_wiki agent", output)
            self.assertIn("-m knowledge_wiki mcp --print-config", output)
            self.assertIn("TRANSFOLIO_VAULT", output)
            demo_hint = next(line.strip() for line in logs if "knowledge_wiki demo --human" in line)
            path_env, *command = shlex.split(demo_hint)
            self.assertEqual(path_env, f"PYTHONPATH={PKG_ROOT / 'src'}")
            env["PYTHONPATH"] = path_env.split("=", 1)[1]
            result = subprocess.run([*command, "--help"], cwd=work_dir, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.startswith("usage: folio demo "))

            env.pop("PYTHONPATH", None)
            uninstall_hint = logs[-1].strip()
            uninstall = subprocess.run(
                ["/bin/sh", "-c", f"{uninstall_hint} --json"],
                cwd=work_dir, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(uninstall.returncode, 0, uninstall.stderr)
            uninst = json.loads(uninstall.stdout)["data"]
            self.assertEqual(uninst["removed_shims"], [str(old_wiki.resolve())])
            self.assertEqual(uninst["preserved_shims"], [str(foreign_folio.resolve())])
            self.assertTrue(foreign_folio.is_file())

    def test_doctor_warns_on_three_feed_failures_or_48_hours_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            with mock.patch.dict(os.environ, self._git_env(home), clear=True):
                init_vault(root / "vault")
                vault = load_vault(root / "vault")
                now = datetime.now(timezone.utc)
                last_success = (now - timedelta(hours=49)).isoformat()
                subscriptions = vault.state_dir / "subscriptions.json"
                subscriptions.write_text(json.dumps({"subscriptions": [
                    {"sub_id": name, "created_at": now.isoformat()}
                    for name in ("fail", "stale", "healthy")
                ]}))
                state = sync_state_file(vault)
                state.write_text(json.dumps({"subscription_health": {
                    "fail": {"last_success": now.isoformat(), "consecutive_failures": 3},
                    "stale": {"last_success": last_success, "consecutive_failures": 0},
                    "healthy": {"last_success": now.isoformat(), "consecutive_failures": 2},
                }}))
                paths = (subscriptions, state, vault.config_path)
                before = {path: path.read_bytes() for path in paths}
                head = vault.git_head()
                report = run_doctor(home_dir=home, vault_path=vault.root)
                self.assertEqual({row["sub_id"] for row in report["feed_warnings"]}, {"fail", "stale"})
                self.assertEqual(before, {path: path.read_bytes() for path in paths})
                self.assertEqual(vault.git_head(), head)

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

    def test_setup_auto_creates_missing_skill_dirs_for_detected_agents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            # Parent ~/.agents exists (without skills/); codex & claude CLIs detected; pi absent.
            (fake_home / ".agents").mkdir()
            bin_dir = fake_home / ".local" / "bin"
            vault_dir = root / "vault"
            attach_dir = root / "attachments"

            def fake_cli(name: str | None) -> bool:
                return name in {"codex", "claude"}

            old_env = dict(os.environ)
            try:
                os.environ.update(self._git_env(fake_home))
                with mock.patch("knowledge_wiki.installer._agent_cli_available", side_effect=fake_cli):
                    doc = run_doctor(home_dir=fake_home, bin_dir=bin_dir)
                    by_path = {Path(item["path"]).relative_to(fake_home.resolve()).as_posix(): item for item in doc["agent_skill_dirs"]}
                    self.assertTrue(by_path[".agents/skills"]["auto_create"])
                    self.assertTrue(by_path[".codex/skills"]["auto_create"])
                    self.assertTrue(by_path[".claude/skills"]["auto_create"])
                    self.assertFalse(by_path[".pi/agent/skills"]["auto_create"])
                    # doctor must remain strictly read-only
                    self.assertFalse((fake_home / ".codex").exists())

                    res = run_interactive_setup(
                        home_dir=fake_home,
                        bin_dir=bin_dir,
                        vault_path=vault_dir,
                        attachments_dir=attach_dir,
                        assume_yes=True,
                        open_obsidian=False,
                        configure_mcp=False,
                        print_fn=lambda _msg: None,
                    )
                self.assertEqual(len(res["skills"]["linked"]), 12)  # 4 skills x 3 detected targets
                self.assertTrue((fake_home / ".agents" / "skills" / "knowledge-wiki-briefing").is_symlink())
                self.assertTrue((fake_home / ".codex" / "skills" / "knowledge-wiki-capture").is_symlink())
                self.assertTrue((fake_home / ".claude" / "skills" / "knowledge-wiki-llm-wiki").is_symlink())
                self.assertFalse((fake_home / ".pi").exists())

                uninst = uninstall_knowledge_wiki(home_dir=fake_home, bin_dir=bin_dir)
                self.assertEqual(len(uninst["removed_skills"]), 12)
            finally:
                os.environ.clear()
                os.environ.update(old_env)

    def test_bundled_wheel_skills_install_refresh_and_uninstall(self) -> None:
        from knowledge_wiki.installer import (
            bundled_skills_root,
            refresh_managed_skills,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = root / "home"
            claude_skills = fake_home / ".claude" / "skills"
            claude_skills.mkdir(parents=True)

            # Simulate packaged wheel layout: site-packages/knowledge_wiki/_skills/<subdir>
            fake_pkg = root / "site-packages" / "knowledge_wiki"
            bundled = fake_pkg / "_skills"
            for subdir in ("capture", "briefing", "digest", "llm-wiki"):
                (bundled / subdir).mkdir(parents=True)
                (bundled / subdir / "SKILL.md").write_text(f"# {subdir}\n", encoding="utf-8")

            # Also create a dangling symlink simulating a Python minor-version upgrade + a foreign user symlink
            old_packaged = root / "old-python" / "site-packages" / "knowledge_wiki" / "_skills" / "capture"
            (claude_skills / "knowledge-wiki-capture").symlink_to(old_packaged)
            foreign_target = root / "user-custom-skill"
            foreign_target.mkdir()
            (claude_skills / "knowledge-wiki-digest").symlink_to(foreign_target)

            with (
                mock.patch("knowledge_wiki.installer.package_root", return_value=root / "no-checkout"),
                mock.patch("knowledge_wiki.installer.__file__", str(fake_pkg / "installer.py")),
            ):
                self.assertEqual(bundled_skills_root(), bundled)
                res = install_skills_to_dirs([claude_skills])
                # 3 managed skills linked (including replacing dangling packaged capture symlink); foreign digest preserved
                self.assertEqual(len(res["linked"]), 3)
                self.assertEqual(len(res["skipped"]), 1)
                self.assertEqual((claude_skills / "knowledge-wiki-capture").resolve(), bundled / "capture")
                self.assertEqual((claude_skills / "knowledge-wiki-briefing").resolve(), bundled / "briefing")
                self.assertEqual((claude_skills / "knowledge-wiki-digest").resolve(), foreign_target)

                # Refresh updates managed dirs cleanly
                refreshed = refresh_managed_skills(home_dir=fake_home)
                self.assertEqual(refreshed["refreshed_dirs"], [str(claude_skills)])

                # Uninstall removes the 3 managed packaged symlinks and preserves foreign symlink
                uninst = uninstall_knowledge_wiki(home_dir=fake_home, bin_dir=fake_home / ".local" / "bin")
                self.assertEqual(len(uninst["removed_skills"]), 3)
                self.assertEqual(uninst["preserved_skills"], [str(claude_skills / "knowledge-wiki-digest")])
                self.assertTrue((claude_skills / "knowledge-wiki-digest").is_symlink())

    def test_cross_install_migrates_old_transfolio_checkout_symlinks_to_wheel(self) -> None:
        from knowledge_wiki.installer import (
            SKILL_MAP,
            refresh_managed_skills,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = root / "home"
            agents_skills = fake_home / ".agents" / "skills"
            codex_skills = fake_home / ".codex" / "skills"
            claude_skills = fake_home / ".claude" / "skills"
            for d in (agents_skills, codex_skills, claude_skills):
                d.mkdir(parents=True)

            # Simulate an older TransFolio Git checkout (like ~/.local/share/transfolio).
            old_checkout = fake_home / ".local" / "share" / "transfolio"
            (old_checkout / "src" / "knowledge_wiki").mkdir(parents=True)
            (old_checkout / "src" / "knowledge_wiki" / "installer.py").write_text("# old\n", encoding="utf-8")
            (old_checkout / "pyproject.toml").write_text('[project]\nname = "transfolio"\n', encoding="utf-8")
            for _, subdir in SKILL_MAP:
                (old_checkout / "skills" / subdir).mkdir(parents=True)
                (old_checkout / "skills" / subdir / "SKILL.md").write_text(f"# old {subdir}\n", encoding="utf-8")

            # Simulate a newly installed packaged wheel (uv tool / pipx).
            fake_pkg = root / "uv-tools" / "transfolio" / "site-packages" / "knowledge_wiki"
            bundled = fake_pkg / "_skills"
            for _, subdir in SKILL_MAP:
                (bundled / subdir).mkdir(parents=True)
                (bundled / subdir / "SKILL.md").write_text(f"# wheel {subdir}\n", encoding="utf-8")

            # ~/.agents/skills points to old checkout (mix of absolute and relative symlinks).
            for link_name, subdir in SKILL_MAP:
                target = old_checkout / "skills" / subdir
                if subdir == "briefing":
                    (agents_skills / link_name).symlink_to(os.path.relpath(target, agents_skills))
                else:
                    (agents_skills / link_name).symlink_to(target)

            # ~/.codex/skills has: dangling deleted transfolio checkout link, genuine custom skills/digest, mismatched subdir.
            dangling_old = root / "deleted-dir" / "transfolio" / "skills" / "capture"
            (codex_skills / "knowledge-wiki-capture").symlink_to(dangling_old)
            custom_digest = root / "my-other-repo" / "skills" / "digest"
            custom_digest.mkdir(parents=True)
            (codex_skills / "knowledge-wiki-digest").symlink_to(custom_digest)
            (codex_skills / "knowledge-wiki-llm-wiki").symlink_to(old_checkout / "skills" / "capture")

            # ~/.claude/skills still points to old checkout and is NOT passed to setup; passive refresh must not hijack it.
            (claude_skills / "knowledge-wiki-capture").symlink_to(old_checkout / "skills" / "capture")

            with (
                mock.patch("knowledge_wiki.installer.package_root", return_value=root / "no-checkout"),
                mock.patch("knowledge_wiki.installer.__file__", str(fake_pkg / "installer.py")),
            ):
                res = install_skills_to_dirs([agents_skills, codex_skills])
                # 4 migrated in agents_skills + 2 linked in codex_skills (dangling capture migrated + fresh briefing)
                self.assertEqual(len(res["linked"]), 6)
                self.assertEqual(len(res["skipped"]), 2)
                for link_name, subdir in SKILL_MAP:
                    self.assertEqual((agents_skills / link_name).resolve(), bundled / subdir)
                self.assertEqual((codex_skills / "knowledge-wiki-capture").resolve(), bundled / "capture")
                self.assertEqual((codex_skills / "knowledge-wiki-briefing").resolve(), bundled / "briefing")
                # Custom user symlink and mismatched symlink are preserved with target path in reason.
                self.assertEqual((codex_skills / "knowledge-wiki-digest").resolve(), custom_digest)
                self.assertEqual((codex_skills / "knowledge-wiki-llm-wiki").resolve(), old_checkout / "skills" / "capture")
                skipped_by_path = {item["path"]: item["reason"] for item in res["skipped"]}
                self.assertIn(str(custom_digest), skipped_by_path[str(codex_skills / "knowledge-wiki-digest")])
                self.assertIn(
                    str(old_checkout / "skills" / "capture"),
                    skipped_by_path[str(codex_skills / "knowledge-wiki-llm-wiki")],
                )

                # Passive refresh does not steal untouched ~/.claude/skills pointing to another checkout.
                refreshed = refresh_managed_skills(home_dir=fake_home)
                self.assertNotIn(str(claude_skills), refreshed["refreshed_dirs"])
                self.assertEqual((claude_skills / "knowledge-wiki-capture").resolve(), old_checkout / "skills" / "capture")

                # Explicit uninstall removes all managed wheel AND old-checkout symlinks, keeping custom/mismatched ones.
                uninst = uninstall_knowledge_wiki(home_dir=fake_home, bin_dir=fake_home / ".local" / "bin")
                self.assertEqual(len(uninst["removed_skills"]), 7)  # 4 agents + 2 codex + 1 claude old-checkout
                self.assertCountEqual(
                    uninst["preserved_skills"],
                    [
                        str(codex_skills / "knowledge-wiki-digest"),
                        str(codex_skills / "knowledge-wiki-llm-wiki"),
                    ],
                )
                self.assertFalse((claude_skills / "knowledge-wiki-capture").is_symlink())
                self.assertTrue((codex_skills / "knowledge-wiki-digest").is_symlink())

    def test_setup_output_avoids_misleading_zero_linked_checkmark_on_all_conflicts(self) -> None:
        from knowledge_wiki.installer import SKILL_MAP

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = root / "home"
            claude_skills = fake_home / ".claude" / "skills"
            claude_skills.mkdir(parents=True)
            custom_root = root / "my-custom-skills"
            for link_name, subdir in SKILL_MAP:
                target = custom_root / subdir
                target.mkdir(parents=True)
                (claude_skills / link_name).symlink_to(target)

            bin_dir = fake_home / ".local" / "bin"
            vault_dir = root / "vault"
            attach_dir = root / "attachments"
            logs: list[str] = []

            old_env = dict(os.environ)
            try:
                os.environ.update(self._git_env(fake_home))
                with mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False):
                    res = run_interactive_setup(
                        home_dir=fake_home,
                        bin_dir=bin_dir,
                        vault_path=vault_dir,
                        attachments_dir=attach_dir,
                        assume_yes=True,
                        open_obsidian=False,
                        configure_mcp=False,
                        print_fn=logs.append,
                    )
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            self.assertEqual(res["skills"]["linked"], [])
            self.assertEqual(len(res["skills"]["skipped"]), 4)
            output = "\n".join(logs)
            self.assertNotIn("已软链 0 个 Skill 入口", output)
            self.assertIn("未更新任何 Skill 入口", output)
            self.assertIn(str(custom_root / "capture"), output)

    def test_setup_step3_prompts_default_all_when_all_agents_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = root / "home"
            for rel in (".agents/skills", ".codex/skills", ".claude/skills", ".pi/agent/skills"):
                (fake_home / rel).mkdir(parents=True)

            bin_dir = fake_home / ".local" / "bin"
            vault_dir = root / "vault"
            attach_dir = root / "attachments"
            prompts: list[str] = []

            def fake_input(prompt_text: str) -> str:
                prompts.append(prompt_text)
                return ""

            old_env = dict(os.environ)
            try:
                os.environ.update(self._git_env(fake_home))
                with mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False):
                    res = run_interactive_setup(
                        home_dir=fake_home,
                        bin_dir=bin_dir,
                        vault_path=vault_dir,
                        attachments_dir=attach_dir,
                        assume_yes=False,
                        open_obsidian=False,
                        configure_mcp=False,
                        input_fn=fake_input,
                        print_fn=lambda _msg: None,
                    )
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            agent_prompt = next(p for p in prompts if "Agent 编号" in p)
            self.assertIn("[all]:", agent_prompt)
            self.assertIn("回车默认", agent_prompt)
            self.assertNotIn("[1,2,3,4]", agent_prompt)
            self.assertEqual(len(res["skills"]["linked"]), 16)

    def test_wizard_backtracking_prefills_answers_and_review_allows_step_jump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = root / "home"
            for rel in (".agents/skills", ".codex/skills", ".claude/skills", ".pi/agent/skills"):
                (fake_home / rel).mkdir(parents=True)
            bin_dir = fake_home / ".local" / "bin"
            vault_dir = root / "chosen-vault"
            attach_dir = root / "chosen-attachments"

            # Flow:
            # 1) shim -> y
            # 2) skills -> 2,3
            # 3) vault confirm -> y (accidental Enter!)
            # 4) vault path -> b (back to vault confirm)
            # 5) vault confirm -> b (back to skills; prompt should pre-fill [2,3])
            # 6) skills -> all
            # 7) vault confirm -> y
            # 8) vault path -> vault_dir
            # 9) attachments -> attach_dir
            # 10) language -> en
            # 11) asr -> "" (default skip)
            # 12) review -> 2 (jump straight to edit skills; returns straight to review)
            # 13) skills -> 2 (Codex only)
            # 14) review -> b (back to asr) -> b (back to language; pre-fills en)
            # 15) language -> "" (keep en) -> asr -> "" (keep skip)
            # 16) review -> y (apply!)
            answers = iter([
                "y",
                "2,3",
                "y",
                "b",
                "b",
                "all",
                "y",
                str(vault_dir),
                str(attach_dir),
                "en",
                "",
                "2",
                "2",
                "b",
                "b",
                "",
                "",
                "y",
            ])
            prompts: list[str] = []

            def fake_input(prompt_text: str) -> str:
                prompts.append(prompt_text)
                return next(answers)

            old_env = dict(os.environ)
            try:
                env = self._git_env(fake_home)
                env.pop("TRANSFOLIO_VAULT", None)
                os.environ.clear()
                os.environ.update(env)
                with mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False):
                    res = run_interactive_setup(
                        home_dir=fake_home,
                        cwd=root,
                        bin_dir=bin_dir,
                        assume_yes=False,
                        open_obsidian=False,
                        configure_mcp=False,
                        input_fn=fake_input,
                        print_fn=lambda _msg: None,
                    )
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            # Second time visiting skills must pre-fill the prior choice [2,3].
            skill_prompts = [p for p in prompts if "Agent 编号" in p]
            self.assertEqual(len(skill_prompts), 3)
            self.assertIn("[all]:", skill_prompts[0])
            self.assertIn("[2,3]:", skill_prompts[1])
            self.assertIn("[all]:", skill_prompts[2])
            # Only Codex (4 skills) was finally linked after jump-edit from review.
            self.assertEqual(len(res["skills"]["linked"]), 4)
            self.assertTrue((fake_home / ".codex" / "skills" / "knowledge-wiki-capture").is_symlink())
            self.assertFalse((fake_home / ".claude" / "skills" / "knowledge-wiki-capture").exists())
            self.assertEqual(res["vault"]["vault_path"], str(vault_dir))
            self.assertEqual(res["vault"]["attachments_dir"], str(attach_dir))
            self.assertEqual(res["vault"]["preferred_language"], "en")
            lang_prompts = [p for p in prompts if "常用语言标签" in p]
            self.assertEqual(len(lang_prompts), 2)
            self.assertIn("[en]:", lang_prompts[1])

    def test_wizard_cancel_and_ctrl_c_leave_zero_side_effects(self) -> None:
        for mode in ("quit_at_review", "ctrl_c_midway"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                fake_home = root / "home"
                (fake_home / ".codex" / "skills").mkdir(parents=True)
                bin_dir = fake_home / ".local" / "bin"
                vault_dir = root / "never-created-vault"
                attach_dir = root / "never-created-attachments"
                logs: list[str] = []

                if mode == "quit_at_review":
                    seq = iter(["y", "all", "y", str(vault_dir), str(attach_dir), "", "", "q"])

                    def fake_input(_p: str, _it=seq) -> str:
                        return next(_it)
                else:
                    seq = iter(["y", "all"])

                    def fake_input(_p: str, _it=seq) -> str:
                        try:
                            return next(_it)
                        except StopIteration:
                            raise KeyboardInterrupt() from None

                old_env = dict(os.environ)
                try:
                    env = self._git_env(fake_home)
                    env.pop("TRANSFOLIO_VAULT", None)
                    os.environ.clear()
                    os.environ.update(env)
                    with mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False):
                        res = run_interactive_setup(
                            home_dir=fake_home,
                            cwd=root,
                            bin_dir=bin_dir,
                            assume_yes=False,
                            open_obsidian=False,
                            configure_mcp=False,
                            input_fn=fake_input,
                            print_fn=logs.append,
                        )
                finally:
                    os.environ.clear()
                    os.environ.update(old_env)

                self.assertTrue(res.get("cancelled"))
                self.assertFalse((bin_dir / "folio").exists())
                self.assertEqual(list((fake_home / ".codex" / "skills").iterdir()), [])
                self.assertFalse(vault_dir.exists())
                self.assertFalse(attach_dir.exists())
                self.assertIn("已取消安装，未修改任何文件", "\n".join(logs))

    def test_wizard_guards_non_empty_non_vault_dir_and_prefers_existing_vault(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = root / "home"
            (fake_home / ".codex" / "skills").mkdir(parents=True)
            bin_dir = fake_home / ".local" / "bin"

            # Unrelated repo containing a non-empty ./vault directory (like her/vault).
            other_repo = root / "other-project"
            other_vault = other_repo / "vault"
            other_vault.mkdir(parents=True)
            (other_vault / "my-notes.md").write_text("# Private notes\n", encoding="utf-8")

            clean_vault = root / "transfolio-vault"
            clean_attach = root / "transfolio-attachments"
            logs: list[str] = []
            # 1) shim -> y
            # 2) skills -> all
            # 3) vault confirm -> y
            # 4) vault path -> "" (tries default other_repo/vault -> triggers non-empty warning!)
            # 5) confirm non-empty dir -> "" (defaults to N -> loops back to vault path!)
            # 6) vault path -> clean_vault
            # 7) attachments -> clean_attach
            # 8) language -> "" (default)
            # 9) asr -> "" (default skip)
            # 10) review -> y
            answers = iter(["y", "all", "y", "", "", str(clean_vault), str(clean_attach), "", "", "y"])

            old_env = dict(os.environ)
            try:
                env = self._git_env(fake_home)
                env.pop("TRANSFOLIO_VAULT", None)
                os.environ.clear()
                os.environ.update(env)
                with mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False):
                    res = run_interactive_setup(
                        home_dir=fake_home,
                        cwd=other_repo,
                        bin_dir=bin_dir,
                        assume_yes=False,
                        open_obsidian=False,
                        configure_mcp=False,
                        input_fn=lambda _p: next(answers),
                        print_fn=logs.append,
                    )
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            self.assertFalse((other_vault / ".knowledge-wiki").exists())
            self.assertTrue((clean_vault / ".knowledge-wiki" / "config.json").is_file())
            self.assertEqual(res["vault"]["vault_path"], str(clean_vault))
            self.assertIn("已存在且非空，但不是 TransFolio Vault", "\n".join(logs))

            # Re-running setup from other_repo remembers the saved default clean_vault
            # (~/.config/transfolio/config.json) AND skips the redundant attachments prompt.
            old_env = dict(os.environ)
            try:
                env = self._git_env(fake_home)
                env.pop("TRANSFOLIO_VAULT", None)
                os.environ.clear()
                os.environ.update(env)
                prompts2: list[str] = []
                with mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False):
                    res2 = run_interactive_setup(
                        home_dir=fake_home,
                        cwd=other_repo,
                        bin_dir=bin_dir,
                        assume_yes=False,
                        open_obsidian=False,
                        configure_mcp=False,
                        input_fn=lambda p: (prompts2.append(p), "")[1],
                        print_fn=lambda _msg: None,
                    )
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            self.assertEqual(res2["vault"]["vault_path"], str(clean_vault))
            self.assertTrue(res2["vault"]["already_initialized"])
            self.assertFalse(any("外置附件目录" in p for p in prompts2))

            # If no saved config exists, setup still discovers ~/.transfolio/vault over other_repo/vault.
            saved_cfg = fake_home / ".config" / "transfolio" / "config.json"
            if saved_cfg.exists():
                saved_cfg.unlink()
            home_vault = fake_home / ".transfolio" / "vault"
            old_env = dict(os.environ)
            try:
                env = self._git_env(fake_home)
                env.pop("TRANSFOLIO_VAULT", None)
                os.environ.clear()
                os.environ.update(env)
                init_vault(home_vault, attachments_dir=fake_home / ".transfolio" / "attachments")
                with mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False):
                    res3 = run_interactive_setup(
                        home_dir=fake_home,
                        cwd=other_repo,
                        bin_dir=bin_dir,
                        assume_yes=False,
                        open_obsidian=False,
                        configure_mcp=False,
                        input_fn=lambda _p: "",
                        print_fn=lambda _msg: None,
                    )
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            self.assertEqual(res3["vault"]["vault_path"], str(home_vault))
            self.assertTrue(res3["vault"]["already_initialized"])

    def test_setup_wizard_key_decoder_and_cjk_clipping(self) -> None:
        from knowledge_wiki.setup_wizard import (
            clip_to_width,
            decode_key_bytes,
            sanitize_pasted_input,
            visible_width,
        )

        def _feed(seq: list[bytes]) -> str:
            it = iter(seq)
            return decode_key_bytes(lambda _timeout: next(it, b""))

        self.assertEqual(_feed([b"\x1b", b"[", b"A"]), "UP")
        self.assertEqual(_feed([b"\x1b", b"[", b"B"]), "DOWN")
        self.assertEqual(_feed([b"\x1b", b"[", b"C"]), "RIGHT")
        self.assertEqual(_feed([b"\x1b", b"[", b"D"]), "LEFT")
        self.assertEqual(_feed([b"\x1b", b"[", b"Z"]), "SHIFT_TAB")
        self.assertEqual(_feed([b"\x1b"]), "ESC")
        self.assertEqual(_feed([b"\x03"]), "CTRL_C")
        self.assertEqual(_feed([b"\r"]), "ENTER")
        self.assertEqual(_feed([b" "]), "SPACE")
        self.assertEqual(_feed([b"B"]), "b")
        # Extended CSI sequence (e.g. bracketed paste start) drains cleanly.
        self.assertEqual(_feed([b"\x1b", b"[", b"2", b"0", b"0", b"~"]), "OTHER")

        # CJK clipping keeps exact terminal width budget and preserves ANSI reset.
        colored = "\033[36m中文标题测试VeryLongPath/with/segments\033[0m"
        clipped = clip_to_width(colored, 16)
        self.assertLessEqual(visible_width(clipped), 16)
        self.assertTrue(clipped.endswith("\033[0m"))
        self.assertEqual(sanitize_pasted_input("\x1b[200~/tmp/vault\x1b[201~"), "/tmp/vault")

    def test_tty_pty_arrow_backtrack_and_esc_cancel(self) -> None:
        try:
            import pty
            import select as sel
        except ImportError:
            self.skipTest("pty not available on this platform")

        def _run_in_pty(home: Path, cwd: Path, script: list[tuple[str, bytes]]) -> tuple[int, str]:
            env = self._git_env(home)
            env["PYTHONPATH"] = str(PKG_ROOT / "src")
            env["TERM"] = "xterm-256color"
            env["PATH"] = os.defpath
            env.pop("TRANSFOLIO_VAULT", None)
            env.pop("TRANSFOLIO_PLAIN_SETUP", None)
            master_fd, slave_fd = pty.openpty()
            proc = subprocess.Popen(
                [sys.executable, "-m", "knowledge_wiki", "setup", "--bin-dir", str(home / ".local" / "bin")],
                cwd=str(cwd),
                env=env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
            )
            os.close(slave_fd)
            buf = ""
            search_from = 0
            step_idx = 0
            deadline = 20.0
            import time

            start = time.monotonic()
            try:
                while time.monotonic() - start < deadline:
                    ready, _, _ = sel.select([master_fd], [], [], 0.08)
                    if ready:
                        try:
                            chunk = os.read(master_fd, 4096)
                        except OSError:
                            break
                        if not chunk:
                            break
                        buf += chunk.decode("utf-8", errors="replace")
                    if step_idx < len(script):
                        marker, payload = script[step_idx]
                        found = buf.find(marker, search_from)
                        if found != -1:
                            search_from = found + len(marker)
                            time.sleep(0.08)
                            os.write(master_fd, payload)
                            step_idx += 1
                    if proc.poll() is not None and not ready:
                        break
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                os.close(master_fd)
            return proc.returncode, buf

        # 1. Press Esc inside real TTY menu (after footer confirms cbreak mode is active)
        #    -> exit 130, zero traceback, zero files written.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            (home / ".codex" / "skills").mkdir(parents=True)
            rc, out = _run_in_pty(home, root, [("Esc 取消", b"\x1b")])
            self.assertEqual(rc, 130, out)
            self.assertNotIn("Traceback", out)
            self.assertIn("已取消安装，未修改任何文件", out)
            self.assertFalse((home / ".local" / "bin" / "folio").exists())
            self.assertFalse((root / "vault").exists())

        # 2. Full TTY flow with real LEFT-arrow backtracking, review box, and Enter apply.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            (home / ".codex" / "skills").mkdir(parents=True)
            rc, out = _run_in_pty(
                home,
                root,
                [
                    ("Esc 取消", b"\r"),  # Step 2 shim menu ready
                    ("Esc 取消", b"\r"),  # Step 3 skills multiselect ready
                    ("Esc 取消", b"\x1b[D"),  # Step 4 vault confirm ready -> LEFT arrow back!
                    ("Esc 取消", b"\r"),  # Step 3 skills multiselect ready again
                    ("Esc 取消", b"\r"),  # Step 4 vault confirm ready again
                    ("Vault 目录路径", b"\r"),
                    ("外置附件目录", b"\r"),
                    ("Esc 取消", b"\r"),  # Step 5 language selector ready
                    ("Esc 取消", b"\r"),  # Step 6 ASR selector ready
                    ("Esc 取消", b"\r"),  # Review summary menu ready -> confirm & apply!
                ],
            )
            self.assertEqual(rc, 0, out)
            self.assertIn("返回上一步", out)
            self.assertIn("确认安装配置", out)
            self.assertIn("常用语言", out)
            self.assertIn("语音 ASR", out)
            self.assertIn("安装完成", out)
            self.assertTrue((home / ".local" / "bin" / "folio").is_file())
            self.assertTrue((home / ".codex" / "skills" / "knowledge-wiki-capture").is_symlink())
            self.assertTrue((root / "vault" / ".knowledge-wiki" / "config.json").is_file())

    def test_wizard_language_and_asr_remote_local_keep_disable_and_secret_guard(self) -> None:
        from knowledge_wiki.asr import read_vault_asr_config
        from knowledge_wiki.vault import load_vault, read_preferred_language

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = root / "home"
            (fake_home / ".codex" / "skills").mkdir(parents=True)
            bin_dir = fake_home / ".local" / "bin"
            vault_dir = root / "lang-asr-vault"
            attach_dir = root / "lang-asr-attachments"
            logs: list[str] = []

            # 1. Configure new Vault with language validation, remote Groq ASR + secret-paste rejection,
            #    then jump from Review [5] to switch language ja -> zh-CN before apply.
            answers = iter([
                "y",                                                   # shim
                "all",                                                 # skills
                "y",                                                   # vault confirm
                str(vault_dir),                                        # vault path
                str(attach_dir),                                       # attachments
                "auto",                                                # invalid language -> rejected
                "ja",                                                  # valid language
                "remote",                                              # ASR mode: remote
                "https://api.groq.com/openai/v1/audio/transcriptions", # Groq URL (auto-suggests model & env)
                "",                                                    # accept whisper-large-v3-turbo
                "sk-plaintext-secret-must-be-rejected-12345678",       # plaintext key -> rejected!
                "",                                                    # accept GROQ_API_KEY
                "5",                                                   # review jump -> edit language
                "zh-CN",                                               # update language to zh-CN
                "y",                                                   # apply!
            ])

            old_env = dict(os.environ)
            try:
                env = self._git_env(fake_home)
                env.pop("TRANSFOLIO_VAULT", None)
                os.environ.clear()
                os.environ.update(env)
                with (
                    mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False),
                    mock.patch("knowledge_wiki.asr_manager._probe_health", return_value=None),
                ):
                    res = run_interactive_setup(
                        home_dir=fake_home,
                        cwd=root,
                        bin_dir=bin_dir,
                        assume_yes=False,
                        open_obsidian=False,
                        configure_mcp=False,
                        input_fn=lambda _p: next(answers),
                        print_fn=logs.append,
                    )
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            output = "\n".join(logs)
            self.assertIn("无效语言标签", output)
            self.assertIn("检测到疑似明文 API Key", output)
            self.assertEqual(res["vault"]["preferred_language"], "zh-CN")
            self.assertTrue(res["asr"]["configured"])
            self.assertEqual(res["asr"]["action"], "remote")
            vault = load_vault(vault_dir)
            self.assertEqual(read_preferred_language(vault), ("zh-CN", True))
            asr_cfg = read_vault_asr_config(vault)
            self.assertIsNotNone(asr_cfg)
            self.assertEqual(asr_cfg["endpoint"], "https://api.groq.com/openai/v1/audio/transcriptions")
            self.assertEqual(asr_cfg["model"], "whisper-large-v3-turbo")
            self.assertEqual(asr_cfg["api_key_env"], "GROQ_API_KEY")

            # 2. Re-run on existing Vault: defaults keep ASR, user updates language zh-CN -> en and disables ASR.
            answers2 = iter([
                "y",       # shim
                "",        # keep skills
                "",        # vault confirm
                str(vault_dir),  # existing vault (skips attachments)
                "en",      # update language to en
                "disable", # clear existing ASR
                "y",       # apply
            ])
            old_env = dict(os.environ)
            try:
                env = self._git_env(fake_home)
                env.pop("TRANSFOLIO_VAULT", None)
                os.environ.clear()
                os.environ.update(env)
                with mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False):
                    res2 = run_interactive_setup(
                        home_dir=fake_home,
                        cwd=root,
                        bin_dir=bin_dir,
                        assume_yes=False,
                        open_obsidian=False,
                        configure_mcp=False,
                        input_fn=lambda _p: next(answers2),
                        print_fn=lambda _msg: None,
                    )
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            self.assertEqual(res2["vault"]["preferred_language"], "en")
            self.assertEqual(res2["asr"]["action"], "disable")
            self.assertEqual(read_preferred_language(load_vault(vault_dir)), ("en", True))
            self.assertIsNone(read_vault_asr_config(load_vault(vault_dir)))

            # 3. Local Whisper selection calls setup_local_asr ONLY after review confirmation (not when cancelled).
            fake_setup_res = {
                "engine": "whisper",
                "model": "whisper-large-v3-turbo",
                "endpoint": "http://127.0.0.1:8000/v1/audio/transcriptions",
                "vault_configured": True,
            }
            answers3 = iter(["y", "", "", str(vault_dir), "", "whisper", "y"])
            old_env = dict(os.environ)
            try:
                env = self._git_env(fake_home)
                env.pop("TRANSFOLIO_VAULT", None)
                os.environ.clear()
                os.environ.update(env)
                with (
                    mock.patch("knowledge_wiki.installer._agent_cli_available", return_value=False),
                    mock.patch("knowledge_wiki.asr_manager.setup_local_asr", return_value=fake_setup_res) as mocked_asr,
                ):
                    res3 = run_interactive_setup(
                        home_dir=fake_home,
                        cwd=root,
                        bin_dir=bin_dir,
                        assume_yes=False,
                        open_obsidian=False,
                        configure_mcp=False,
                        input_fn=lambda _p: next(answers3),
                        print_fn=lambda _msg: None,
                    )
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            mocked_asr.assert_called_once()
            self.assertEqual(mocked_asr.call_args.kwargs["engine"], "whisper")
            self.assertEqual(res3["asr"]["action"], "local_whisper")
            self.assertTrue(res3["asr"]["configured"])


if __name__ == "__main__":
    unittest.main()
