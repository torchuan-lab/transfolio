"""Interactive zero-dependency installer, environment doctor, and clean uninstaller."""

from __future__ import annotations

import contextlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse

from .asr import DEFAULT_ASR_ENDPOINT, read_vault_asr_config
from .errors import ErrorCode, WikiError
from .hardware import probe_hardware, recommend_tier
from .model_client import inspect_omlx_install, read_omlx_settings_hint
from .privacy import is_loopback_url
from .setup_wizard import (
    collect_setup_plan,
    detect_existing_vault,
    parse_agent_selection,
)
from .vault import (
    check_git_author,
    init_vault,
    inspect_vault_format,
    load_vault,
    read_preferred_language,
    run_git,
    write_preferred_language,
    write_user_default_vault,
)

MANAGED_SHIM_MARKER = "# managed-by: knowledge-wiki"
MCP_SERVER_NAME = "knowledge-wiki"
CLI_NAME = "folio"
LEGACY_CLI_NAMES = ("wiki", "transfolio")
CLI_NAMES = (CLI_NAME, *LEGACY_CLI_NAMES)
FOLIO_LAUNCH_FAILED = "Unable to run `folio --help`. Existing launchers were preserved."

SKILL_MAP: tuple[tuple[str, str], ...] = (
    ("knowledge-wiki-capture", "capture"),
    ("knowledge-wiki-briefing", "briefing"),
    ("knowledge-wiki-digest", "digest"),
    ("knowledge-wiki-llm-wiki", "llm-wiki"),
)

AGENT_SKILL_ROOTS: tuple[tuple[str, str], ...] = (
    ("Agents (shared ~/.agents/skills)", ".agents/skills"),
    ("Codex (~/.codex/skills)", ".codex/skills"),
    ("Claude Code (~/.claude/skills)", ".claude/skills"),
    ("Pi (~/.pi/agent/skills)", ".pi/agent/skills"),
)

_AGENT_SKILL_DETECTORS: dict[str, tuple[str, str | None]] = {
    ".agents/skills": (".agents", None),
    ".codex/skills": (".codex", "codex"),
    ".claude/skills": (".claude", "claude"),
    ".pi/agent/skills": (".pi", "pi"),
}


def _agent_cli_available(cli_name: str | None) -> bool:
    return bool(cli_name and shutil.which(cli_name))


def package_root() -> Path:
    """Return the root directory of the TransFolio package."""
    return Path(__file__).resolve().parents[2]


def bundled_skills_root() -> Path:
    """Return the skills directory from a source checkout or bundled wheel package."""
    checkout = (package_root() / "skills").resolve()
    if (checkout / "capture" / "SKILL.md").is_file():
        return checkout
    packaged = (Path(__file__).resolve().parent / "_skills").resolve()
    if (packaged / "capture" / "SKILL.md").is_file():
        return packaged
    return checkout


_SKILL_SUBDIRS = frozenset(subdir for _, subdir in SKILL_MAP)
_MANAGED_CHECKOUT_DIR_NAMES = frozenset({"transfolio", "knowledge-wiki"})


def _is_packaged_skill_link(link: Path, subdir: str | None = None) -> bool:
    """Return True if a symlink points to any packaged knowledge_wiki/_skills/<subdir> target."""
    if not link.is_symlink():
        return False
    try:
        raw = Path(os.readlink(link))
    except OSError:
        return False
    parts = raw.parts
    if len(parts) < 3 or parts[-3:-1] != ("knowledge_wiki", "_skills"):
        return False
    if parts[-1] not in _SKILL_SUBDIRS:
        return False
    return subdir is None or parts[-1] == subdir


def _is_transfolio_checkout_skill_link(link: Path, subdir: str | None = None) -> bool:
    """Return True if a symlink points to a TransFolio source checkout's skills/<subdir>."""
    if not link.is_symlink():
        return False
    try:
        raw = Path(os.readlink(link))
    except OSError:
        return False
    candidate = raw if raw.is_absolute() else (link.parent / raw)
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        resolved = Path(os.path.normpath(str(candidate)))
    if resolved.parent.name != "skills":
        return False
    if resolved.name not in _SKILL_SUBDIRS:
        return False
    if subdir is not None and resolved.name != subdir:
        return False
    repo_root = resolved.parent.parent
    if (
        (repo_root / "src" / "knowledge_wiki" / "installer.py").is_file()
        and (repo_root / "pyproject.toml").is_file()
    ):
        return True
    # Also migrate/clean dangling symlinks left behind after a deleted TransFolio checkout.
    return (not resolved.exists()) and repo_root.name.lower() in _MANAGED_CHECKOUT_DIR_NAMES


def _use_color() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _style(text: str, code: str) -> str:
    if not _use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


def _check_tcp_port(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _detect_obsidian() -> bool:
    if platform.system() == "Darwin":
        return Path("/Applications/Obsidian.app").exists() or shutil.which("obsidian") is not None
    return shutil.which("obsidian") is not None


def _obsidian_config_path(home: Path) -> Path:
    if platform.system() == "Darwin":
        return home / "Library" / "Application Support" / "obsidian" / "obsidian.json"
    return home / ".config" / "obsidian" / "obsidian.json"


def is_vault_registered_in_obsidian(vault_path: Path, *, home_dir: Path | None = None) -> bool:
    """Return True if vault_path is already registered in Obsidian's obsidian.json."""
    home = (home_dir or Path.home()).expanduser().resolve()
    cfg_path = _obsidian_config_path(home)
    if not cfg_path.is_file():
        return False
    try:
        import json

        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        vaults = data.get("vaults", {})
        if not isinstance(vaults, dict):
            return False
        target = vault_path.expanduser().resolve()
        for entry in vaults.values():
            if isinstance(entry, dict) and entry.get("path"):
                if Path(str(entry["path"])).expanduser().resolve() == target:
                    return True
    except (OSError, ValueError):
        return False
    return False


def default_vault_path(cwd: Path | None = None) -> Path:
    """Return the default Vault path (./vault under the current working directory)."""
    return (cwd or Path.cwd()).expanduser().resolve() / "vault"


def default_attachments_path(vault_path: Path) -> Path:
    """Return a clean companion attachments directory for a given Vault path."""
    if vault_path.name == "vault":
        return vault_path.parent / "attachments"
    return vault_path.parent / f"{vault_path.name}-attachments"


def _codex_mcp_entry(home: Path) -> dict[str, Any] | None:
    """Read-only lookup of [mcp_servers.knowledge-wiki] in <home>/.codex/config.toml."""
    cfg_path = home / ".codex" / "config.toml"
    if not cfg_path.is_file():
        return None
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    servers = data.get("mcp_servers")
    if isinstance(servers, dict):
        entry = servers.get(MCP_SERVER_NAME)
        if isinstance(entry, dict):
            return entry
    return None


def _claude_mcp_entry(home: Path) -> dict[str, Any] | None:
    """Read-only lookup of mcpServers['knowledge-wiki'] in <home>/.claude.json."""
    cfg_path = home / ".claude.json"
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    servers = data.get("mcpServers")
    if isinstance(servers, dict):
        entry = servers.get(MCP_SERVER_NAME)
        if isinstance(entry, dict):
            return entry
    return None


def _is_managed_mcp_entry(entry: dict[str, Any] | None) -> bool:
    """Return True if an MCP config entry points to Knowledge Wiki's `mcp` server."""
    if not isinstance(entry, dict):
        return False
    cmd = str(entry.get("command") or "")
    args = entry.get("args")
    args_list = [str(a) for a in args] if isinstance(args, list) else []
    if "mcp" not in args_list:
        return False
    path = Path(cmd)
    return (
        path.name in LEGACY_CLI_NAMES
        or (
            path.name == CLI_NAME
            and path.is_absolute()
            and (_is_checkout_shim(path, package_root() / "src") or _is_folio_console_script(path))
        )
        or (path.name.startswith("python") and "knowledge_wiki" in args_list)
    )


def _agent_cli_env(home: Path) -> dict[str, str]:
    """Build subprocess env pinned to `home` so tests and installs stay isolated."""
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["CODEX_HOME"] = str(home / ".codex")
    return env


def _detect_mcp_clients(home: Path) -> list[dict[str, Any]]:
    """Inspect supported Agent CLIs and whether the knowledge-wiki MCP server is registered."""
    codex_path = shutil.which("codex")
    claude_path = shutil.which("claude")
    codex_entry = _codex_mcp_entry(home)
    claude_entry = _claude_mcp_entry(home)
    return [
        {
            "id": "codex",
            "label": "Codex CLI",
            "cli_available": codex_path is not None,
            "cli_path": codex_path,
            "registered": codex_entry is not None,
            "managed": _is_managed_mcp_entry(codex_entry),
        },
        {
            "id": "claude",
            "label": "Claude Code",
            "cli_available": claude_path is not None,
            "cli_path": claude_path,
            "registered": claude_entry is not None,
            "managed": _is_managed_mcp_entry(claude_entry),
        },
    ]


def register_mcp_servers(
    client_ids: list[str],
    *,
    home_dir: Path | None = None,
    folio_bin: Path | None = None,
    python_exe: str | None = None,
    src_dir: Path | None = None,
    mcp_profile: str = "bridge",
    vault_path: Path | None = None,
) -> dict[str, Any]:
    """Register the local `folio mcp` stdio server with selected Agent CLIs (Codex / Claude Code)."""
    from .mcp_server import MCP_PROFILES
    if mcp_profile not in MCP_PROFILES:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Unknown MCP profile: {mcp_profile}", repair_hints={"allowed_profiles": ["bridge", "reader", "full"]})
    home = (home_dir or Path.home()).expanduser().resolve()
    resolved_src = (src_dir or (package_root() / "src")).resolve()
    resolved_py = python_exe or sys.executable
    resolved_vault = vault_path.expanduser().resolve() if vault_path is not None else None
    vault_args = ["--vault", str(resolved_vault)] if resolved_vault is not None else []
    env = _agent_cli_env(home)

    if folio_bin is not None and folio_bin.is_file():
        mcp_cmd = [str(folio_bin.resolve()), *vault_args, "mcp"]
        extra_env_args: list[str] = []
    else:
        mcp_cmd = [resolved_py, "-m", "knowledge_wiki", *vault_args, "mcp"]
        extra_env_args = ["--env", f"PYTHONPATH={resolved_src}"] if (resolved_src / "knowledge_wiki").is_dir() else []
    mcp_cmd.extend(["--profile", mcp_profile])

    registered: list[str] = []
    skipped: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []

    for cid in client_ids:
        if cid == "codex":
            cli_path = shutil.which("codex")
            if not cli_path:
                skipped.append({"client": cid, "reason": "codex CLI not found in PATH."})
                continue
            existing = _codex_mcp_entry(home)
            if existing is not None and not _is_managed_mcp_entry(existing):
                skipped.append({"client": cid, "reason": f"Existing non-managed MCP server '{MCP_SERVER_NAME}' preserved."})
                continue
            (home / ".codex").mkdir(parents=True, exist_ok=True)
            if existing is not None:
                subprocess.run([cli_path, "mcp", "remove", MCP_SERVER_NAME], env=env, capture_output=True, text=True, check=False, timeout=20)
            proc = subprocess.run(
                [cli_path, "mcp", "add", MCP_SERVER_NAME, *extra_env_args, "--", *mcp_cmd],
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            if proc.returncode == 0:
                registered.append(cid)
            else:
                errors.append({"client": cid, "error": (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"})
        elif cid == "claude":
            cli_path = shutil.which("claude")
            if not cli_path:
                skipped.append({"client": cid, "reason": "claude CLI not found in PATH."})
                continue
            existing = _claude_mcp_entry(home)
            if existing is not None and not _is_managed_mcp_entry(existing):
                skipped.append({"client": cid, "reason": f"Existing non-managed MCP server '{MCP_SERVER_NAME}' preserved."})
                continue
            if existing is not None:
                subprocess.run([cli_path, "mcp", "remove", "-s", "user", MCP_SERVER_NAME], env=env, capture_output=True, text=True, check=False, timeout=20)
            proc = subprocess.run(
                [cli_path, "mcp", "add", "-s", "user", MCP_SERVER_NAME, *extra_env_args, "--", *mcp_cmd],
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            if proc.returncode == 0:
                registered.append(cid)
            else:
                errors.append({"client": cid, "error": (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"})
        else:
            skipped.append({"client": cid, "reason": "Unsupported MCP client id."})

    result: dict[str, Any] = {"registered": registered, "skipped": skipped, "errors": errors}
    if resolved_vault is not None:
        result["vault_path"] = str(resolved_vault)
    return result


def unregister_mcp_servers(*, home_dir: Path | None = None) -> dict[str, Any]:
    """Remove only managed `knowledge-wiki` MCP server entries from Codex / Claude Code."""
    home = (home_dir or Path.home()).expanduser().resolve()
    env = _agent_cli_env(home)
    removed: list[str] = []
    preserved: list[str] = []

    codex_entry = _codex_mcp_entry(home)
    if codex_entry is not None:
        if _is_managed_mcp_entry(codex_entry):
            cli_path = shutil.which("codex")
            if cli_path:
                proc = subprocess.run(
                    [cli_path, "mcp", "remove", MCP_SERVER_NAME],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=20,
                )
                if proc.returncode == 0:
                    removed.append("codex")
        else:
            preserved.append("codex")

    claude_entry = _claude_mcp_entry(home)
    if claude_entry is not None:
        if _is_managed_mcp_entry(claude_entry):
            cli_path = shutil.which("claude")
            if cli_path:
                proc = subprocess.run(
                    [cli_path, "mcp", "remove", "-s", "user", MCP_SERVER_NAME],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=20,
                )
                if proc.returncode == 0:
                    removed.append("claude")
        else:
            preserved.append("claude")

    return {"removed_mcp": removed, "preserved_mcp": preserved}


def _resolve_self_mcp_command(
    *,
    home: Path,
    vault_path: Path | None = None,
    bin_dir: Path | None = None,
    argv0: str | None = None,
    mcp_profile: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Resolve the cleanest self-contained command to run the local MCP server."""
    source = (package_root() / "src").resolve()
    target_bin = (bin_dir or (home / ".local" / "bin")).expanduser().resolve()
    launch_args = [
        *(["--vault", str(vault_path)] if vault_path is not None else []),
        "mcp",
        *(["--profile", mcp_profile] if mcp_profile else []),
    ]
    invoked = [
        Path(path).expanduser() for path in (argv0, os.environ.get("KW_WIKI_BIN"))
        if path
    ]
    if argv0:
        console = Path(argv0).expanduser()
        if _is_folio_console_script(console):
            return [str(console.resolve()), *launch_args], {}

    candidates = [*invoked, target_bin / CLI_NAME]
    for path in candidates:
        if path.name == CLI_NAME and _is_checkout_shim(path, source) and os.access(path, os.X_OK):
            return [str(path.resolve()), *launch_args], {}

    env = {"PYTHONPATH": str(source)} if (source / "knowledge_wiki").is_dir() else {}
    return [sys.executable, "-m", "knowledge_wiki", *launch_args], env


def render_mcp_client_config(
    client: str, *, profile: str | None = None, vault_path: Path | None = None,
    use_uvx: bool = False, home_dir: Path | None = None, bin_dir: Path | None = None,
    argv0: str | None = None,
) -> dict[str, Any]:
    """Render a paste-ready, read-only MCP client configuration snippet."""
    from .mcp_server import MCP_PROFILES
    clients = {"claude-desktop", "cursor", "windsurf", "codex", "claude-code"}
    if client not in clients:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Unsupported MCP client: {client}", repair_hints={"allowed_clients": sorted(clients)})
    chosen = profile or ("bridge" if client in {"codex", "claude-code"} else "reader")
    if chosen not in MCP_PROFILES:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Unknown MCP profile: {chosen}", repair_hints={"allowed_profiles": ["bridge", "reader", "full"]})
    resolved = vault_path.expanduser().resolve() if vault_path is not None else None
    if use_uvx:
        command, args, env = "uvx", ["--from", "transfolio", CLI_NAME, *(["--vault", str(resolved)] if resolved else []), "mcp", "--profile", chosen], {}
    else:
        cmd, env = _resolve_self_mcp_command(home=(home_dir or Path.home()), vault_path=resolved, bin_dir=bin_dir, argv0=argv0, mcp_profile=chosen)
        command, args = cmd[0], cmd[1:]
    spec = {"command": command, "args": args, **({"env": env} if env else {})}
    server_name = "transfolio"
    config_hints = {
        "claude-desktop": "~/Library/Application Support/Claude/claude_desktop_config.json (macOS) or %APPDATA%/Claude/claude_desktop_config.json (Windows)",
        "cursor": ".cursor/mcp.json (project) or ~/.cursor/mcp.json (global)",
        "windsurf": "~/.codeium/windsurf/mcp_config.json",
        "codex": "~/.codex/config.toml",
        "claude-code": "~/.claude.json (or `claude mcp add`)",
    }
    if client == "codex":
        snippet = f'[mcp_servers.{server_name}]\ncommand = {json.dumps(command)}\nargs = {json.dumps(args)}' + (f'\n[mcp_servers.{server_name}.env]\n' + "\n".join(f'{k} = {json.dumps(v)}' for k, v in env.items()) if env else "")
        fmt = "toml"
    else:
        snippet = json.dumps({"mcpServers": {server_name: spec}}, ensure_ascii=False, indent=2)
        fmt = "json"
    return {"client": client, "profile": chosen, "format": fmt, "config_path_hint": config_hints[client], "server_name": server_name, "command": command, "args": args, "env": env, "snippet": snippet}


def build_agent_launch_plan(
    *,
    vault_path: Path,
    tool: str = "auto",
    cwd: Path | None = None,
    extra_args: list[str] | None = None,
    home_dir: Path | None = None,
    bin_dir: Path | None = None,
    argv0: str | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    mcp_profile: str = "bridge",
) -> dict[str, Any]:
    """Build a zero-friction launch command for Codex or Claude Code with local MCP pre-mounted."""
    from .mcp_server import MCP_PROFILES
    if mcp_profile not in MCP_PROFILES:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Unknown MCP profile: {mcp_profile}", repair_hints={"allowed_profiles": ["bridge", "reader", "full"]})
    resolved_vault = vault_path.expanduser().resolve()
    if not (resolved_vault / ".knowledge-wiki" / "config.json").is_file():
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Vault is not initialized at {resolved_vault}.",
            repair_hints={
                "action": "Run `folio setup` to configure your default Vault, or pass `--vault <path>` (or set `TRANSFOLIO_VAULT`).",
            },
        )

    home = (home_dir or Path.home()).expanduser().resolve()
    default_work_dir = (
        resolved_vault.parent
        if resolved_vault.name == "vault" and (resolved_vault.parent / ".git").exists()
        else resolved_vault
    )
    work_dir = (cwd or default_work_dir).expanduser().resolve()
    extra = list(extra_args or [])

    if tool not in ("auto", "codex", "claude"):
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Unsupported agent tool: {tool}",
            repair_hints={"allowed_tools": ["auto", "codex", "claude"]},
        )

    selected_tool = tool
    selected_bin: str | None = None
    if tool == "auto":
        for candidate in ("codex", "claude"):
            found = which_fn(candidate)
            if found:
                selected_tool = candidate
                selected_bin = found
                break
        if not selected_bin:
            raise WikiError(
                ErrorCode.INVALID_INPUT,
                "Neither `codex` nor `claude` CLI was found in PATH.",
                repair_hints={"action": "Install OpenAI Codex CLI (`codex`) or Claude Code (`claude`), or use the `folio` CLI directly."},
            )
    else:
        selected_bin = which_fn(tool)
        if not selected_bin:
            raise WikiError(
                ErrorCode.INVALID_INPUT,
                f"Requested agent CLI `{tool}` was not found in PATH.",
                repair_hints={"action": f"Install `{tool}` or run with `--tool auto`."},
            )

    mcp_cmd, mcp_env = _resolve_self_mcp_command(
        home=home,
        vault_path=resolved_vault,
        bin_dir=bin_dir,
        argv0=argv0,
        mcp_profile=mcp_profile,
    )

    if selected_tool == "codex":
        has_sandbox_override = any(
            arg in ("-s", "--sandbox", "--dangerously-bypass-approvals-and-sandbox")
            or arg.startswith("--sandbox=")
            for arg in extra
        )
        has_network_override = any(
            "sandbox_workspace_write.network_access" in arg
            for arg in extra
        )
        argv = [selected_bin, "-C", str(work_dir)]
        if not has_sandbox_override:
            argv.extend(["-s", "workspace-write"])
            if not has_network_override:
                argv.extend(["-c", "sandbox_workspace_write.network_access=true"])
        argv.extend([
            "--add-dir",
            str(resolved_vault),
            "-c",
            f"mcp_servers.{MCP_SERVER_NAME}.command={json.dumps(mcp_cmd[0])}",
            "-c",
            f"mcp_servers.{MCP_SERVER_NAME}.args={json.dumps(mcp_cmd[1:])}",
        ])
        for k, v in mcp_env.items():
            argv.extend(["-c", f"mcp_servers.{MCP_SERVER_NAME}.env.{k}={json.dumps(v)}"])
        argv.extend(extra)
    else:
        server_spec: dict[str, Any] = {"command": mcp_cmd[0], "args": mcp_cmd[1:]}
        if mcp_env:
            server_spec["env"] = mcp_env
        mcp_json = json.dumps({"mcpServers": {MCP_SERVER_NAME: server_spec}}, ensure_ascii=False)
        argv = [selected_bin, "--add-dir", str(resolved_vault), "--mcp-config", mcp_json, *extra]

    return {
        "tool": selected_tool,
        "executable": selected_bin,
        "cwd": str(work_dir),
        "vault_path": str(resolved_vault),
        "mcp_command": mcp_cmd,
        "mcp_env": mcp_env,
        "env_overrides": {"TRANSFOLIO_VAULT": str(resolved_vault), "KW_VAULT": str(resolved_vault)},
        "argv": argv,
    }


def launch_agent(
    *,
    vault_path: Path,
    tool: str = "auto",
    cwd: Path | None = None,
    extra_args: list[str] | None = None,
    home_dir: Path | None = None,
    bin_dir: Path | None = None,
    argv0: str | None = None,
    mcp_profile: str = "bridge",
) -> int:
    """Launch Codex or Claude Code interactively with local Knowledge Wiki MCP pre-mounted."""
    plan = build_agent_launch_plan(
        vault_path=vault_path,
        tool=tool,
        cwd=cwd,
        extra_args=extra_args,
        home_dir=home_dir,
        bin_dir=bin_dir,
        argv0=argv0,
        mcp_profile=mcp_profile,
    )
    env = dict(os.environ)
    env.update(plan["env_overrides"])
    proc = subprocess.run(plan["argv"], cwd=plan["cwd"], env=env, check=False)
    return int(proc.returncode)


def _inspect_doctor_asr(
    vault_path: Path | None,
    *,
    local_default_online: bool,
) -> dict[str, Any]:
    """Read-only, offline-safe inspection of the active Vault's ASR configuration."""
    resolved_vault: Path | None = None
    has_vault_config = False
    cfg: dict[str, Any] | None = None

    if vault_path is not None:
        try:
            resolved_vault = vault_path.expanduser().resolve()
            has_vault_config = (resolved_vault / ".knowledge-wiki" / "config.json").is_file()
            if has_vault_config:
                cfg = read_vault_asr_config(load_vault(resolved_vault))
        except (WikiError, OSError, ValueError):
            cfg = None

    if isinstance(cfg, dict) and cfg.get("endpoint"):
        endpoint = str(cfg["endpoint"]).strip()
        parsed = urlparse(endpoint)
        host = (parsed.hostname or "").lower()
        is_loopback = is_loopback_url(endpoint)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        api_key_env_raw = cfg.get("api_key_env")
        api_key_env = str(api_key_env_raw).strip() if api_key_env_raw else None
        api_key_env_set = bool(os.environ.get(api_key_env)) if api_key_env else None
        if is_loopback:
            probe_host = "127.0.0.1" if host == "localhost" else host
            reachable: bool | None = _check_tcp_port(probe_host, port)
            status = "online" if reachable else "offline"
        else:
            # Never make outbound network calls in `doctor`.
            reachable = None
            status = "configured_remote"
        return {
            "configured": True,
            "vault_path": str(resolved_vault) if resolved_vault is not None else None,
            "engine": cfg.get("engine"),
            "model": cfg.get("model"),
            "endpoint": endpoint,
            "managed_local": bool(cfg.get("managed_local")),
            "api_key_env": api_key_env,
            "api_key_env_set": api_key_env_set,
            "reachable": reachable,
            "status": status,
        }

    return {
        "configured": False,
        "vault_path": str(resolved_vault) if (resolved_vault is not None and has_vault_config) else None,
        "engine": None,
        "model": None,
        "endpoint": DEFAULT_ASR_ENDPOINT,
        "managed_local": False,
        "api_key_env": None,
        "api_key_env_set": None,
        "reachable": local_default_online,
        "status": "online" if local_default_online else "not_configured",
    }


def run_doctor(
    *,
    home_dir: Path | None = None,
    bin_dir: Path | None = None,
    vault_path: Path | None = None,
) -> dict[str, Any]:
    """Inspect local prerequisites without mutating any files."""
    home = (home_dir or Path.home()).expanduser().resolve()
    target_bin = (bin_dir or (home / ".local" / "bin")).expanduser().resolve()
    git_path = shutil.which("git")
    git_author_ok = False
    git_author_name = ""
    git_author_email = ""
    if git_path:
        name_proc = subprocess.run(["git", "config", "user.name"], capture_output=True, text=True, check=False, timeout=2)
        email_proc = subprocess.run(["git", "config", "user.email"], capture_output=True, text=True, check=False, timeout=2)
        git_author_name = name_proc.stdout.strip()
        git_author_email = email_proc.stdout.strip()
        git_author_ok = bool(git_author_name and git_author_email)

    path_entries = [Path(p).expanduser().resolve() for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    bin_in_path = target_bin in path_entries
    shim_path = target_bin / "wiki"
    shim_installed = _is_managed_shim(shim_path)
    transfolio_shim_path = target_bin / "transfolio"
    transfolio_shim_installed = _is_managed_shim(transfolio_shim_path)
    folio_on_path = shutil.which(CLI_NAME)
    src_dir = package_root() / "src"
    folio_candidates = [target_bin / CLI_NAME, Path(sys.argv[0])]
    if folio_on_path:
        folio_candidates.append(Path(folio_on_path))
    folio_path = next((
        path.resolve() for path in folio_candidates
        if path.name == CLI_NAME and os.access(path, os.X_OK)
        and (_is_checkout_shim(path, src_dir) or _is_folio_console_script(path))
    ), None)

    detected_agents: list[dict[str, Any]] = []
    for label, rel in AGENT_SKILL_ROOTS:
        root = home / rel
        installed_skills = []
        for link_name, _ in SKILL_MAP:
            link_path = root / link_name
            if link_path.is_symlink():
                installed_skills.append(link_name)
        parent_rel, cli_name = _AGENT_SKILL_DETECTORS.get(rel, (rel, None))
        exists = root.is_dir()
        parent_exists = (home / parent_rel).is_dir()
        cli_available = _agent_cli_available(cli_name)
        detected_agents.append(
            {
                "label": label,
                "path": str(root),
                "exists": exists,
                "cli_available": cli_available,
                "auto_create": (not exists) and (parent_exists or cli_available),
                "installed_skills": installed_skills,
            }
        )

    local_default_online = _check_tcp_port("127.0.0.1", 8000)
    asr_info = _inspect_doctor_asr(vault_path, local_default_online=local_default_online)
    feed_warnings = []
    if vault_path is not None:
        from .feed_sync import subscription_health

        with contextlib.suppress(OSError, ValueError, WikiError):
            feed_warnings = subscription_health(load_vault(vault_path))

    return {
        "python_version": platform.python_version(),
        "python_ok": sys.version_info >= (3, 11),
        "python_executable": sys.executable,
        "package_root": str(package_root()),
        "git_available": git_path is not None,
        "git_path": git_path,
        "git_author_configured": git_author_ok,
        "git_author": {"name": git_author_name, "email": git_author_email},
        "obsidian_detected": _detect_obsidian(),
        "bin_dir": str(target_bin),
        "bin_dir_in_path": bin_in_path,
        "folio_command_installed": folio_path is not None,
        "folio_command_path": str(folio_path) if folio_path is not None else folio_on_path,
        "wiki_command_installed": shim_installed,
        "wiki_command_path": str(shim_path) if shim_installed else shutil.which("wiki"),
        "transfolio_command_installed": transfolio_shim_installed,
        "transfolio_command_path": str(transfolio_shim_path) if transfolio_shim_installed else shutil.which("transfolio"),
        "local_qwen_asr_online": local_default_online,
        "asr": asr_info,
        "feed_warnings": feed_warnings,
        "vault_format": inspect_vault_format(vault_path) if vault_path is not None else None,
        "managed_dependencies": {
            pkg: (
                importlib.metadata.version(dist)
                if importlib.util.find_spec(pkg) is not None
                else None
            )
            for pkg, dist in (("pypdf", "pypdf"), ("trafilatura", "trafilatura"), ("yt_dlp", "yt-dlp"))
        },
        "project_venv_python": str(package_root() / ".venv" / "bin" / "python")
        if (package_root() / ".venv" / "bin" / "python").is_file()
        else None,
        "agent_skill_dirs": detected_agents,
        "mcp_clients": _detect_mcp_clients(home),
        "local_runtime": {
            "hardware": (profile := probe_hardware()).to_dict(),
            "recommended_tier": recommend_tier(profile),
            "omlx_install_hint": inspect_omlx_install(home),
            "omlx_settings_hint": read_omlx_settings_hint(home),
        },
    }


def _shim_pythonpath(src_dir: Path) -> str:
    return f'export PYTHONPATH={shlex.quote(str(src_dir))}"${{PYTHONPATH:+:$PYTHONPATH}}"'


def _render_shim(python_exe: str, src_dir: Path) -> str:
    return (
        "#!/bin/sh\n"
        f"{MANAGED_SHIM_MARKER}\n"
        'export KW_WIKI_BIN="$0"\n'
        f"{_shim_pythonpath(src_dir)}\n"
        f'exec {shlex.quote(python_exe)} -m knowledge_wiki "$@"\n'
    )


def _default_python_executable() -> str:
    venv_py = package_root() / ".venv" / "bin" / "python"
    if os.environ.get("KW_NO_VENV", "").strip() != "1" and venv_py.is_file():
        return str(venv_py)
    return sys.executable


def _managed_shim_content(path: Path) -> str | None:
    try:
        if path.is_file() and not path.is_symlink():
            content = path.read_text(encoding="utf-8")
            if content.startswith(f"#!/bin/sh\n{MANAGED_SHIM_MARKER}\n"):
                return content
    except (OSError, UnicodeDecodeError):
        pass
    return None


def _is_managed_shim(path: Path) -> bool:
    return _managed_shim_content(path) is not None


def _shim_matches_checkout(content: str, src_dir: Path) -> bool:
    current = _shim_pythonpath(src_dir)
    legacy = f'export PYTHONPATH="{src_dir}${{PYTHONPATH:+:$PYTHONPATH}}"'
    return any(f"\n{line}\n" in content for line in (current, legacy))


def _is_checkout_shim(path: Path, src_dir: Path) -> bool:
    content = _managed_shim_content(path)
    return content is not None and _shim_matches_checkout(content, src_dir)


def _is_folio_console_script(path: Path) -> bool:
    # A wheel console script can be a symlink supplied by pipx or uv tool.
    if path.name != CLI_NAME or not path.is_file() or not os.access(path, os.X_OK):
        return False
    try:
        with path.open("rb") as handle:
            return b"from knowledge_wiki.cli import main" in handle.read(4096).splitlines()
    except OSError:
        return False


def _shim_version(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns


def _write_shim(
    path: Path,
    content: str,
    existing: os.stat_result | None,
    *,
    probe: bool,
) -> bool:
    """Publish a complete launcher atomically, checking for conflicting hand edits."""
    mode = stat.S_IMODE(existing.st_mode) if existing is not None else 0o644
    mode |= stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            os.fchmod(handle.fileno(), mode)
        if probe and not _check_folio_launcher(temporary, content):
            return False
        if existing is None:
            os.link(temporary, path)
        else:
            if _shim_version(path.lstat()) != _shim_version(existing):
                raise FileExistsError(path)
            temporary.replace(path)
        return True
    finally:
        temporary.unlink(missing_ok=True)


def _inspect_checkout_shim(path: Path, src_dir: Path) -> tuple[os.stat_result | None, str | None]:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    if stat.S_ISREG(info.st_mode):
        content = _managed_shim_content(path)
        if content is not None and _shim_matches_checkout(content, src_dir):
            return info, content
    return info, None


def _sync_folio_shim(
    path: Path, src_dir: Path, content: str, *, create: bool, probe: bool,
) -> tuple[str, bool]:
    info, existing = _inspect_checkout_shim(path, src_dir)
    if info is None and not create:
        return "absent", False
    if info is not None and existing is None:
        return "preserved", False
    try:
        execute_bits = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        if info is None or existing != content or (info.st_mode & execute_bits) != execute_bits:
            usable = _write_shim(path, content, info, probe=probe)
        else:
            usable = not probe or _check_folio_launcher(path, content)
    except FileNotFoundError:
        return "absent", False
    except FileExistsError:
        return "preserved", False
    if not usable:
        return ("absent" if info is None else "preserved"), True
    return ("installed" if info is None else "refreshed"), False


def _check_folio_launcher(path: Path, content: str) -> bool:
    if _managed_shim_content(path) != content or not os.access(path, os.X_OK):
        return False
    env = {
        **os.environ,
        "PYTHONSAFEPATH": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHON_COLORS": "0",
    }
    env.pop("PYTHONPATH", None)
    try:
        result = subprocess.run(
            [str(path), "--help"],
            cwd=path.parent,
            env=env,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.startswith(f"usage: {CLI_NAME} ".encode())


def _sync_cli_shims(
    target_dir: Path, src_dir: Path, python_exe: str, *, install: bool = False,
) -> tuple[dict[str, list[str]], bool]:
    legacy = [
        (target_dir / name, _inspect_checkout_shim(target_dir / name, src_dir))
        for name in LEGACY_CLI_NAMES
    ]
    managed_legacy = any(content is not None for _, (_, content) in legacy)
    folio = target_dir / CLI_NAME
    content = _render_shim(python_exe, src_dir)
    status, failed_probe = _sync_folio_shim(
        folio, src_dir, content, create=install or managed_legacy, probe=managed_legacy,
    )
    result: dict[str, list[str]] = {
        "refreshed": [], "preserved": [], "absent": [], "installed": [], "removed": [],
    }
    result[status].append(str(folio))
    can_retire = status in ("refreshed", "installed")

    for path, (info, legacy_content) in legacy:
        if info is None:
            result["absent"].append(str(path))
        elif not can_retire or legacy_content is None:
            result["preserved"].append(str(path))
        else:
            try:
                if (
                    _managed_shim_content(folio) != content
                    or not os.access(folio, os.X_OK)
                    or _managed_shim_content(path) != legacy_content
                    or _shim_version(path.lstat()) != _shim_version(info)
                ):
                    result["preserved"].append(str(path))
                    continue
                path.unlink()
            except FileNotFoundError:
                result["absent"].append(str(path))
            else:
                result["removed"].append(str(path))
    return result, failed_probe


def install_cli_shims(
    *,
    bin_dir: Path,
    python_exe: str | None = None,
    src_dir: Path | None = None,
) -> dict[str, Any]:
    """Install the folio launcher and retire older launchers from the same checkout."""
    target_dir = bin_dir.expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_src = (src_dir or (package_root() / "src")).resolve()
    resolved_py = python_exe or _default_python_executable()
    shim_path = target_dir / CLI_NAME
    result, failed_probe = _sync_cli_shims(target_dir, resolved_src, resolved_py, install=True)
    installed_shims = result["installed"] or result["refreshed"]
    skipped_shims: list[dict[str, str]] = []
    if not installed_shims:
        skipped_shims.append({
            "name": CLI_NAME,
            "path": str(shim_path),
            "reason": (
                FOLIO_LAUNCH_FAILED if failed_probe
                else f"Conflicting command at {shim_path}; refusing to overwrite."
            ),
        })

    return {
        "installed": bool(installed_shims),
        "path": str(shim_path),
        "transfolio_path": None,
        "installed_shims": installed_shims,
        "removed_shims": result["removed"],
        "preserved_shims": result["preserved"],
        "skipped_shims": skipped_shims,
        "python_executable": resolved_py,
        "src_dir": str(resolved_src),
    }


def install_skills_to_dirs(
    skill_roots: list[Path],
    *,
    skills_src_root: Path | None = None,
) -> dict[str, Any]:
    """Symlink prefixed Knowledge Wiki skills into chosen Agent skill directories without clobbering."""
    src_root = (skills_src_root or bundled_skills_root()).resolve()
    roots = [root.expanduser().resolve() for root in skill_roots]
    for root in roots:
        root.mkdir(parents=True, exist_ok=True)
    return _link_skills(roots, src_root)


def _skill_link_target(path: Path) -> Path | None:
    if path.is_symlink():
        try:
            return path.resolve()
        except (OSError, RuntimeError):
            pass
    return None


def _is_managed_skill_symlink(
    dest: Path,
    src_root: Path,
    subdir: str | None = None,
    *,
    allow_cross_install: bool = True,
) -> bool:
    if not dest.is_symlink():
        return False
    existing_target = _skill_link_target(dest)
    if existing_target is not None and (existing_target == src_root or existing_target.is_relative_to(src_root)):
        return True
    if _is_packaged_skill_link(dest, subdir):
        return True
    if allow_cross_install and _is_transfolio_checkout_skill_link(dest, subdir):
        return True
    return False


def _link_skills(
    skill_roots: list[Path],
    src_root: Path,
    *,
    allow_cross_install: bool = True,
) -> dict[str, Any]:
    linked: list[str] = []
    skipped: list[dict[str, str]] = []

    for root in skill_roots:
        for link_name, subdir in SKILL_MAP:
            target = src_root / subdir
            if not target.is_dir():
                continue
            target_location = target.resolve()
            if not target_location.is_relative_to(src_root):
                continue
            dest = root / link_name
            if dest.is_symlink():
                existing_target = _skill_link_target(dest)
                if existing_target == target_location:
                    linked.append(str(dest))
                    continue
                # Update symlinks belonging to our own skills root, a packaged wheel, or (on setup) another TransFolio checkout.
                if _is_managed_skill_symlink(dest, src_root, subdir, allow_cross_install=allow_cross_install):
                    with tempfile.TemporaryDirectory(prefix=".transfolio-skill-", dir=root) as tmp:
                        replacement = Path(tmp) / link_name
                        replacement.symlink_to(target)
                        if _skill_link_target(dest) == existing_target:
                            replacement.replace(dest)
                            linked.append(str(dest))
                            continue
                try:
                    target_hint = os.readlink(dest)
                except OSError:
                    target_hint = "elsewhere"
                skipped.append({"path": str(dest), "reason": f"Existing symlink points to {target_hint}; preserved."})
            elif dest.exists():
                skipped.append({"path": str(dest), "reason": "Existing non-symlink directory/file; preserved."})
            else:
                try:
                    dest.symlink_to(target)
                    linked.append(str(dest))
                except FileExistsError:
                    skipped.append({"path": str(dest), "reason": "Skill destination already exists; preserved."})

    return {"linked": linked, "skipped": skipped}


def refresh_managed_shims(
    *,
    bin_dir: Path,
    python_exe: str | None = None,
    src_dir: Path | None = None,
) -> dict[str, Any]:
    """Refresh folio or install it to replace this checkout's older launchers."""
    target_dir = bin_dir.expanduser().resolve()
    resolved_src = (src_dir or (package_root() / "src")).resolve()
    resolved_py = python_exe or _default_python_executable()
    result, failed_probe = _sync_cli_shims(target_dir, resolved_src, resolved_py)
    return {
        **result,
        **({"migration_warning": FOLIO_LAUNCH_FAILED} if failed_probe else {}),
        "bin_dir": str(target_dir),
    }


def refresh_managed_skills(
    *,
    home_dir: Path | None = None,
    skills_src_root: Path | None = None,
) -> dict[str, Any]:
    """Refresh Agent skill directories that already contain at least one managed skill symlink."""
    home = (home_dir or Path.home()).expanduser().resolve()
    source = (skills_src_root or bundled_skills_root()).expanduser()
    if source.is_symlink() or not source.is_dir():
        return {"refreshed_dirs": [], "linked": [], "skipped": []}
    src_root = source.resolve()

    managed_roots: list[Path] = []
    for _, rel in AGENT_SKILL_ROOTS:
        root = home / rel
        if not root.is_dir() or root.resolve() != root:
            continue
        if any(
            _is_managed_skill_symlink(root / link_name, src_root, subdir, allow_cross_install=False)
            for link_name, subdir in SKILL_MAP
        ):
            managed_roots.append(root)

    return {
        "refreshed_dirs": [str(r) for r in managed_roots],
        **_link_skills(managed_roots, src_root, allow_cross_install=False),
    }


def uninstall_knowledge_wiki(
    *,
    home_dir: Path | None = None,
    bin_dir: Path | None = None,
    skills_src_root: Path | None = None,
) -> dict[str, Any]:
    """Remove managed folio and legacy shims, skills, and MCP registrations."""
    home = (home_dir or Path.home()).expanduser().resolve()
    target_bin = (bin_dir or (home / ".local" / "bin")).expanduser().resolve()
    src_root = (skills_src_root or bundled_skills_root()).resolve()
    src_dir = package_root() / "src"

    mcp_cleanup = unregister_mcp_servers(home_dir=home)
    removed_shim: str | None = None
    preserved_shim: str | None = None
    removed_shims: list[str] = []
    preserved_shims: list[str] = []
    for name in CLI_NAMES:
        shim_path = target_bin / name
        if _is_checkout_shim(shim_path, src_dir):
            shim_path.unlink()
            removed_shims.append(str(shim_path))
            if removed_shim is None and name in (CLI_NAME, "wiki"):
                removed_shim = str(shim_path)
        elif shim_path.is_symlink() or shim_path.exists():
            preserved_shims.append(str(shim_path))
            if preserved_shim is None and name in (CLI_NAME, "wiki"):
                preserved_shim = str(shim_path)

    removed_skills: list[str] = []
    preserved_skills: list[str] = []
    for _, rel in AGENT_SKILL_ROOTS:
        root = home / rel
        if not root.is_dir():
            continue
        for link_name, subdir in SKILL_MAP:
            dest = root / link_name
            if dest.is_symlink():
                if _is_managed_skill_symlink(dest, src_root, subdir, allow_cross_install=True):
                    dest.unlink()
                    removed_skills.append(str(dest))
                else:
                    preserved_skills.append(str(dest))
            elif dest.exists():
                preserved_skills.append(str(dest))

    return {
        "removed_shim": removed_shim,
        "preserved_shim": preserved_shim,
        "removed_shims": removed_shims,
        "preserved_shims": preserved_shims,
        "removed_skills": removed_skills,
        "preserved_skills": preserved_skills,
        "removed_mcp": mcp_cleanup["removed_mcp"],
        "preserved_mcp": mcp_cleanup["preserved_mcp"],
        "note": "User Vaults, notes, and attachments are never modified or deleted by uninstall.",
    }


def _prompt(
    message: str,
    *,
    default: str | None = None,
    input_fn: Callable[[str], str] = input,
    assume_yes: bool = False,
) -> str:
    if assume_yes:
        return default or ""
    suffix = f" [{default}]" if default is not None else ""
    try:
        answer = input_fn(f"{message}{suffix}: ").strip()
    except EOFError:
        return default or ""
    return answer if answer else (default or "")


def _confirm(
    message: str,
    *,
    default: bool = True,
    input_fn: Callable[[str], str] = input,
    assume_yes: bool = False,
) -> bool:
    if assume_yes:
        return default
    hint = "Y/n" if default else "y/N"
    try:
        answer = input_fn(f"{message} [{hint}]: ").strip().lower()
    except EOFError:
        return default
    if not answer:
        return default
    return answer in ("y", "yes", "1", "true")


def _parse_agent_selection(raw: str, count: int) -> list[int]:
    return parse_agent_selection(raw, count)


def run_interactive_setup(
    *,
    home_dir: Path | None = None,
    cwd: Path | None = None,
    bin_dir: Path | None = None,
    vault_path: Path | None = None,
    attachments_dir: Path | None = None,
    preferred_language: str | None = None,
    assume_yes: bool = False,
    open_obsidian: bool | None = None,
    configure_mcp: bool | None = None,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Run the guided interactive installation and Vault setup wizard."""
    home = (home_dir or Path.home()).expanduser().resolve()
    work_dir = (cwd or Path.cwd()).expanduser().resolve()
    target_bin = (bin_dir or (home / ".local" / "bin")).expanduser().resolve()

    if assume_yes:
        print_fn(_style("\n=== TransFolio 交互式安装向导 ===", "1;36"))
    else:
        print_fn(_style("\n╭──────────────────────────────────────────────────────╮", "1;36"))
        print_fn(_style("│  TransFolio 交互式安装向导                           │", "1;36"))
        print_fn(_style("│  提示：← / b 返回上一步 · Esc / q / Ctrl+C 随时取消  │", "36"))
        print_fn(_style("│       （最终确认前不会修改任何文件）                 │", "36"))
        print_fn(_style("╰──────────────────────────────────────────────────────╯", "1;36"))

    detected_vault: Path | None = None
    detected_source: str | None = None
    if vault_path is None:
        detected_vault, detected_source = detect_existing_vault(
            home_dir=home,
            work_dir=work_dir,
            mcp_entries=[_codex_mcp_entry(home), _claude_mcp_entry(home)],
        )
    candidate_vault = (vault_path or detected_vault or default_vault_path(work_dir)).expanduser().resolve()
    doctor_vault = candidate_vault if (candidate_vault / ".knowledge-wiki" / "config.json").is_file() else None
    doctor = run_doctor(home_dir=home, bin_dir=target_bin, vault_path=doctor_vault)

    # Step 1: Doctor summary
    print_fn(_style("\n[1/6] 环境体检", "1;33"))
    py_mark = _style("OK", "32") if doctor["python_ok"] else _style("FAIL", "31")
    git_mark = _style("OK", "32") if doctor["git_available"] else _style("FAIL", "31")
    obs_mark = _style("已检测到", "32") if doctor["obsidian_detected"] else _style("未检测到（可稍后安装）", "33")
    asr_doc = doctor.get("asr") or {}
    asr_status_val = asr_doc.get("status")
    if asr_status_val == "online":
        ep_label = asr_doc.get("endpoint") or "127.0.0.1:8000"
        eng_label = f"{asr_doc['engine']} @ " if asr_doc.get("engine") else ""
        asr_mark = _style(f"在线 ({eng_label}{ep_label})", "32")
    elif asr_status_val == "configured_remote":
        env_name = asr_doc.get("api_key_env")
        env_note = (
            f", {env_name}={'已设置' if asr_doc.get('api_key_env_set') else '未设置'}"
            if env_name
            else ""
        )
        asr_mark = _style(f"已配置远程端点 ({asr_doc.get('endpoint')}{env_note})", "32")
    elif asr_status_val == "offline":
        asr_mark = _style(f"已配置但未启动 ({asr_doc.get('engine') or 'local'} @ {asr_doc.get('endpoint')})", "33")
    else:
        asr_mark = _style("未配置（首期可用字幕或手动导入，按需运行 `folio asr setup`）", "90")
    print_fn(f"  - Python:   {doctor['python_version']} [{py_mark}]")
    print_fn(f"  - Git:      {doctor['git_path'] or '未找到'} [{git_mark}]")
    print_fn(f"  - Obsidian: {obs_mark}")
    print_fn(f"  - 语音 ASR: {asr_mark}")
    if not doctor["python_ok"] or not doctor["git_available"]:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "Prerequisites missing: Python 3.11+ and git are required.",
            repair_hints={"doctor": doctor},
        )

    source = (package_root() / "src").resolve()
    folio_path = target_bin / CLI_NAME
    shim_result: dict[str, Any] = {
        "installed": False,
        "path": str(folio_path),
        "transfolio_path": None,
        "installed_shims": [],
        "removed_shims": [],
        "preserved_shims": [],
        "skipped_shims": [],
    }
    console_launcher: Path | None = None
    invoked_console = _is_folio_console_script(Path(sys.argv[0]))
    if not (source / "knowledge_wiki").is_dir() or invoked_console:
        if _is_folio_console_script(folio_path):
            console_launcher = folio_path
        elif invoked_console:
            console_launcher = Path(sys.argv[0]).resolve()

    available_mcp = [c for c in doctor["mcp_clients"] if c["cli_available"]]

    # Phase 1: Collect & confirm all setup decisions before touching the filesystem.
    plan = collect_setup_plan(
        doctor=doctor,
        work_dir=work_dir,
        target_bin=target_bin,
        console_launcher=console_launcher,
        available_mcp=available_mcp,
        default_vault=candidate_vault,
        detected_vault_source=detected_source,
        explicit_vault_path=vault_path,
        explicit_attachments_dir=attachments_dir,
        explicit_preferred_language=preferred_language,
        default_attachments_fn=default_attachments_path,
        configure_mcp=configure_mcp,
        assume_yes=assume_yes,
        input_fn=input_fn,
        print_fn=print_fn,
    )
    if plan is None:
        return {
            "cancelled": True,
            "doctor": doctor,
            "shim": shim_result,
            "skills": {"linked": [], "skipped": []},
            "mcp": {"registered": [], "skipped": [], "errors": []},
            "vault": None,
            "asr": {"action": "cancelled", "configured": False},
        }

    # Phase 2: Apply confirmed configuration.
    if not assume_yes:
        print_fn(_style("\n正在应用配置…", "1;36"))

    if console_launcher is not None:
        shim_result["installed"] = True
        shim_result["path"] = str(console_launcher)
        shim_result["preserved_shims"] = [str(console_launcher)]
        if assume_yes:
            print_fn(_style("\n[2/6] 安装全局 `folio` 命令", "1;33"))
            print_fn(f"  {_style('✓', '32')} 使用已安装命令: {console_launcher}")
    elif plan.install_shim:
        shim_result = install_cli_shims(bin_dir=target_bin)
        for installed_path in shim_result["installed_shims"]:
            print_fn(f"  {_style('✓', '32')} 已安装: {installed_path}")
        for removed_path in shim_result["removed_shims"]:
            print_fn(f"  {_style('✓', '32')} 已移除旧启动器: {removed_path}")
        for retained_path in shim_result["preserved_shims"]:
            if Path(retained_path).name in LEGACY_CLI_NAMES:
                print_fn(f"  {_style('i', '36')} 已保留旧命令: {retained_path}")
        for skipped in shim_result["skipped_shims"]:
            print_fn(f"  {_style('!', '33')} 已跳过命令 `{skipped['name']}`: {skipped['path']} ({skipped['reason']})")
        if shim_result["installed"] and not doctor["bin_dir_in_path"]:
            print_fn(f"  {_style('!', '33')} 提示: {target_bin} 当前不在 PATH 中。")
            print_fn("      当前终端立即生效：")
            print_fn(f'        export PATH="{target_bin}:$PATH"')
            print_fn("      写入配置永久生效：")
            print_fn(f'        echo \'export PATH="{target_bin}:$PATH"\' >> ~/.zshrc  # 或 ~/.bashrc')
    else:
        print_fn("  - 已跳过全局命令安装（下方显示源码启动方式）")

    folio_bin = Path(shim_result["path"]) if shim_result["installed"] else None
    if folio_bin is not None:
        folio_on_path = shutil.which(CLI_NAME)
        shadowed = (
            doctor["bin_dir_in_path"]
            and folio_on_path
            and Path(folio_on_path).resolve() != folio_bin.resolve()
        )
        cli_cmd = shlex.quote(str(folio_bin)) if shadowed else CLI_NAME
    else:
        cli_cmd = shlex.join([_default_python_executable(), "-m", "knowledge_wiki"])
        if (source / "knowledge_wiki").is_dir():
            cli_cmd = f"PYTHONPATH={shlex.quote(str(source))} {cli_cmd}"

    agent_dirs = doctor["agent_skill_dirs"]
    skill_result: dict[str, Any] = {"linked": [], "skipped": []}
    if plan.selected_agent_indices:
        chosen_paths = [Path(agent_dirs[i]["path"]) for i in plan.selected_agent_indices]
        skill_result = install_skills_to_dirs(chosen_paths)
        if skill_result["linked"]:
            print_fn(f"  {_style('✓', '32')} 已软链 {len(skill_result['linked'])} 个 Skill 入口（capture / briefing / digest / llm-wiki）")
        elif skill_result["skipped"]:
            print_fn(f"  {_style('!', '33')} 未更新任何 Skill 入口（以下已有项已保留，请确认指向）")
        else:
            print_fn(f"  {_style('!', '33')} 未发现可安装的 Skill 模板（请检查安装包完整性）")
        for skipped in skill_result["skipped"]:
            print_fn(f"  {_style('!', '33')} 已跳过冲突项: {skipped['path']} ({skipped['reason']})")
    else:
        print_fn("  - 已跳过全局 Skill 软链接")

    if available_mcp and not plan.want_mcp:
        print_fn(f"  - 已跳过 MCP 服务注册（Codex 配置可用 `{cli_cmd} mcp --print-config codex` 生成）")
    print_fn(f"  {_style('i', '36')} 其他客户端（Cursor / Windsurf / Claude Desktop）可运行：{cli_cmd} mcp --print-config <cursor|windsurf|claude-desktop>")

    vault_result: dict[str, Any] | None = None
    asr_result: dict[str, Any] = {"action": plan.asr_action, "configured": False}
    chosen_vault: Path | None = plan.vault_path if plan.init_vault else None
    if chosen_vault is not None:
        if (chosen_vault / ".knowledge-wiki" / "config.json").is_file():
            print_fn(f"  {_style('✓', '32')} 检测到已有 Vault，保留不覆盖: {chosen_vault}")
            vault_result = {"vault_path": str(chosen_vault), "already_initialized": True}
            existing_vault_obj = load_vault(chosen_vault)
            cur_lang, lang_configured = read_preferred_language(existing_vault_obj)
            if plan.preferred_language and (not lang_configured or cur_lang != plan.preferred_language):
                saved_lang = write_preferred_language(existing_vault_obj, plan.preferred_language)
                vault_result["preferred_language"] = saved_lang
                print_fn(f"  {_style('✓', '32')} 已更新常用语言: {saved_lang}")
            else:
                vault_result["preferred_language"] = cur_lang
        else:
            if not doctor["git_author_configured"]:
                author_name = plan.git_author_name or "Researcher"
                author_email = plan.git_author_email or "researcher@local.invalid"
                chosen_vault.mkdir(parents=True, exist_ok=True)
                if not (chosen_vault / ".git").exists():
                    run_git(chosen_vault, ["init", "-b", "main"])
                run_git(chosen_vault, ["config", "user.name", author_name])
                run_git(chosen_vault, ["config", "user.email", author_email])
            else:
                if (chosen_vault / ".git").exists():
                    check_git_author(chosen_vault)

            chosen_attach = plan.attachments_path or default_attachments_path(chosen_vault)
            vault_result = init_vault(
                chosen_vault,
                attachments_dir=chosen_attach,
                preferred_language=plan.preferred_language,
            )
            print_fn(f"  {_style('✓', '32')} Vault 初始化完成: {vault_result['vault_path']}")
            print_fn(f"    附件目录: {vault_result['attachments_dir']}")
            print_fn(f"    常用语言: {vault_result['preferred_language']}")

        with contextlib.suppress(OSError):
            write_user_default_vault(chosen_vault, home_dir=home)
            print_fn(f"  {_style('✓', '32')} 已设为默认 Vault（在任意目录直接运行 `{cli_cmd} agent` / `{cli_cmd} status` 即可生效）")

        # Apply optional ASR configuration (lazy import avoids circular import with asr_manager).
        if plan.asr_action == "keep":
            asr_result = {"action": "keep", "configured": True}
        elif plan.asr_action in ("local_qwen3", "local_whisper"):
            from .asr_manager import setup_local_asr

            engine_name = "qwen3-asr" if plan.asr_action == "local_qwen3" else "whisper"
            try:
                setup_res = setup_local_asr(
                    load_vault(chosen_vault),
                    engine=engine_name,
                    progress_fn=print_fn,
                )
                asr_result = {"action": plan.asr_action, "configured": True, **setup_res}
                print_fn(
                    f"  {_style('✓', '32')} 已配置本地语音 ASR: {setup_res['engine']} ({setup_res['model']})"
                )
            except WikiError as exc:
                asr_result = {"action": plan.asr_action, "configured": False, "error": str(exc)}
                print_fn(f"  {_style('!', '33')} 本地 ASR 安装未完成：{exc}")
                print_fn(f"    可稍后单独重试：{cli_cmd} asr setup --engine {engine_name}")
        elif plan.asr_action == "remote" and plan.asr_endpoint and plan.asr_model:
            from .asr_manager import configure_asr

            try:
                cfg_res = configure_asr(
                    load_vault(chosen_vault),
                    endpoint=plan.asr_endpoint,
                    model=plan.asr_model,
                    api_key_env=plan.asr_api_key_env,
                )
                asr_result = {"action": "remote", "configured": True, **cfg_res}
                env_hint = (
                    f"（鉴权变量: {plan.asr_api_key_env}）"
                    if plan.asr_api_key_env
                    else "（无需鉴权）"
                )
                print_fn(
                    f"  {_style('✓', '32')} 已配置远程/自建 ASR: {plan.asr_endpoint} / {plan.asr_model}{env_hint}"
                )
                if plan.asr_api_key_env and not os.environ.get(plan.asr_api_key_env):
                    print_fn(
                        f"  {_style('i', '36')} 提示：当前终端尚未设置环境变量 {plan.asr_api_key_env}，使用前请先 export。"
                    )
            except WikiError as exc:
                asr_result = {"action": "remote", "configured": False, "error": str(exc)}
                print_fn(f"  {_style('!', '33')} 远程 ASR 配置未完成：{exc}")
        elif plan.asr_action == "disable":
            from .asr_manager import disable_asr

            dis_res = disable_asr(load_vault(chosen_vault))
            asr_result = {"action": "disable", "configured": False, **dis_res}
            print_fn(f"  {_style('✓', '32')} 已清除 Vault 默认 ASR 配置")

        # Open in Obsidian safely: `obsidian://open?path=` only works for vaults already
        # registered in obsidian.json; for a brand-new Vault, guide the 1-time registration.
        opened_obsidian = False
        registered_in_obsidian = is_vault_registered_in_obsidian(chosen_vault, home_dir=home)
        if doctor["obsidian_detected"] and platform.system() == "Darwin":
            if registered_in_obsidian:
                want_open = (
                    open_obsidian
                    if open_obsidian is not None
                    else (False if assume_yes else _confirm("是否立即在 Obsidian 中打开该 Vault？", default=False, input_fn=input_fn))
                )
                if want_open:
                    uri = f"obsidian://open?path={quote(str(chosen_vault))}"
                    try:
                        opened_obsidian = subprocess.run(
                            ["open", uri], check=False, timeout=10
                        ).returncode == 0
                    except (OSError, subprocess.TimeoutExpired):
                        pass
            else:
                print_fn(f"  {_style('i', '36')} 首次在 Obsidian 打开新 Vault 需要登记一次（避免触发 Vault not found）：")
                print_fn("    1. 打开 Obsidian → 左下角「切换仓库」→「打开文件夹作为仓库」")
                print_fn(f"    2. 在文件选择框按 Cmd+Shift+G，粘贴路径：{chosen_vault}")
                print_fn("    （登记一次后，后续可直接用 obsidian://open 打开）")
        if vault_result is not None:
            vault_result["opened_obsidian"] = opened_obsidian
            vault_result["registered_in_obsidian"] = registered_in_obsidian

    mcp_result: dict[str, Any] = {"registered": [], "skipped": [], "errors": []}
    if available_mcp and plan.want_mcp:
        mcp_result = register_mcp_servers(
            [c["id"] for c in available_mcp],
            home_dir=home,
            folio_bin=folio_bin,
            vault_path=chosen_vault,
        )
        if mcp_result["registered"]:
            vault_note = f"（已自动绑定 Vault: {chosen_vault}）" if chosen_vault is not None else ""
            print_fn(f"  {_style('✓', '32')} 已注册 MCP 服务 `{MCP_SERVER_NAME}` 到: {', '.join(mcp_result['registered'])}{vault_note}")
        for skipped in mcp_result["skipped"]:
            print_fn(f"  {_style('!', '33')} 已跳过 MCP ({skipped['client']}): {skipped['reason']}")
        for err in mcp_result["errors"]:
            print_fn(f"  {_style('!', '31')} MCP 注册失败 ({err['client']}): {err['error']}")

    # Summary & quick-start tips
    if asr_result.get("error"):
        print_fn(_style("\n=== 安装完成（注意：语音 ASR 尚未配置成功）===", "1;33"))
        print_fn(f"  {_style('!', '31')} 本地/远程 ASR 配置失败：{asr_result['error']}")
        retry_engine = "qwen3-asr" if asr_result.get("action") == "local_qwen3" else "whisper"
        print_fn(f"  {_style('→', '33')} 请稍后单独运行 `{cli_cmd} asr setup --engine {retry_engine}` 完成 ASR 配置。\n")
    else:
        print_fn(_style("\n=== 安装完成 ===", "1;32"))
    if shim_result.get("installed") and not doctor["bin_dir_in_path"]:
        cmd_label = " / ".join(f"`{Path(p).name}`" for p in shim_result.get("installed_shims", [])) or f"`{cli_cmd}`"
        print_fn(_style(f"⚠ 先在当前终端执行以下命令，让 {cmd_label} 立即生效：", "1;33"))
        print_fn(f'  export PATH="{target_bin}:$PATH"')
        print_fn(f'  # 永久生效：echo \'export PATH="{target_bin}:$PATH"\' >> ~/.zshrc  # 或 ~/.bashrc\n')

    vault_display = vault_result["vault_path"] if vault_result else str(candidate_vault)
    print_fn("可在终端设置默认 Vault（可选，同样兼容 KW_VAULT）：")
    print_fn(f'  export TRANSFOLIO_VAULT="{vault_display}"')

    print_fn("\n下一步快速上手：")
    print_fn("  路径 A · 通过 AI Agent 体验完整工作流（推荐）：")
    print_fn(f'    {cli_cmd} agent  # 自动挂载本地 MCP 与 Vault（或传 --vault "{vault_display}"）')
    print_fn("    进入后直接粘贴：")
    print_fn(f'    「请使用 TransFolio 技能（Vault: {vault_display}），采集 https://arxiv.org/abs/2505.17612，生成并校验整理稿，封存审稿卡片后等我批准再发布。」')
    print_fn("  路径 B · 30 秒本地完整演示（无需联网/无需 Agent）：")
    print_fn(f"    {cli_cmd} demo --human")
    print_fn("    （自动创建带论文、播客、已发布主题与待审 Dreaming 提案的演示 Vault；任意查询命令都可加 `--human` 获得终端友好输出，如 "
             f"`{cli_cmd} status --human`）")
    print_fn("  路径 C · 按需开启本地语音转录（播客/无字幕视频）：")
    print_fn(f"    {cli_cmd} asr setup")
    print_fn(f"    （Apple Silicon 默认 Qwen3-ASR，其他平台可用 `{cli_cmd} asr setup --engine whisper`）")

    uninstall_cmd = shlex.quote(str(folio_bin)) if folio_bin is not None else cli_cmd
    uninstall_cmd += " setup --uninstall"
    if bin_dir is not None:
        uninstall_cmd += f" --bin-dir {shlex.quote(str(target_bin))}"
    print_fn("\n随时可无损卸载（绝不删 Vault）：")
    print_fn(f"  {uninstall_cmd}\n")

    return {
        "doctor": doctor,
        "shim": shim_result,
        "skills": skill_result,
        "mcp": mcp_result,
        "vault": vault_result,
        "asr": asr_result,
    }
