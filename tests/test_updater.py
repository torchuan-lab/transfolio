"""Offline unit and integration tests for `folio update`."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from knowledge_wiki import __version__, cli
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.installer import (
    MANAGED_SHIM_MARKER,
    SKILL_MAP,
    _render_shim,
    refresh_managed_shims,
)
from knowledge_wiki.updater import (
    compare_versions,
    detect_install_mode,
    run_update,
)


def _git_env(home: Path) -> dict[str, str]:
    gitconfig = home / ".gitconfig"
    if not gitconfig.exists():
        gitconfig.write_text(
            "[user]\n\tname = Updater Tester\n\temail = updater@example.test\n",
            encoding="utf-8",
        )
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["GIT_CONFIG_GLOBAL"] = str(gitconfig)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(cwd: Path, args: list[str], *, env: dict[str, str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr or proc.stdout}"
        )
    return proc.stdout.strip()


def _make_fake_http_opener(version: str | None = None, *, error: Exception | None = None):
    class _FakeResponse:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def _opener(_req: object, timeout: int | float | None = None) -> _FakeResponse:
        assert timeout is not None and timeout > 0
        if error is not None:
            raise error
        payload = json.dumps({"info": {"version": version}}).encode("utf-8")
        return _FakeResponse(payload)

    return _opener


class TestUpdaterVersionsAndMode(unittest.TestCase):
    def test_compare_versions_ordering(self) -> None:
        self.assertEqual(compare_versions("0.1.0", "0.1.0"), 0)
        self.assertEqual(compare_versions("v0.1.0", "0.1.0"), 0)
        self.assertEqual(compare_versions("1.0", "1.0.0"), 0)
        self.assertEqual(compare_versions("0.1.0", "0.2.0"), -1)
        self.assertEqual(compare_versions("0.2.0", "0.1.0"), 1)
        self.assertEqual(compare_versions("1.2", "1.10"), -1)
        self.assertEqual(compare_versions("1.0", "1.0+local"), -1)
        self.assertEqual(compare_versions("1.0+abc.7", "1.0+ABC-007"), 0)
        self.assertEqual(compare_versions("1.0+local", "1.0+1"), -1)
        self.assertEqual(compare_versions("1.0+2", "1.0+10"), -1)

        ordered = [
            "1.0.0.dev1",
            "1.0.0a1.dev1",
            "1.0.0a1",
            "1.0.0alpha2",
            "1.0.0b1",
            "1.0.0beta2",
            "1.0.0rc1",
            "1.0.0",
            "1.0.0.post1",
            "1.0.1",
        ]
        for i in range(len(ordered) - 1):
            self.assertEqual(
                compare_versions(ordered[i], ordered[i + 1]),
                -1,
                f"Expected {ordered[i]} < {ordered[i + 1]}",
            )
            self.assertEqual(
                compare_versions(ordered[i + 1], ordered[i]),
                1,
                f"Expected {ordered[i + 1]} > {ordered[i]}",
            )

    def test_detect_install_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            git_repo = root / "repo"
            (git_repo / ".git").mkdir(parents=True)
            (git_repo / "pyproject.toml").write_text('[project]\nversion = "0.1.0"\n', encoding="utf-8")
            (git_repo / "src" / "knowledge_wiki").mkdir(parents=True)
            self.assertEqual(detect_install_mode(repo_root=git_repo), "git")

            non_git = root / "site-pkg"
            non_git.mkdir()

            pipx_prefix = root / "pipx-venv"
            pipx_prefix.mkdir()
            (pipx_prefix / "pipx_metadata.json").write_text("{}", encoding="utf-8")
            self.assertEqual(
                detect_install_mode(repo_root=non_git, sys_prefix=pipx_prefix),
                "pipx",
            )

            uv_tool_prefix = root / "uv-tool-venv"
            uv_tool_prefix.mkdir()
            (uv_tool_prefix / "uv-receipt.toml").write_text("", encoding="utf-8")
            self.assertEqual(
                detect_install_mode(repo_root=non_git, sys_prefix=uv_tool_prefix),
                "uv_tool",
            )

            self.assertEqual(
                detect_install_mode(
                    repo_root=non_git,
                    sys_prefix=root / "cache" / "uv" / "archive-v0" / "abc123",
                ),
                "uvx",
            )
            self.assertEqual(
                detect_install_mode(
                    repo_root=non_git,
                    sys_prefix=root / "cache" / "uv" / "environments-v2" / "transfolio-xyz",
                ),
                "uvx",
            )

            custom_cache_prefix = root / "custom-tool-cache" / "archive-v0" / "abc123"
            custom_cache_prefix.mkdir(parents=True)
            (custom_cache_prefix / "pyvenv.cfg").write_text("uv = 0.6.8\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"UV_CACHE_DIR": ""}):
                self.assertEqual(
                    detect_install_mode(repo_root=non_git, sys_prefix=custom_cache_prefix),
                    "uvx",
                )

            pip_prefix = root / "regular-venv"
            pip_prefix.mkdir()
            self.assertEqual(
                detect_install_mode(repo_root=non_git, sys_prefix=pip_prefix),
                "pip",
            )


class TestGitCheckoutUpdater(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = _git_env(self.home)

        self.bare = self.root / "origin.git"
        self.bare.mkdir()
        _run_git(self.bare, ["init", "--bare", "-b", "main"], env=self.env)

        self.upstream_work = self.root / "upstream-work"
        _run_git(self.root, ["clone", str(self.bare), str(self.upstream_work)], env=self.env)
        _run_git(self.upstream_work, ["checkout", "-B", "main"], env=self.env)

        # Seed initial repository structure matching TransFolio checkout layout.
        (self.upstream_work / ".gitignore").write_text(".venv/\n.venv-asr/\nvault/\n", encoding="utf-8")
        (self.upstream_work / "pyproject.toml").write_text(
            '[project]\nname = "transfolio"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        (self.upstream_work / "src" / "knowledge_wiki").mkdir(parents=True)
        (self.upstream_work / "src" / "knowledge_wiki" / "__init__.py").write_text(
            '__version__ = "0.1.0"\n',
            encoding="utf-8",
        )
        (self.upstream_work / "src" / "knowledge_wiki" / "__main__.py").write_text(
            'import argparse\nargparse.ArgumentParser(prog="folio").parse_args()\n',
            encoding="utf-8",
        )
        for _, subdir in SKILL_MAP:
            skill_dir = self.upstream_work / "skills" / subdir
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(f"# {subdir}\n", encoding="utf-8")

        _run_git(self.upstream_work, ["add", "."], env=self.env)
        _run_git(self.upstream_work, ["commit", "-m", "chore: initial release"], env=self.env)
        _run_git(self.upstream_work, ["push", "-u", "origin", "main"], env=self.env)

        self.clone = self.root / "local-checkout"
        _run_git(self.root, ["clone", str(self.bare), str(self.clone)], env=self.env)

        self._old_env = dict(os.environ)
        os.environ.update(self.env)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def _push_upstream_commit(
        self,
        *,
        rel_path: str = "README.md",
        content: str = "updated\n",
        message: str = "feat: upstream change",
    ) -> str:
        target = self.upstream_work / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _run_git(self.upstream_work, ["add", rel_path], env=self.env)
        _run_git(self.upstream_work, ["commit", "-m", message], env=self.env)
        _run_git(self.upstream_work, ["push", "origin", "main"], env=self.env)
        return _run_git(self.upstream_work, ["rev-parse", "HEAD"], env=self.env)

    def test_check_states_up_to_date_available_dirty_ahead_diverged(self) -> None:
        # 1. up_to_date
        res_clean = run_update(check_only=True, repo_root=self.clone, home_dir=self.home)
        self.assertEqual(res_clean["install_method"], "git")
        self.assertEqual(res_clean["status"], "up_to_date")
        self.assertFalse(res_clean["updated"])
        self.assertTrue(res_clean["check_only"])
        self.assertFalse(res_clean["update_available"])
        self.assertEqual(res_clean["behind_count"], 0)
        self.assertEqual(res_clean["ahead_count"], 0)

        # 2. update_available
        upstream_sha = self._push_upstream_commit(
            rel_path="CHANGELOG.md",
            content="v0.2.0\n",
            message="feat(cli): add changelog",
        )
        def git_files() -> dict[Path, tuple[int, str]]:
            git_dir = self.clone / ".git"
            return {
                path.relative_to(git_dir): (
                    path.stat().st_mtime_ns,
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
                for path in git_dir.rglob("*")
                if path.is_file()
            }

        # Change tracked-file mtime so a status without optional locks disabled could refresh the index.
        os.utime(self.clone / "pyproject.toml", (1_000_000_000, 1_000_000_000))
        git_before = git_files()
        res_avail = run_update(check_only=True, repo_root=self.clone, home_dir=self.home)
        git_after = git_files()
        changed = sorted(
            path for path in git_before.keys() | git_after.keys() if git_before.get(path) != git_after.get(path)
        )
        self.assertEqual(changed, [])
        self.assertEqual(res_avail["status"], "update_available")
        self.assertTrue(res_avail["update_available"])
        self.assertTrue(res_avail["can_fast_forward"])
        self.assertEqual(res_avail["behind_count"], 1)
        self.assertEqual(res_avail["remote_commit"], upstream_sha)
        self.assertEqual(len(res_avail["incoming_commits"]), 1)
        self.assertEqual(res_avail["incoming_commits"][0]["subject"], "feat(cli): add changelog")

        # 3. dirty check does not mutate HEAD/worktree and sets can_fast_forward=False
        dirty_file = self.clone / "local_scratch.txt"
        dirty_file.write_text("untracked\n", encoding="utf-8")
        before_head = _run_git(self.clone, ["rev-parse", "HEAD"], env=self.env)
        res_dirty = run_update(check_only=True, repo_root=self.clone, home_dir=self.home)
        self.assertEqual(res_dirty["status"], "update_available")
        self.assertTrue(res_dirty["dirty"])
        self.assertEqual(res_dirty["dirty_count"], 1)
        self.assertFalse(res_dirty["can_fast_forward"])
        self.assertEqual(_run_git(self.clone, ["rev-parse", "HEAD"], env=self.env), before_head)
        dirty_file.unlink()

        # 4. diverged (local commit + upstream commit)
        (self.clone / "local.txt").write_text("local commit\n", encoding="utf-8")
        _run_git(self.clone, ["add", "local.txt"], env=self.env)
        _run_git(self.clone, ["commit", "-m", "chore: local commit"], env=self.env)
        res_div = run_update(check_only=True, repo_root=self.clone, home_dir=self.home)
        self.assertEqual(res_div["status"], "diverged")
        self.assertEqual(res_div["ahead_count"], 1)
        self.assertEqual(res_div["behind_count"], 1)
        self.assertFalse(res_div["can_fast_forward"])

        # 5. ahead (reset to upstream then add local commit)
        _run_git(self.clone, ["fetch", "origin", "main"], env=self.env)
        _run_git(self.clone, ["reset", "--hard", upstream_sha], env=self.env)
        (self.clone / "ahead.txt").write_text("ahead\n", encoding="utf-8")
        _run_git(self.clone, ["add", "ahead.txt"], env=self.env)
        _run_git(self.clone, ["commit", "-m", "chore: local ahead"], env=self.env)
        res_ahead = run_update(check_only=True, repo_root=self.clone, home_dir=self.home)
        self.assertEqual(res_ahead["status"], "ahead")
        self.assertEqual(res_ahead["ahead_count"], 1)
        self.assertEqual(res_ahead["behind_count"], 0)
        self.assertFalse(res_ahead["update_available"])

    def test_git_fast_forward_updates_version_shims_and_skills_safely(self) -> None:
        bin_dir = self.home / ".local" / "bin"
        bin_dir.mkdir(parents=True)

        # Install a legacy `wiki` shim and a managed `transfolio` shim from a different checkout.
        old_managed_wiki = bin_dir / "wiki"
        old_managed_wiki.write_text(
            f"#!/bin/sh\n{MANAGED_SHIM_MARKER}\n"
            f'export PYTHONPATH="{self.clone / "src"}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
            'exec "/old/python" -m knowledge_wiki "$@"\n',
            encoding="utf-8",
        )
        hardlink = self.root / "original-wiki"
        hardlink.hardlink_to(old_managed_wiki)
        old_wiki_content = hardlink.read_bytes()
        foreign_tf = bin_dir / "transfolio"
        other_launcher = _render_shim("/other/python", self.root / "other-checkout" / "src")
        foreign_tf.write_text(other_launcher, encoding="utf-8")

        # A sibling directory shares the checkout skills path prefix but has independent ownership.
        codex_skills = self.home / ".codex" / "skills"
        codex_skills.mkdir(parents=True)
        (codex_skills / SKILL_MAP[0][0]).symlink_to(
            os.path.relpath(self.clone / "skills" / SKILL_MAP[0][1], codex_skills)
        )
        foreign_target = self.clone / "skills-custom" / SKILL_MAP[1][1]
        foreign_target.mkdir(parents=True)
        # Keep the foreign skill outside the checkout's tracked contents and clean status.
        with (self.clone / ".git" / "info" / "exclude").open("a", encoding="utf-8") as ignore_file:
            ignore_file.write("\n/skills-custom/\n")
        foreign_skill = codex_skills / SKILL_MAP[1][0]
        foreign_skill.symlink_to(foreign_target)

        unused_claude_skills = self.home / ".claude" / "skills"
        unused_claude_skills.mkdir(parents=True)

        prev_commit = _run_git(self.clone, ["rev-parse", "HEAD"], env=self.env)
        new_sha = self._push_upstream_commit(
            rel_path="pyproject.toml",
            content='[project]\nname = "transfolio"\nversion = "0.2.0"\n',
            message="chore: bump version to 0.2.0",
        )

        check = run_update(check_only=True, repo_root=self.clone, home_dir=self.home, bin_dir=bin_dir)
        self.assertTrue(check["update_available"])
        self.assertEqual(old_managed_wiki.read_bytes(), old_wiki_content)
        self.assertFalse((bin_dir / "folio").exists())

        res = run_update(
            repo_root=self.clone,
            home_dir=self.home,
            bin_dir=bin_dir,
            python_exe=sys.executable,
        )
        self.assertEqual(res["status"], "updated")
        self.assertTrue(res["updated"])
        self.assertEqual(res["previous_version"], "0.1.0")
        self.assertEqual(res["new_version"], "0.2.0")
        self.assertEqual(res["previous_commit"], prev_commit)
        self.assertEqual(res["new_commit"], new_sha)
        self.assertEqual(len(res["applied_commits"]), 1)
        self.assertEqual(res["applied_commits"][0]["subject"], "chore: bump version to 0.2.0")
        self.assertEqual(_run_git(self.clone, ["status", "--porcelain"], env=self.env), "")

        # The local legacy launcher is retired and the other checkout keeps its launcher.
        self.assertEqual(res["shims_refresh"]["refreshed"], [])
        self.assertEqual(res["shims_refresh"]["preserved"], [str(foreign_tf)])
        self.assertEqual(res["shims_refresh"]["removed"], [str(old_managed_wiki)])
        self.assertEqual(res["shims_refresh"]["absent"], [])
        folio = bin_dir / "folio"
        self.assertEqual(res["shims_refresh"]["installed"], [str(folio)])
        self.assertIn(sys.executable, folio.read_text(encoding="utf-8"))
        self.assertTrue(os.access(folio, os.X_OK))
        self.assertFalse(old_managed_wiki.exists())
        refreshed = refresh_managed_shims(
            bin_dir=bin_dir, src_dir=self.clone / "src", python_exe=sys.executable,
        )
        self.assertEqual(refreshed["installed"], [])
        self.assertEqual(refreshed["refreshed"], [str(folio)])
        self.assertEqual(refreshed["removed"], [])
        self.assertEqual(refreshed["absent"], [str(old_managed_wiki)])
        self.assertEqual(hardlink.read_bytes(), old_wiki_content)
        self.assertEqual(foreign_tf.read_text(encoding="utf-8"), other_launcher)

        # Managed skill dir was refreshed (missing 3rd skill linked, foreign 2nd skill preserved);
        # unused Claude dir was NOT touched.
        self.assertEqual(res["skills_refresh"]["refreshed_dirs"], [str(codex_skills)])
        self.assertTrue((codex_skills / SKILL_MAP[2][0]).is_symlink())
        self.assertEqual(
            (codex_skills / SKILL_MAP[2][0]).resolve(),
            (self.clone / "skills" / SKILL_MAP[2][1]).resolve(),
        )
        self.assertEqual(foreign_skill.readlink(), foreign_target)
        self.assertEqual(len(res["skills_refresh"]["skipped"]), 1)
        self.assertEqual(list(unused_claude_skills.iterdir()), [])

        # Refreshing a non-existent bin_dir does not create it and reports all supported shim paths as absent.
        missing_bin = self.home / "never-created-bin"
        shim_res = refresh_managed_shims(bin_dir=missing_bin)
        self.assertFalse(missing_bin.exists())
        self.assertEqual(len(shim_res["absent"]), 3)

    def test_refresh_preserves_custom_scripts_and_symlinks(self) -> None:
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        custom_script = bin_dir / "wiki"
        custom_text = f"#!/bin/sh\n{MANAGED_SHIM_MARKER}\necho custom\n"
        custom_script.write_text(custom_text, encoding="utf-8")
        shim_target = self.root / "unused-launcher"
        shim_text = _render_shim("/other/python", self.clone / "src")
        shim_target.write_text(shim_text, encoding="utf-8")
        symlink = bin_dir / "transfolio"
        symlink.symlink_to(shim_target)

        result = refresh_managed_shims(bin_dir=bin_dir, src_dir=self.clone / "src")

        self.assertCountEqual(result["preserved"], [str(custom_script), str(symlink)])
        self.assertFalse((bin_dir / "folio").exists())
        self.assertEqual(result["installed"], [])
        self.assertEqual(result["removed"], [])
        self.assertEqual(custom_script.read_text(encoding="utf-8"), custom_text)
        self.assertEqual(symlink.readlink(), shim_target)
        self.assertEqual(shim_target.read_text(encoding="utf-8"), shim_text)

    def test_refresh_preserves_legacy_launcher_when_folio_conflicts(self) -> None:
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        wiki = bin_dir / "wiki"
        old_content = _render_shim(sys.executable, self.clone / "src")
        wiki.write_text(old_content, encoding="utf-8")
        wiki.chmod(0o755)
        folio = bin_dir / "folio"
        folio.write_text("#!/bin/sh\necho user-folio\n", encoding="utf-8")
        result = refresh_managed_shims(
            bin_dir=bin_dir, src_dir=self.clone / "src", python_exe=sys.executable,
        )
        self.assertEqual(result["installed"], [])
        self.assertEqual(result["removed"], [])
        self.assertCountEqual(result["preserved"], [str(folio), str(wiki)])
        self.assertEqual(result["refreshed"], [])
        self.assertEqual(wiki.read_text(encoding="utf-8"), old_content)
        self.assertEqual(folio.read_text(encoding="utf-8"), "#!/bin/sh\necho user-folio\n")

    def test_refresh_retires_legacy_launchers_only_when_folio_runs(self) -> None:
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        src_dir = self.clone / "src"
        old_content = _render_shim(sys.executable, src_dir)
        legacy = [bin_dir / name for name in ("wiki", "transfolio")]
        for path in legacy:
            path.write_text(old_content, encoding="utf-8")
            path.chmod(0o755)

        failed = refresh_managed_shims(
            bin_dir=bin_dir, src_dir=src_dir, python_exe=str(self.root / "missing-python"),
        )
        folio = bin_dir / "folio"
        self.assertEqual(failed["installed"], [])
        self.assertEqual(failed["absent"], [str(folio)])
        self.assertEqual(failed["removed"], [])
        self.assertFalse(folio.exists())
        for path in legacy:
            self.assertEqual(path.read_text(encoding="utf-8"), old_content)
            self.assertIn(str(path), failed["preserved"])

        folio.write_text(old_content, encoding="utf-8")
        folio.chmod(0o755)
        failed = refresh_managed_shims(
            bin_dir=bin_dir, src_dir=src_dir, python_exe=str(self.root / "missing-python"),
        )
        self.assertEqual(failed["refreshed"], [])
        self.assertEqual(failed["removed"], [])
        self.assertEqual(folio.read_text(encoding="utf-8"), old_content)
        self.assertTrue(all(path.exists() for path in legacy))

        with mock.patch.dict(os.environ, {"PYTHON_COLORS": "1"}):
            retried = refresh_managed_shims(bin_dir=bin_dir, src_dir=src_dir, python_exe=sys.executable)
        self.assertEqual(retried["removed"], [str(path) for path in legacy])
        self.assertEqual(list(bin_dir.iterdir()), [folio])

    def test_git_safety_guards(self) -> None:
        # --skip-deps + --sync-deps conflict
        with self.assertRaises(WikiError) as ctx:
            run_update(skip_deps=True, sync_deps=True, repo_root=self.clone, home_dir=self.home)
        self.assertEqual(ctx.exception.error_code, ErrorCode.INVALID_INPUT)

        # Dirty worktree blocks apply
        dirty = self.clone / "uncommitted.txt"
        dirty.write_text("dirty\n", encoding="utf-8")
        _run_git(self.clone, ["config", "status.showUntrackedFiles", "no"], env=self.env)
        with self.assertRaises(WikiError) as ctx:
            run_update(repo_root=self.clone, home_dir=self.home)
        self.assertEqual(ctx.exception.error_code, ErrorCode.GIT_DIRTY_CONFLICT)
        self.assertEqual(ctx.exception.stage, "preflight")
        dirty.unlink()

        # Diverged branch blocks apply
        self._push_upstream_commit(rel_path="up.txt", content="up\n", message="feat: upstream")
        (self.clone / "down.txt").write_text("down\n", encoding="utf-8")
        _run_git(self.clone, ["add", "down.txt"], env=self.env)
        _run_git(self.clone, ["commit", "-m", "feat: local"], env=self.env)
        with self.assertRaises(WikiError) as ctx:
            run_update(repo_root=self.clone, home_dir=self.home)
        self.assertEqual(ctx.exception.error_code, ErrorCode.GIT_DIRTY_CONFLICT)
        self.assertEqual(ctx.exception.stage, "merge")

        # Detached HEAD without --branch raises INVALID_INPUT
        head_sha = _run_git(self.clone, ["rev-parse", "HEAD"], env=self.env)
        _run_git(self.clone, ["checkout", "--detach", head_sha], env=self.env)
        with self.assertRaises(WikiError) as ctx:
            run_update(check_only=True, repo_root=self.clone, home_dir=self.home)
        self.assertEqual(ctx.exception.error_code, ErrorCode.INVALID_INPUT)
        self.assertEqual(ctx.exception.stage, "resolve_branch")

        # Failed fetch (non-existent remote) raises FETCH_FAILED
        with self.assertRaises(WikiError) as ctx:
            run_update(
                check_only=True,
                remote="nonexistent-remote",
                branch="main",
                repo_root=self.clone,
                home_dir=self.home,
            )
        self.assertEqual(ctx.exception.error_code, ErrorCode.FETCH_FAILED)
        self.assertEqual(ctx.exception.stage, "fetch")

    def test_fast_forward_preserves_ignored_vault_and_asr_files(self) -> None:
        head_before = _run_git(self.clone, ["rev-parse", "HEAD"], env=self.env)
        paths = ["vault/notes.md", ".venv-asr/managed.txt"]
        for rel_path in paths:
            local_path = self.clone / rel_path
            upstream_path = self.upstream_work / rel_path
            local_path.parent.mkdir(parents=True, exist_ok=True)
            upstream_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_text("local data\n", encoding="utf-8")
            upstream_path.write_text("remote data\n", encoding="utf-8")
        _run_git(self.upstream_work, ["add", "-f", "--", *paths], env=self.env)
        _run_git(self.upstream_work, ["commit", "-m", "Add conflicting tracked files"], env=self.env)
        _run_git(self.upstream_work, ["push", "origin", "main"], env=self.env)

        with self.assertRaises(WikiError) as ctx:
            run_update(repo_root=self.clone, home_dir=self.home, skip_deps=True)
        self.assertEqual(ctx.exception.error_code, ErrorCode.GIT_DIRTY_CONFLICT)
        self.assertEqual(_run_git(self.clone, ["rev-parse", "HEAD"], env=self.env), head_before)
        for rel_path in paths:
            self.assertEqual((self.clone / rel_path).read_text(encoding="utf-8"), "local data\n")

    def test_git_preflight_timeout_preserves_cli_envelope(self) -> None:
        def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "status" in cmd:
                timeout = kwargs["timeout"]
                self.assertIsInstance(timeout, (int, float))
                raise subprocess.TimeoutExpired(cmd, timeout)
            return subprocess.run(cmd, **kwargs, capture_output=True, text=True, check=False)

        with mock.patch(
            "knowledge_wiki.cli.run_update",
            side_effect=lambda **kwargs: run_update(
                repo_root=self.clone, home_dir=self.home, runner=runner, **kwargs
            ),
        ), contextlib.redirect_stdout(io.StringIO()) as stdout:
            rc = cli.main(["update", "--check"])
        self.assertNotEqual(rc, 0)
        error = json.loads(stdout.getvalue())
        self.assertFalse(error["ok"])
        self.assertEqual(error["error_code"], "GIT_UNAVAILABLE")
        self.assertEqual(error["stage"], "preflight")

    def test_venv_deps_sync_logic(self) -> None:
        venv_py = self.clone / ".venv" / "bin" / "python"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.clone / ".venv" / "pyvenv.cfg").write_text(
            "include-system-site-packages = false\n", encoding="utf-8"
        )

        calls: list[list[str]] = []
        probe_rc = [0]
        pip_rc = [0]

        def fake_runner(
            cmd: list[str],
            *,
            cwd: str | None = None,
            env: dict[str, str] | None = None,
            timeout: int | float | None = None,
        ) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[0] == str(venv_py):
                if "sys.prefix" in cmd[-1]:
                    return subprocess.CompletedProcess(cmd, 0, f"{self.clone / '.venv'}\n", "")
                if "-c" in cmd:
                    return subprocess.CompletedProcess(cmd, probe_rc[0], "", "")
                if "-m" in cmd and "pip" in cmd:
                    return subprocess.CompletedProcess(cmd, pip_rc[0], "", "")
            return subprocess.run(
                cmd,
                cwd=cwd,
                env=env,
                timeout=timeout,
                capture_output=True,
                text=True,
                check=False,
            )

        # 1. pyproject.toml unchanged & probe passes -> up_to_date (no pip install)
        self._push_upstream_commit(rel_path="notes.md", content="hi\n", message="docs: add notes")
        res1 = run_update(repo_root=self.clone, home_dir=self.home, runner=fake_runner)
        self.assertEqual(res1["deps_sync"]["status"], "up_to_date")
        self.assertFalse(any("pip" in c for c in calls))

        # 2. pyproject.toml changed -> triggers pip install
        calls.clear()
        self._push_upstream_commit(
            rel_path="pyproject.toml",
            content='[project]\nname = "transfolio"\nversion = "0.1.1"\n',
            message="chore: bump pyproject",
        )
        res2 = run_update(repo_root=self.clone, home_dir=self.home, runner=fake_runner)
        self.assertEqual(res2["deps_sync"]["status"], "synced")
        self.assertTrue(any("pip" in c for c in calls))

        # 3. --sync-deps triggers pip install even when already up_to_date
        calls.clear()
        res3 = run_update(
            repo_root=self.clone,
            home_dir=self.home,
            sync_deps=True,
            runner=fake_runner,
        )
        self.assertEqual(res3["status"], "up_to_date")
        self.assertFalse(res3["updated"])
        self.assertEqual(res3["deps_sync"]["status"], "synced")
        self.assertTrue(any("pip" in c for c in calls))

        # 4. --skip-deps skips sync even when pyproject.toml changed
        calls.clear()
        self._push_upstream_commit(
            rel_path="pyproject.toml",
            content='[project]\nname = "transfolio"\nversion = "0.1.2"\n',
            message="chore: bump pyproject again",
        )
        res4 = run_update(
            repo_root=self.clone,
            home_dir=self.home,
            skip_deps=True,
            runner=fake_runner,
        )
        self.assertEqual(res4["deps_sync"]["status"], "skipped")
        self.assertFalse(any(c[0] == str(venv_py) for c in calls))

        # 5. Probe failure triggers pip install even if pyproject.toml unchanged
        calls.clear()
        probe_rc[0] = 1
        self._push_upstream_commit(rel_path="other.md", content="x\n", message="docs: other")
        res5 = run_update(repo_root=self.clone, home_dir=self.home, runner=fake_runner)
        self.assertEqual(res5["deps_sync"]["status"], "synced")
        self.assertTrue(any("pip" in c for c in calls))

        # KW_NO_VENV remains authoritative even when --sync-deps is explicit.
        calls.clear()
        with mock.patch.dict(os.environ, {"KW_NO_VENV": "1"}):
            res6 = run_update(repo_root=self.clone, home_dir=self.home, sync_deps=True, runner=fake_runner)
        self.assertEqual(res6["deps_sync"]["status"], "skipped")
        self.assertFalse(any(c[0] == str(venv_py) for c in calls))

        # An install failure preserves the fast-forward commit and allows an explicit retry.
        upstream = self._push_upstream_commit(
            rel_path="pyproject.toml",
            content='[project]\nname = "transfolio"\nversion = "0.1.3"\n',
            message="chore: bump pyproject",
        )
        pip_rc[0] = 1
        with self.assertRaises(WikiError) as ctx:
            run_update(repo_root=self.clone, home_dir=self.home, runner=fake_runner)
        self.assertEqual(ctx.exception.stage, "sync_deps")
        self.assertEqual(ctx.exception.partial_artifacts["new_commit"], upstream)
        self.assertEqual(_run_git(self.clone, ["rev-parse", "HEAD"], env=self.env), upstream)
        pip_rc[0] = 0
        result = run_update(repo_root=self.clone, home_dir=self.home, sync_deps=True, runner=fake_runner)
        self.assertEqual(result["deps_sync"]["status"], "synced")


class TestPackageInstallUpdater(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.non_git = self.root / "installed-pkg"
        self.non_git.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pipx_check_and_upgrade(self) -> None:
        prefix = self.root / "pipx-venv"
        prefix.mkdir()
        (prefix / "pipx_metadata.json").write_text("{}", encoding="utf-8")

        opener = _make_fake_http_opener("9.9.9")
        check_res = run_update(
            check_only=True,
            repo_root=self.non_git,
            sys_prefix=prefix,
            http_opener=opener,
        )
        self.assertEqual(check_res["install_method"], "pipx")
        self.assertEqual(check_res["status"], "update_available")
        self.assertTrue(check_res["update_available"])
        self.assertEqual(check_res["latest_version"], "9.9.9")
        self.assertEqual(check_res["upgrade_command"], "pipx upgrade transfolio")

        ran_cmds: list[list[str]] = []

        def runner(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            ran_cmds.append(cmd)
            if "-c" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "9.9.9\n", "")
            return subprocess.CompletedProcess(cmd, 0, "upgraded\n", "")

        apply_res = run_update(
            repo_root=self.non_git,
            sys_prefix=prefix,
            http_opener=opener,
            runner=runner,
            which_fn=lambda name: f"/usr/bin/{name}",
        )
        self.assertEqual(apply_res["status"], "updated")
        self.assertTrue(apply_res["updated"])
        self.assertEqual(apply_res["new_version"], "9.9.9")
        self.assertEqual(len(ran_cmds), 2)
        self.assertEqual(ran_cmds[0], ["pipx", "upgrade", "transfolio"])
        self.assertIn("importlib.metadata", ran_cmds[1][-1])

    def test_uv_tool_and_pip_upgrades_and_up_to_date(self) -> None:
        uv_prefix = self.root / "uv-tool"
        uv_prefix.mkdir()
        (uv_prefix / "uv-receipt.toml").write_text("", encoding="utf-8")

        ran_cmds: list[list[str]] = []

        def runner(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            ran_cmds.append(cmd)
            if "-c" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "9.9.9\n", "")
            return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

        res_uv = run_update(
            repo_root=self.non_git,
            sys_prefix=uv_prefix,
            http_opener=_make_fake_http_opener("9.9.9"),
            runner=runner,
            which_fn=lambda name: f"/usr/bin/{name}",
        )
        self.assertEqual(res_uv["install_method"], "uv_tool")
        self.assertTrue(res_uv["updated"])
        self.assertEqual(len(ran_cmds), 2)
        self.assertEqual(ran_cmds[0], ["uv", "tool", "upgrade", "transfolio"])
        self.assertIn("importlib.metadata", ran_cmds[1][-1])

        # pip install mode: up_to_date skips runner
        ran_cmds.clear()
        pip_prefix = self.root / "pip-venv"
        pip_prefix.mkdir()
        res_same = run_update(
            repo_root=self.non_git,
            sys_prefix=pip_prefix,
            python_exe="/opt/venv/bin/python",
            http_opener=_make_fake_http_opener(__version__),
            runner=runner,
        )
        self.assertEqual(res_same["install_method"], "pip")
        self.assertEqual(res_same["status"], "up_to_date")
        self.assertFalse(res_same["updated"])
        self.assertEqual(ran_cmds, [])

        # pip install mode uses the running interpreter and avoids importing from the current directory.
        res_pip = run_update(
            repo_root=self.non_git,
            sys_prefix=pip_prefix,
            python_exe="/opt/venv/bin/python",
            http_opener=_make_fake_http_opener("9.9.9"),
            runner=runner,
        )
        self.assertTrue(res_pip["updated"])
        self.assertEqual(len(ran_cmds), 2)
        self.assertEqual(
            ran_cmds[0],
            ["/opt/venv/bin/python", "-P", "-m", "pip", "install", "--upgrade", "transfolio"],
        )
        self.assertEqual(ran_cmds[1][0], "/opt/venv/bin/python")
        self.assertIn("importlib.metadata", ran_cmds[1][-1])

    def test_package_update_reports_installed_version_instead_of_pypi_version(self) -> None:
        for installed_version in (__version__, "8.0.0"):
            with self.subTest(installed_version=installed_version):
                def runner(
                    cmd: list[str], *, version: str = installed_version, **_kw: object
                ) -> subprocess.CompletedProcess[str]:
                    version_output = f"{version}\n" if "-c" in cmd else ""
                    return subprocess.CompletedProcess(cmd, 0, version_output, "")

                result = run_update(
                    repo_root=self.non_git,
                    sys_prefix=self.root / "pip-venv",
                    http_opener=_make_fake_http_opener("9.9.9"),
                    runner=runner,
                )
                self.assertEqual(result["new_version"], installed_version)
                self.assertEqual(result["latest_version"], "9.9.9")
                self.assertEqual(result["updated"], installed_version != __version__)
                self.assertTrue(result["update_available"])

    def test_uvx_check_and_apply_rejection_and_error_cases(self) -> None:
        uvx_prefix = self.root / "cache" / "uv" / "archive-v0" / "hash1"
        opener = _make_fake_http_opener("9.9.9")

        check_res = run_update(
            check_only=True,
            repo_root=self.non_git,
            sys_prefix=uvx_prefix,
            http_opener=opener,
        )
        self.assertEqual(check_res["install_method"], "uvx")
        self.assertTrue(check_res["update_available"])

        unexpected_request = mock.Mock(side_effect=AssertionError("uvx apply should never query PyPI"))
        with self.assertRaises(WikiError) as ctx:
            run_update(
                repo_root=self.non_git,
                sys_prefix=uvx_prefix,
                http_opener=unexpected_request,
            )
        self.assertEqual(ctx.exception.error_code, ErrorCode.INVALID_INPUT)
        self.assertEqual(
            ctx.exception.repair_hints["command"], "uvx --refresh --from transfolio folio ...",
        )
        self.assertEqual(
            check_res["upgrade_command"], "uvx --refresh --from transfolio folio",
        )
        unexpected_request.assert_not_called()

        # --remote / --branch rejected on package installs
        with self.assertRaises(WikiError) as ctx:
            run_update(
                check_only=True,
                remote="origin",
                repo_root=self.non_git,
                sys_prefix=uvx_prefix,
                http_opener=opener,
            )
        self.assertEqual(ctx.exception.error_code, ErrorCode.INVALID_INPUT)

        # PyPI error raises FETCH_FAILED
        with self.assertRaises(WikiError) as ctx:
            run_update(
                check_only=True,
                repo_root=self.non_git,
                sys_prefix=uvx_prefix,
                http_opener=_make_fake_http_opener(error=TimeoutError("timed out")),
            )
        self.assertEqual(ctx.exception.error_code, ErrorCode.FETCH_FAILED)
        self.assertEqual(ctx.exception.stage, "check_pypi")


class TestUpdateCliIntegration(unittest.TestCase):
    def test_cli_update_check_json_and_human_without_vault(self) -> None:
        fake_payload = {
            "install_method": "git",
            "status": "update_available",
            "updated": False,
            "check_only": True,
            "update_available": True,
            "can_fast_forward": True,
            "dirty": False,
            "dirty_count": 0,
            "repo_root": "/tmp/transfolio",
            "branch": "main",
            "remote": "origin",
            "remote_branch": "main",
            "current_version": "0.1.0",
            "current_commit": "aaaaaaa1111111",
            "remote_commit": "bbbbbbb2222222",
            "ahead_count": 0,
            "behind_count": 1,
            "incoming_commits": [{"sha": "bbbbbbb", "subject": "feat(cli): add update"}],
            "note": "User Vaults, notes, attachments, and .venv-asr were not modified.",
        }

        with mock.patch("knowledge_wiki.cli.run_update", return_value=fake_payload) as patched:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["update", "--check"])
            self.assertEqual(rc, 0)
            patched.assert_called_once()
            envelope = json.loads(buf.getvalue())
            self.assertTrue(envelope["ok"])
            self.assertEqual(envelope["command"], "update")
            self.assertEqual(envelope["contract_version"], "1.0")
            self.assertEqual(envelope["data"]["status"], "update_available")

        with mock.patch("knowledge_wiki.cli.run_update", return_value=fake_payload):
            buf_human = io.StringIO()
            with contextlib.redirect_stdout(buf_human):
                rc = cli.main(["update", "--check", "--human"])
            self.assertEqual(rc, 0)
            text = buf_human.getvalue()
            self.assertIn("TransFolio Update Check", text)
            self.assertIn("UPDATE AVAILABLE", text)
            self.assertIn("feat(cli): add update", text)
            self.assertIn("folio update --human", text)


if __name__ == "__main__":
    unittest.main()
