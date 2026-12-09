"""Pure-stdlib self-update engine for Git checkout and package installations."""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .errors import ErrorCode, WikiError
from .installer import (
    CLI_NAME,
    package_root,
    refresh_managed_shims,
    refresh_managed_skills,
)

DEFAULT_PYPI_URL = "https://pypi.org/pypi/transfolio/json"
GIT_TIMEOUT_SECONDS = 30
GIT_FETCH_TIMEOUT_SECONDS = 60
HTTP_TIMEOUT_SECONDS = 15
PKG_UPGRADE_TIMEOUT_SECONDS = 180
MAX_DISPLAY_COMMITS = 20

SAFETY_NOTE = "User Vaults, notes, attachments, and .venv-asr were not modified."

_VERSION_RE = re.compile(
    r"""^\s*v?
    (?:(?P<epoch>\d+)!)?
    (?P<release>\d+(?:\.\d+)*)
    (?:[._-]?(?P<pre_l>alpha|a|beta|b|preview|pre|rc|c)[._-]?(?P<pre_n>\d*))?
    (?:[._-]?(?:(?P<post_l>post|rev|r)[._-]?(?P<post_n>\d*))|-(?P<post_n2>\d+))?
    (?:[._-]?(?P<dev_l>dev)[._-]?(?P<dev_n>\d*))?
    (?:\+(?P<local>[a-z0-9]+(?:[._-][a-z0-9]+)*))?
    \s*$""",
    re.VERBOSE | re.IGNORECASE | re.ASCII,
)

_PRE_STAGE_MAP = {
    "a": 0,
    "alpha": 0,
    "b": 1,
    "beta": 1,
    "c": 2,
    "rc": 2,
    "pre": 2,
    "preview": 2,
}


def detect_install_mode(
    *,
    repo_root: Path | None = None,
    sys_prefix: str | Path | None = None,
) -> str:
    """Detect whether TransFolio is running from a Git checkout or a package manager."""
    root = (repo_root or package_root()).expanduser().resolve()
    if (
        (root / ".git").exists()
        and (root / "pyproject.toml").is_file()
        and (root / "src" / "knowledge_wiki").is_dir()
    ):
        return "git"

    prefix = Path(sys_prefix if sys_prefix is not None else sys.prefix).expanduser().resolve()
    if (prefix / "pipx_metadata.json").is_file():
        return "pipx"
    if (prefix / "uv-receipt.toml").is_file():
        return "uv_tool"

    lower_parts = [part.lower() for part in prefix.parts]
    uv_cache = os.environ.get("UV_CACHE_DIR")
    if any(re.fullmatch(r"environments-v\d+", part) for part in lower_parts) or (
        ("uv" in lower_parts or (uv_cache and prefix.is_relative_to(Path(uv_cache).expanduser().resolve())))
        and any(re.fullmatch(r"archive-v\d+", part) for part in lower_parts)
    ):
        return "uvx"
    if re.fullmatch(r"archive-v\d+", prefix.parent.name):
        # --cache-dir and --no-cache can select a cache with no "uv" path component.
        try:
            config = (prefix / "pyvenv.cfg").read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return "pip"
        if re.search(r"^uv[ \t]*=[ \t]*\S", config, re.MULTILINE):
            return "uvx"
    return "pip"


def parse_version_key(version: str) -> tuple[Any, ...]:
    """Parse a PEP 440-style version string into a comparable sort key."""
    raw = str(version or "").strip()
    match = _VERSION_RE.match(raw)
    if not match:
        cleaned = raw.lstrip("vV")
        parts: list[tuple[int, Any]] = []
        for token in re.split(r"[._-]+", cleaned):
            if not token:
                continue
            if token.isdigit():
                parts.append((1, int(token)))
            else:
                parts.append((0, token.lower()))
        return (0, -1, tuple(parts))

    epoch = int(match.group("epoch") or 0)
    release_list = [int(x) for x in match.group("release").split(".")]
    while release_list and release_list[-1] == 0:
        release_list.pop()
    release = tuple(release_list)

    pre_l = match.group("pre_l")
    post_l = match.group("post_l")
    post_n2 = match.group("post_n2")
    dev_l = match.group("dev_l")

    has_pre = pre_l is not None
    has_post = post_l is not None or post_n2 is not None
    has_dev = dev_l is not None

    if has_pre:
        pre_stage = _PRE_STAGE_MAP[pre_l.lower()]
        pre_num = int(match.group("pre_n") or 0)
        pre_key = (0, pre_stage, pre_num)
    elif has_dev and not has_post:
        pre_key = (-1, 0, 0)
    else:
        pre_key = (1, 0, 0)

    if has_post:
        post_num = int((match.group("post_n") if post_l is not None else post_n2) or 0)
        post_key = (1, post_num)
    else:
        post_key = (0, 0)

    if has_dev:
        dev_num = int(match.group("dev_n") or 0)
        dev_key = (0, dev_num)
    else:
        dev_key = (1, 0)

    local = match.group("local")
    local_key = tuple(
        (1, int(part)) if part.isdigit() else (0, part.lower())
        for part in re.split(r"[._-]", local)
    ) if local else ()
    return (1, epoch, release, pre_key, post_key, dev_key, local_key)


def compare_versions(v1: str, v2: str) -> int:
    """Compare two version strings, returning -1 if v1 < v2, 0 if equal, 1 if v1 > v2."""
    k1 = parse_version_key(v1)
    k2 = parse_version_key(v2)
    if k1 < k2:
        return -1
    if k1 > k2:
        return 1
    return 0


def _read_disk_version(repo_root: Path) -> str:
    """Read project.version from pyproject.toml on disk, falling back to __version__."""
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            project = data.get("project")
            if isinstance(project, dict):
                ver = str(project.get("version") or "").strip()
                if ver:
                    return ver
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return __version__


def _default_runner(
    cmd: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: int | float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        timeout=timeout,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )


def _project_venv_python(repo_root: Path) -> Path | None:
    venv = repo_root / ".venv"
    config = venv / "pyvenv.cfg"
    python = venv / "bin" / "python"
    if (
        venv.is_symlink()
        or config.is_symlink()
        or python.parent.is_symlink()
        or not config.is_file()
        or not python.is_file()
    ):
        return None
    return python


def _sync_venv_deps(
    repo_root: Path,
    *,
    pyproject_changed: bool = False,
    force: bool = False,
    skip_deps: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    progress_fn: Callable[[str], None] | None = None,
    partial_artifacts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synchronize optional dependencies in project-local .venv when needed."""
    if skip_deps:
        return {"status": "skipped", "reason": "skipped via --skip-deps"}
    if os.environ.get("KW_NO_VENV", "").strip() == "1":
        return {"status": "skipped", "reason": "skipped via KW_NO_VENV=1"}

    venv_py = _project_venv_python(repo_root)
    if venv_py is None:
        return {"status": "skipped", "reason": "project-local .venv not found"}

    reason = ""
    needs_sync = False
    if force:
        needs_sync = True
        reason = "forced via --sync-deps"
    elif pyproject_changed:
        needs_sync = True
        reason = "pyproject.toml changed"
    else:
        try:
            probe = runner(
                [str(venv_py), "-I", "-B", "-c", "import pypdf, trafilatura, yt_dlp"],
                cwd=str(repo_root),
                timeout=GIT_TIMEOUT_SECONDS,
            )
            if probe.returncode != 0:
                needs_sync = True
                reason = "managed dependencies missing in .venv"
        except (subprocess.TimeoutExpired, OSError):
            needs_sync = True
            reason = "managed dependency probe failed"

    if not needs_sync:
        return {
            "status": "up_to_date",
            "reason": "pyproject.toml unchanged and managed dependencies present",
            "python": str(venv_py),
        }

    if progress_fn:
        progress_fn(f"Syncing project .venv dependencies ({reason})...")

    repair = {
        "action": "Inspect project .venv, then retry with `folio update --sync-deps` or `--skip-deps`.",
    }
    try:
        prefix_proc = runner(
            [str(venv_py), "-I", "-B", "-c", "import sys; print(sys.prefix)"],
            cwd=str(repo_root),
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            "Unable to verify the project-local .venv interpreter before syncing.",
            stage="sync_deps",
            repair_hints=repair,
            partial_artifacts=partial_artifacts or {},
        ) from exc
    if prefix_proc.returncode != 0 or prefix_proc.stdout.strip() != str(repo_root / ".venv"):
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "The project .venv interpreter points outside the project .venv.",
            stage="sync_deps",
            repair_hints=repair,
            partial_artifacts=partial_artifacts or {},
        )

    cmd = [
        str(venv_py),
        "-I",
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "-q",
        "-e",
        str(repo_root),
    ]
    pip_env = {
        key: value for key, value in os.environ.items()
        if key not in {"PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_USER", "PIP_PYTHON", "PIP_SRC"}
    }
    pip_env.update(PIP_CONFIG_FILE=os.devnull, PIP_NO_INPUT="1")
    try:
        proc = runner(
            cmd,
            cwd=str(repo_root),
            env=pip_env,
            timeout=PKG_UPGRADE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            f"Timed out syncing .venv dependencies after {PKG_UPGRADE_TIMEOUT_SECONDS}s.",
            stage="sync_deps",
            repair_hints=repair,
            partial_artifacts=partial_artifacts or {},
        ) from exc
    except OSError as exc:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            "Failed to run pip in project .venv.",
            stage="sync_deps",
            repair_hints=repair,
            partial_artifacts=partial_artifacts or {},
        ) from exc

    if proc.returncode != 0:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            f"Failed to sync project .venv dependencies (pip exit {proc.returncode}).",
            stage="sync_deps",
            repair_hints=repair,
            partial_artifacts=partial_artifacts or {},
        )

    return {
        "status": "synced",
        "reason": reason,
        "python": str(venv_py),
    }


def _fetch_pypi_latest_version(
    pypi_url: str,
    *,
    http_opener: Callable[..., Any] | None = None,
) -> str:
    opener = http_opener or urllib.request.urlopen
    req = urllib.request.Request(
        pypi_url,
        headers={
            "User-Agent": f"transfolio/{__version__}",
            "Accept": "application/json",
        },
    )
    try:
        with opener(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            raw = resp.read()
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        payload = json.loads(text)
        info = payload.get("info") if isinstance(payload, dict) else None
        version = str(info.get("version") or "").strip() if isinstance(info, dict) else ""
        if not _VERSION_RE.fullmatch(version):
            raise ValueError("PyPI response missing a valid info.version")
        return version
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, TypeError) as exc:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            "Failed to query valid PyPI release metadata.",
            stage="check_pypi",
            repair_hints={
                "action": "Check network connectivity and retry `folio update --check`.",
            },
        ) from exc


_GIT_REPOSITORY_ENV = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
}

_GIT_OPERATION_MARKERS = (
    "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
    "rebase-merge", "rebase-apply", "sequencer", "BISECT_START",
)

_LOCAL_INSTALL_PATHS = (".venv", ".venv-asr", ".asr-runtime", "vault", "attachments")


def _run_git_update(
    *,
    root: Path,
    home: Path,
    target_bin: Path,
    check_only: bool,
    remote: str | None,
    branch: str | None,
    skip_deps: bool,
    sync_deps: bool,
    python_exe: str | None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
    which_fn: Callable[[str], str | None],
    progress_fn: Callable[[str], None] | None,
) -> dict[str, Any]:
    git_exe = which_fn("git")
    if not git_exe:
        raise WikiError(
            ErrorCode.GIT_UNAVAILABLE,
            "Git executable not found in PATH.",
            stage="preflight",
            repair_hints={"action": "Install Git and ensure it is available in PATH."},
        )

    git_env = {key: value for key, value in os.environ.items() if key not in _GIT_REPOSITORY_ENV}
    git_env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
    )

    def git(
        args: list[str],
        *,
        stage: str = "preflight",
        timeout: int = GIT_TIMEOUT_SECONDS,
        git_dir: Path | None = None,
        allowed_codes: tuple[int, ...] = (0,),
    ) -> str:
        error_code = {
            "preflight": ErrorCode.GIT_UNAVAILABLE,
            "merge": ErrorCode.GIT_DIRTY_CONFLICT,
        }.get(stage, ErrorCode.FETCH_FAILED)
        hints = (
            {"action": "Verify the configured Git remote, branch, credentials and network access."}
            if stage == "fetch" else {}
        )
        options = [
            "-c", "core.fsmonitor=false",
            "-c", f"core.hooksPath={os.devnull}",
            "-c", "submodule.recurse=false",
        ]
        if git_dir is not None:
            options.append(f"--git-dir={git_dir}")
        try:
            proc = run_cmd(
                [git_exe, *options, *args], cwd=str(root), env=git_env, timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise WikiError(
                error_code, f"git {args[0]} timed out after {timeout}s.", stage=stage, repair_hints=hints,
            ) from exc
        except OSError as exc:
            raise WikiError(
                error_code, f"Unable to run git {args[0]}.", stage=stage, repair_hints=hints,
            ) from exc
        if proc.returncode not in allowed_codes:
            raise WikiError(
                error_code,
                f"git {args[0]} failed (exit {proc.returncode}).",
                stage=stage,
                repair_hints=hints,
            )
        return proc.stdout.strip()

    checkout = git(["rev-parse", "--show-toplevel"])
    if Path(checkout).resolve() != root:
        raise WikiError(
            ErrorCode.GIT_UNAVAILABLE,
            "Git did not resolve to the TransFolio checkout.",
            stage="preflight",
        )

    def active_branch() -> str | None:
        return git(["symbolic-ref", "--quiet", "--short", "HEAD"], allowed_codes=(0, 1)) or None

    def working_tree_status() -> list[str]:
        return git([
            "status", "--porcelain=v1", "--untracked-files=normal", "--ignore-submodules=none",
        ]).splitlines()

    def git_paths(*names: str) -> list[Path]:
        args = ["rev-parse", "--path-format=absolute"]
        for name in names:
            args.extend(["--git-path", name])
        return [Path(line) for line in git(args).splitlines()]

    def check_operation() -> None:
        if any(path.exists() for path in git_paths(*_GIT_OPERATION_MARKERS)):
            raise WikiError(
                ErrorCode.GIT_DIRTY_CONFLICT,
                "A Git operation is in progress; finish it before updating.",
                stage="preflight",
            )

    current_version = _read_disk_version(root)
    current_commit = git(["rev-parse", "--verify", "HEAD"])
    current_branch = active_branch()
    dirty_lines = working_tree_status()
    if not check_only:
        check_operation()
        if dirty_lines:
            raise WikiError(
                ErrorCode.GIT_DIRTY_CONFLICT,
                f"Repository has {len(dirty_lines)} uncommitted change(s); refusing to update.",
                stage="preflight",
                repair_hints={
                    "action": "Commit or stash local changes before running the update.",
                    "dirty_files": dirty_lines[:10],
                },
            )

    up_remote = up_ref = ""
    if current_branch:
        upstream = git([
            "for-each-ref", "--format=%(upstream:remotename)%00%(upstream:remoteref)",
            f"refs/heads/{current_branch}",
        ])
        up_remote, _, up_ref = upstream.partition("\x00")

    remotes = git(["remote"]).splitlines()
    target_remote = remote or up_remote
    if not target_remote or (target_remote == "." and remote is None):
        if "origin" in remotes:
            target_remote = "origin"
        elif len(remotes) == 1:
            target_remote = remotes[0]
        else:
            raise WikiError(
                ErrorCode.INVALID_INPUT,
                "Unable to determine Git remote to update from.",
                stage="resolve_remote",
                repair_hints={"action": "Pass --remote or configure an upstream tracking branch."},
            )
    if target_remote not in remotes:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            "The requested Git remote is not configured for the checkout.",
            stage="fetch",
            repair_hints={"remotes": remotes},
        )

    target_branch = branch or (up_ref.removeprefix("refs/heads/") if up_ref.startswith("refs/heads/") else current_branch)
    if not target_branch:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "Repository is in detached HEAD state and no target branch could be inferred.",
            stage="resolve_branch",
            repair_hints={"action": "Check out a branch or pass --branch."},
        )
    target_ref = f"refs/heads/{target_branch}"
    try:
        git(["check-ref-format", target_ref], stage="resolve_branch")
    except WikiError as exc:
        raise WikiError(
            ErrorCode.INVALID_INPUT, "Invalid Git branch name.", stage="resolve_branch",
        ) from exc

    if progress_fn:
        progress_fn(f"Checking updates from {target_remote}/{target_branch}...")

    def inspect(remote_commit: str, git_dir: Path | None = None) -> tuple[int, int, list[dict[str, str]]]:
        count_output = git([
            "rev-list", "--left-right", "--count", f"{current_commit}...{remote_commit}",
        ], stage="inspect", git_dir=git_dir)
        try:
            ahead, behind = map(int, count_output.split())
        except ValueError as exc:
            raise WikiError(
                ErrorCode.FETCH_FAILED, "Unexpected Git commit count.", stage="inspect",
            ) from exc
        log_output = git([
            "log", f"--max-count={MAX_DISPLAY_COMMITS}", "--format=%h%x09%s",
            f"{current_commit}..{remote_commit}",
        ], stage="inspect", git_dir=git_dir) if behind else ""
        commits = []
        for line in log_output.splitlines():
            sha, _, subject = line.partition("\t")
            commits.append({"sha": sha, "subject": subject.strip()})
        return ahead, behind, commits

    fetch_options = [
        "fetch", "--no-tags", "--no-prune", "--no-prune-tags", "--no-auto-maintenance",
        "--no-write-commit-graph", "--no-recurse-submodules", "--refmap=",
    ]
    if check_only:
        # Keep fetched objects, refs, shallow boundaries and FETCH_HEAD out of the checkout.
        # Alternates let the temporary repository read the existing object history.
        remote_url = git(["remote", "get-url", "--", target_remote], stage="fetch")
        objects, shallow = git_paths("objects", "shallow")
        object_format = git(["rev-parse", "--show-object-format"])
        try:
            with tempfile.TemporaryDirectory(prefix="transfolio-update-") as tmp:
                scratch = Path(tmp) / "git"
                git([
                    "init", "--bare", "--template=", f"--object-format={object_format}", str(scratch),
                ], stage="fetch")
                (scratch / "objects" / "info" / "alternates").write_text(
                    f"{objects}\n", encoding="utf-8",
                )
                if shallow.is_file():
                    shutil.copyfile(shallow, scratch / "shallow")
                git(
                    [*fetch_options, "--update-shallow", "--", remote_url, target_ref],
                    git_dir=scratch, stage="fetch", timeout=GIT_FETCH_TIMEOUT_SECONDS,
                )
                remote_commit = git(
                    ["rev-parse", "--verify", "FETCH_HEAD^{commit}"], git_dir=scratch, stage="fetch",
                )
                ahead_count, behind_count, incoming_commits = inspect(remote_commit, scratch)
        except OSError as exc:
            raise WikiError(
                ErrorCode.FETCH_FAILED, "Unable to use a temporary Git repository.", stage="fetch",
            ) from exc
    else:
        # Pin the advertised commit before fetching, so concurrent fetches cannot replace it.
        advertised = git(
            ["ls-remote", "--exit-code", "--refs", "--", target_remote, target_ref],
            stage="fetch", timeout=GIT_FETCH_TIMEOUT_SECONDS,
        )
        remote_commit, _, advertised_ref = advertised.partition("\t")
        if advertised_ref != target_ref or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", remote_commit):
            raise WikiError(
                ErrorCode.FETCH_FAILED, "Unable to identify the selected remote commit.", stage="fetch",
            )
        git(
            [*fetch_options, "--no-write-fetch-head", "--", target_remote, remote_commit],
            stage="fetch", timeout=GIT_FETCH_TIMEOUT_SECONDS,
        )
        ahead_count, behind_count, incoming_commits = inspect(remote_commit)

    if ahead_count and behind_count:
        status = "diverged"
    elif ahead_count:
        status = "ahead"
    elif behind_count:
        status = "update_available"
    else:
        status = "up_to_date"

    summary = {
        "install_method": "git",
        "status": status,
        "updated": False,
        "check_only": check_only,
        "update_available": bool(behind_count),
        "repo_root": str(root),
        "branch": current_branch,
        "remote": target_remote,
        "remote_branch": target_branch,
        "current_version": current_version,
        "current_commit": current_commit,
        "remote_commit": remote_commit,
        "ahead_count": ahead_count,
        "behind_count": behind_count,
        "note": SAFETY_NOTE,
    }
    if check_only:
        return {
            **summary,
            "can_fast_forward": status == "update_available" and not dirty_lines,
            "dirty": bool(dirty_lines),
            "dirty_count": len(dirty_lines),
            "incoming_commits": incoming_commits,
        }

    if status == "diverged":
        raise WikiError(
            ErrorCode.GIT_DIRTY_CONFLICT,
            "Local branch has diverged from remote and cannot fast-forward.",
            stage="merge",
            repair_hints={"ahead_count": ahead_count, "behind_count": behind_count},
        )

    updated = status == "update_available"
    pyproject_changed = False
    if updated:
        # Inspect the already fetched trees before changing HEAD.
        changed_paths = git([
            "diff", "--name-only", "--no-ext-diff", "--no-textconv",
            current_commit, remote_commit, "--", "pyproject.toml",
            *(f":(icase){path}" for path in _LOCAL_INSTALL_PATHS),
        ], stage="inspect").splitlines()
        if any(path != "pyproject.toml" for path in changed_paths):
            raise WikiError(
                ErrorCode.GIT_DIRTY_CONFLICT,
                "The remote update modifies a reserved local installation path.",
                stage="merge",
            )
        pyproject_changed = "pyproject.toml" in changed_paths
        check_operation()
        if (
            git(["rev-parse", "--verify", "HEAD"]) != current_commit
            or active_branch() != current_branch
            or working_tree_status()
        ):
            raise WikiError(
                ErrorCode.GIT_DIRTY_CONFLICT,
                "The working tree or checked-out branch changed during the update check.",
                stage="merge",
            )
        if progress_fn:
            progress_fn(f"Fast-forwarding {current_commit[:7]} -> {remote_commit[:7]} ({behind_count} commit(s))...")
        git(
            ["merge", "--ff-only", "--no-overwrite-ignore", "--no-autostash", remote_commit],
            stage="merge",
        )
        if git(["rev-parse", "--verify", "HEAD"], stage="merge") != remote_commit:
            raise WikiError(
                ErrorCode.GIT_DIRTY_CONFLICT,
                "Git HEAD changed during the update. Inspect the checkout and retry.",
                stage="merge",
            )

    new_commit = remote_commit if updated else current_commit
    new_version = _read_disk_version(root) if updated else current_version
    artifacts = {"previous_commit": current_commit, "new_commit": new_commit, "new_version": new_version}
    deps_sync = _sync_venv_deps(
        root,
        pyproject_changed=pyproject_changed,
        force=sync_deps,
        skip_deps=skip_deps,
        runner=run_cmd,
        progress_fn=progress_fn,
        partial_artifacts=artifacts if updated else None,
    )

    venv_py = None if os.environ.get("KW_NO_VENV", "").strip() == "1" else _project_venv_python(root)
    shim_python = python_exe or (str(venv_py) if venv_py else sys.executable)
    try:
        shims_refresh = refresh_managed_shims(
            bin_dir=target_bin, python_exe=shim_python, src_dir=root / "src",
        )
        skills_refresh = refresh_managed_skills(home_dir=home, skills_src_root=root / "skills")
    except OSError as exc:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "Unable to refresh managed launchers or skills.",
            stage="refresh_installation",
            repair_hints={"action": "Check write access to managed launchers and skills, then retry."},
            partial_artifacts=artifacts if updated else {},
        ) from exc

    if updated:
        summary.pop("current_version")
        summary.pop("current_commit")
    return {
        **summary,
        **artifacts,
        "status": "updated" if updated else status,
        "updated": updated,
        "update_available": False,
        "previous_version": current_version,
        "applied_commits": incoming_commits,
        "deps_sync": deps_sync,
        "shims_refresh": shims_refresh,
        "skills_refresh": skills_refresh,
    }


def _run_package_update(
    *,
    install_method: str,
    check_only: bool,
    remote: str | None,
    branch: str | None,
    sys_prefix: Path,
    python_exe: str | None,
    pypi_url: str,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
    http_opener: Callable[..., Any] | None,
    which_fn: Callable[[str], str | None],
    progress_fn: Callable[[str], None] | None,
) -> dict[str, Any]:
    if remote or branch:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "--remote and --branch are only supported for Git checkout installations.",
            stage="preflight",
        )

    if install_method == "uvx" and not check_only:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "Cannot self-update an ephemeral `uvx` environment in place.",
            stage="preflight",
            repair_hints={
                "command": "uvx --refresh --from transfolio folio ...",
                "action": "Use `uvx --refresh --from transfolio folio ...` or install persistently.",
            },
        )

    python = python_exe or sys.executable
    upgrade_env = {**os.environ, "PIP_NO_INPUT": "1"}
    if install_method == "pipx":
        package = "transfolio"
        if sys_prefix.parent.name == "venvs":
            upgrade_env["PIPX_HOME"] = str(sys_prefix.parent.parent)
            package = sys_prefix.name
        upgrade_cmd = ["pipx", "upgrade", package]
        if package.startswith("-"):
            upgrade_cmd.insert(2, "--")
    elif install_method == "uv_tool":
        if sys_prefix.name == "transfolio":
            upgrade_env["UV_TOOL_DIR"] = str(sys_prefix.parent)
        upgrade_cmd = ["uv", "tool", "upgrade", "transfolio"]
    elif install_method == "uvx":
        upgrade_cmd = ["uvx", "--refresh", "--from", "transfolio", CLI_NAME]
    else:
        upgrade_env.pop("PYTHONPATH", None)
        upgrade_env.pop("PIP_PYTHON", None)
        upgrade_cmd = [python, "-P", "-m", "pip", "install", "--upgrade", "transfolio"]

    upgrade_cmd_str = shlex.join(upgrade_cmd)

    if progress_fn:
        progress_fn(f"Checking latest TransFolio release on PyPI ({install_method})...")

    latest_version = _fetch_pypi_latest_version(pypi_url, http_opener=http_opener)
    try:
        current_version = importlib.metadata.version("transfolio")
    except importlib.metadata.PackageNotFoundError:
        current_version = __version__
    cmp = compare_versions(current_version, latest_version)
    if cmp < 0:
        status = "update_available"
    elif cmp == 0:
        status = "up_to_date"
    else:
        status = "ahead"

    if check_only:
        return {
            "install_method": install_method,
            "status": status,
            "updated": False,
            "check_only": True,
            "update_available": cmp < 0,
            "current_version": current_version,
            "latest_version": latest_version,
            "upgrade_command": upgrade_cmd_str,
            "note": SAFETY_NOTE,
        }

    if status in ("up_to_date", "ahead"):
        return {
            "install_method": install_method,
            "status": status,
            "updated": False,
            "check_only": False,
            "update_available": False,
            "current_version": current_version,
            "previous_version": current_version,
            "new_version": current_version,
            "latest_version": latest_version,
            "upgrade_command": upgrade_cmd_str,
            "note": SAFETY_NOTE,
        }

    if install_method in ("pipx", "uv_tool"):
        exe_name = "pipx" if install_method == "pipx" else "uv"
        if not which_fn(exe_name):
            raise WikiError(
                ErrorCode.INVALID_INPUT,
                f"Required package manager `{exe_name}` was not found in PATH.",
                stage="preflight",
                repair_hints={
                    "command": upgrade_cmd_str,
                    "action": f"Install `{exe_name}` or run `{upgrade_cmd_str}` manually.",
                },
            )

    if progress_fn:
        progress_fn(f"Upgrading TransFolio {current_version} -> {latest_version} via {install_method}...")

    try:
        proc = run_cmd(upgrade_cmd, env=upgrade_env, timeout=PKG_UPGRADE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            f"Timed out upgrading TransFolio after {PKG_UPGRADE_TIMEOUT_SECONDS}s.",
            stage="upgrade",
            repair_hints={"command": upgrade_cmd_str},
        ) from exc
    except OSError as exc:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            "Failed to execute the package manager.",
            stage="upgrade",
            repair_hints={"command": upgrade_cmd_str},
        ) from exc

    if proc.returncode != 0:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            f"Package upgrade failed (exit {proc.returncode}).",
            stage="upgrade",
            repair_hints={"command": upgrade_cmd_str},
        )

    try:
        verify_env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        installed = run_cmd(
            [python, "-P", "-B", "-c", 'from importlib.metadata import version; print(version("transfolio"))'],
            env=verify_env,
            timeout=GIT_TIMEOUT_SECONDS,
        )
        new_version = installed.stdout.strip()
        if installed.returncode or not _VERSION_RE.fullmatch(new_version):
            raise ValueError("Missing installed TransFolio version")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            "Package manager finished but the installed version could not be verified.",
            stage="verify_installation",
            repair_hints={"action": "Inspect the package manager's installation and retry."},
            partial_artifacts={"previous_version": current_version},
        ) from exc

    version_change = compare_versions(new_version, current_version)
    if version_change < 0:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            "The package manager installed an earlier TransFolio version.",
            stage="verify_installation",
            repair_hints={"action": "Inspect the package manager's index and version constraints."},
            partial_artifacts={"previous_version": current_version, "new_version": new_version},
        )

    updated = version_change > 0
    return {
        "install_method": install_method,
        "status": "updated" if updated else "update_available",
        "updated": updated,
        "check_only": False,
        "update_available": compare_versions(new_version, latest_version) < 0,
        "current_version": new_version,
        "previous_version": current_version,
        "new_version": new_version,
        "latest_version": latest_version,
        "upgrade_command": upgrade_cmd_str,
        "note": SAFETY_NOTE if updated else "The package manager kept the installed version.",
    }


def run_update(
    *,
    check_only: bool = False,
    remote: str | None = None,
    branch: str | None = None,
    skip_deps: bool = False,
    sync_deps: bool = False,
    home_dir: Path | None = None,
    bin_dir: Path | None = None,
    repo_root: Path | None = None,
    sys_prefix: str | Path | None = None,
    python_exe: str | None = None,
    pypi_url: str = DEFAULT_PYPI_URL,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    http_opener: Callable[..., Any] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    progress_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Check for or apply a safe TransFolio update without touching any user Vault."""
    if skip_deps and sync_deps:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "--skip-deps and --sync-deps cannot be used together.",
            stage="preflight",
        )

    root = (repo_root or package_root()).expanduser().resolve()
    home = (home_dir or Path.home()).expanduser().resolve()
    target_bin = (bin_dir or (home / ".local" / "bin")).expanduser().resolve()
    run_cmd = runner or _default_runner

    install_method = detect_install_mode(repo_root=root, sys_prefix=sys_prefix)
    if install_method == "git":
        return _run_git_update(
            root=root,
            home=home,
            target_bin=target_bin,
            check_only=check_only,
            remote=remote,
            branch=branch,
            skip_deps=skip_deps,
            sync_deps=sync_deps,
            python_exe=python_exe,
            run_cmd=run_cmd,
            which_fn=which_fn,
            progress_fn=progress_fn,
        )

    return _run_package_update(
        install_method=install_method,
        check_only=check_only,
        remote=remote,
        branch=branch,
        sys_prefix=Path(sys_prefix if sys_prefix is not None else sys.prefix).expanduser().resolve(),
        python_exe=python_exe,
        pypi_url=pypi_url,
        run_cmd=run_cmd,
        http_opener=http_opener,
        which_fn=which_fn,
        progress_fn=progress_fn,
    )
