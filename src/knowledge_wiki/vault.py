"""Vault initialization, Git management, path safety, and cross-process locking."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import CONTRACT_VERSION, SCHEMA_VERSION
from .errors import ErrorCode, WikiError

STATE_DIRNAME = ".knowledge-wiki"
CONFIG_FILENAME = "config.json"
LOCK_FILENAME = "vault.lock"
FORMAL_PATHS = ("wiki/", ".knowledge-wiki/topics/")
VAULT_FORMAT_VERSION = 2
SUPPORTED_MAX_VAULT_FORMAT_VERSION = 2
AUTONOMY_MODES = ("autonomous", "supervised")
DEFAULT_AUTONOMY_MODE = "autonomous"
METRIC_ALLOWED_FIELDS = frozenset({"ts", "task", "slot", "provider", "model", "prompt_tokens", "completion_tokens", "duration_ms", "audio_seconds", "chunks", "validation_passed", "retries", "is_local"})


def user_config_path(*, home_dir: Path | None = None) -> Path:
    """Return the user-level TransFolio config file path (~/.config/transfolio/config.json)."""
    if home_dir is None:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg:
            return Path(xdg).expanduser() / "transfolio" / CONFIG_FILENAME
    home = (home_dir or Path.home()).expanduser().resolve()
    return home / ".config" / "transfolio" / CONFIG_FILENAME


def read_user_default_vault(*, home_dir: Path | None = None) -> Path | None:
    """Return the persisted default Vault path if it still exists as an initialized Vault."""
    cfg_path = user_config_path(home_dir=home_dir)
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        raw = data.get("default_vault") if isinstance(data, dict) else None
        if isinstance(raw, str) and raw.strip():
            candidate = Path(raw).expanduser().resolve()
            if (candidate / STATE_DIRNAME / CONFIG_FILENAME).is_file():
                return candidate
    except (OSError, ValueError):
        return None
    return None


def write_user_default_vault(vault_path: Path, *, home_dir: Path | None = None) -> Path:
    """Persist the user's active default Vault path in ~/.config/transfolio/config.json."""
    resolved = vault_path.expanduser().resolve()
    cfg_path = user_config_path(home_dir=home_dir)
    existing: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}
    existing["default_vault"] = str(resolved)
    existing["updated_at"] = utc_now_iso()
    atomic_write_json(cfg_path, existing)
    return cfg_path


def resolve_vault_path(
    cli_vault: str | Path | None = None,
    *,
    cwd: Path | None = None,
    home_dir: Path | None = None,
) -> Path:
    """Resolve the active Vault from CLI, env, cwd, saved default config, or conventional home."""
    if cli_vault and str(cli_vault).strip():
        return Path(cli_vault).expanduser()
    for key in ("TRANSFOLIO_VAULT", "KW_VAULT"):
        value = os.environ.get(key, "").strip()
        if value:
            return Path(value).expanduser()
    base = (cwd or Path.cwd()).expanduser()
    search_base = base.resolve()
    for candidate in (search_base, *search_base.parents):
        if (candidate / STATE_DIRNAME / CONFIG_FILENAME).is_file():
            return candidate
    cwd_vault = search_base / "vault"
    if (cwd_vault / STATE_DIRNAME / CONFIG_FILENAME).is_file():
        return cwd_vault
    saved = read_user_default_vault(home_dir=home_dir)
    if saved is not None:
        return saved
    home_vault = (home_dir or Path.home()).expanduser().resolve() / ".transfolio" / "vault"
    if (home_vault / STATE_DIRNAME / CONFIG_FILENAME).is_file():
        return home_vault
    return base / "vault"

DEFAULT_GITIGNORE = """# Knowledge Wiki: Git tracks only formal wiki pages, index, and published topic relations.
briefings/
notes/
.knowledge-wiki/*
!.knowledge-wiki/topics/
START_HERE.md
sources/
library/
reviews/
.obsidian/
.DS_Store
"""

BRIEFING_NAV_START = "<!-- transfolio:briefing-nav:start -->"
BRIEFING_NAV_END = "<!-- transfolio:briefing-nav:end -->"

START_HERE_MD = f"""---
title: Start Here — TransFolio Vault Guide
type: vault-guide
---

# Welcome to Your TransFolio Vault

Start browsing published knowledge from [[wiki/_index|Published Wiki Index]].

{BRIEFING_NAV_START}
{BRIEFING_NAV_END}

## Folder Map / 目录说明

| Folder | Role / 用途 |
| --- | --- |
| `sources/` | Content-addressed primary evidence (`evidence.md` with line numbers & timestamps) / 原始证据快照 |
| `library/` | Reading manuscripts (`digest.md`) & validation reports / 整理稿与校验报告 |
| `reviews/` | Pending review cards, diffs, and verbatim citations / 待审提案与差异卡片 |
| `briefings/` | Daily & weekly briefings / 日报与周报速览 |
| `notes/` | User freeform personal notes, never touched by TransFolio / 用户自由手写安全区 |
| `wiki/` | Git-tracked published topic pages & `_index.md` / 已发布的正式主题页 |

## Important Guardrail / 重要提示

> [!WARNING]
> `wiki/` and `.knowledge-wiki/topics/` are managed by Git-atomic transactions.
> **Do not edit files inside `wiki/` directly in Obsidian** — direct edits will cause `GIT_DIRTY_CONFLICT` during publish or Dreaming.
> Instead, use the `prepare` / `amend` / `seal` / `publish` workflow (or ask your AI Agent to revise the proposal).

If you accidentally edited a file inside `wiki/`, inspect or restore it from a terminal in this Vault:

```bash
git status -- wiki .knowledge-wiki/topics
git diff -- wiki
git checkout -- wiki .knowledge-wiki/topics
```

## Quick Commands / 常用命令

```bash
folio status       # Read-only overview of sources, topics, and pending proposals
folio proposals    # List pending review proposals
folio topics       # List published topics from Git HEAD
```

_This guide (`START_HERE.md`) is Git-ignored — feel free to customize or delete it anytime._
"""
LEGACY_START_HERE_MD = START_HERE_MD.replace(f"{BRIEFING_NAV_START}\n{BRIEFING_NAV_END}\n\n", "", 1)

INITIAL_INDEX_MD = """---
title: Knowledge Wiki Index
type: wiki-index
updated: {updated}
---

# Knowledge Wiki Index

_尚无已发布主题页。通过 `folio prepare`、`folio seal` 与 `folio publish` 发布第一个主题。_
"""


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp with second precision."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data: bytes) -> str:
    """Return hex SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    """Return hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via a temporary file in the same directory."""
    atomic_write_bytes(path, content.encode("utf-8"))


def atomic_write_bytes(
    path: Path, content: bytes, *, mode: int | None = None, temporary_prefix: str | None = None,
) -> None:
    """Replace a file atomically with exact bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=temporary_prefix or f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            if mode is not None:
                os.fchmod(fh.fileno(), mode)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write deterministic UTF-8 JSON."""
    content = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    atomic_write_text(path, content)


def run_git(
    vault_path: Path, args: list[str], *, check: bool = True, index_file: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a git subprocess scoped strictly to the given vault directory."""
    env = os.environ.copy()
    for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE", "GIT_PREFIX",
    ):
        env.pop(key, None)
    if index_file is not None:
        env["GIT_INDEX_FILE"] = str(Vault(vault_path, vault_path).checked_path(index_file))
    try:
        proc = subprocess.run(
            ["git", "-C", str(vault_path), *args],
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )
    except FileNotFoundError as exc:
        raise WikiError(
            ErrorCode.GIT_UNAVAILABLE,
            "git executable was not found in PATH.",
            repair_hints={"action": "Install git and ensure it is available on PATH."},
        ) from exc
    # Decode without universal newline translation so Git blobs can round-trip byte for byte.
    result = subprocess.CompletedProcess(
        proc.args, proc.returncode, proc.stdout.decode("utf-8", "surrogateescape"),
        proc.stderr.decode("utf-8", "surrogateescape"),
    )
    if check and result.returncode != 0:
        raise WikiError(
            ErrorCode.GIT_DIRTY_CONFLICT,
            f"git {' '.join(args)} failed: {(result.stderr or result.stdout).strip()}",
            repair_hints={"git_args": args, "returncode": result.returncode},
        )
    return result


def read_git_blob(vault: Vault, commit: str, path: str) -> bytes | None:
    """Read exact bytes of a committed blob, or return None if it is absent."""
    result = run_git(vault.root, ["cat-file", "blob", f"{commit}:{path}"], check=False)
    return result.stdout.encode("utf-8", "surrogateescape") if result.returncode == 0 else None


def check_formal_tree_clean(vault: Vault) -> None:
    """Reject staged, unstaged, and untracked changes under formal paths."""
    vault.checked_path(vault.wiki_dir)
    vault.checked_path(vault.topic_relations_dir)
    proc = run_git(vault.root, [
        "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all",
        "--no-renames", "--ignored=matching", "-z", "--", *FORMAL_PATHS,
    ])
    changes = proc.stdout.rstrip("\0").split("\0") if proc.stdout else []
    if changes:
        raise WikiError(
            ErrorCode.GIT_DIRTY_CONFLICT,
            "Formal wiki paths contain uncommitted changes.",
            repair_hints={
                "changes": changes,
                "action": "Formal wiki/ files are Git-managed and should not be edited directly in Obsidian. Inspect local edits with git diff, or discard accidental edits before retrying.",
                "example_commands": [
                    f'git -C "{vault.root}" status -- wiki .knowledge-wiki/topics',
                    f'git -C "{vault.root}" diff -- wiki',
                    f'git -C "{vault.root}" checkout -- wiki .knowledge-wiki/topics',
                ],
            },
        )


def check_git_author(vault_path: Path) -> tuple[str, str]:
    """Verify git user.name and user.email are configured before creating commits."""
    name = run_git(vault_path, ["config", "user.name"], check=False).stdout.strip()
    email = run_git(vault_path, ["config", "user.email"], check=False).stdout.strip()
    if not name or not email:
        missing = []
        if not name:
            missing.append("user.name")
        if not email:
            missing.append("user.email")
        raise WikiError(
            ErrorCode.GIT_AUTHOR_MISSING,
            f"Git author configuration missing: {', '.join(missing)}.",
            repair_hints={
                "missing_keys": missing,
                "example_commands": [
                    f'git -C "{vault_path}" config user.name "Your Name"',
                    f'git -C "{vault_path}" config user.email "you@example.com"',
                ],
            },
        )
    return name, email


@dataclass(frozen=True)
class Vault:
    """Parameterized handle to a single Knowledge Wiki Vault."""

    root: Path
    attachments_dir: Path

    @property
    def state_dir(self) -> Path:
        return self.root / STATE_DIRNAME

    @property
    def config_path(self) -> Path:
        return self.state_dir / CONFIG_FILENAME

    @property
    def lock_path(self) -> Path:
        return self.state_dir / LOCK_FILENAME

    @property
    def sources_dir(self) -> Path:
        return self.root / "sources"

    @property
    def library_dir(self) -> Path:
        return self.root / "library"

    @property
    def wiki_dir(self) -> Path:
        return self.root / "wiki"

    @property
    def reviews_dir(self) -> Path:
        return self.root / "reviews"

    @property
    def source_registry_dir(self) -> Path:
        return self.state_dir / "sources"

    @property
    def topic_relations_dir(self) -> Path:
        return self.state_dir / "topics"

    @property
    def runs_dir(self) -> Path:
        return self.state_dir / "runs"

    @property
    def transactions_dir(self) -> Path:
        return self.state_dir / "transactions"

    @property
    def briefings_dir(self) -> Path:
        return self.root / "briefings"

    @property
    def notes_dir(self) -> Path:
        return self.root / "notes"

    @property
    def metrics_dir(self) -> Path:
        return self.state_dir / "metrics"

    def relpath(self, target: Path) -> str:
        """Return POSIX vault-relative path, enforcing containment within vault root."""
        resolved = target.resolve()
        root_resolved = self.root.resolve()
        try:
            return resolved.relative_to(root_resolved).as_posix()
        except ValueError as exc:
            raise WikiError(
                ErrorCode.SCOPE_VIOLATION,
                f"Path escapes vault boundary: {target}",
                repair_hints={"vault_root": str(root_resolved), "target": str(resolved)},
            ) from exc

    def git_head(self) -> str:
        """Return current Git HEAD SHA."""
        git_dir = self.checked_path(self.root / ".git")
        if not git_dir.is_dir():
            raise WikiError(ErrorCode.GIT_DIRTY_CONFLICT, "Vault requires its own Git directory.")
        return run_git(self.root, ["rev-parse", "HEAD"]).stdout.strip()

    def checked_path(self, target: Path) -> Path:
        """Reject vault paths that resolve through aliases or escape the vault."""
        relative = self.relpath(target)
        root = self.root
        if not target.is_relative_to(root):
            # Accept alternate spellings of the vault itself, such as macOS /tmp.
            root = next((parent for parent in reversed(target.parents) if parent.resolve() == root), root)
        if not target.is_relative_to(root) or relative != target.relative_to(root).as_posix():
            raise WikiError(ErrorCode.SCOPE_VIOLATION, f"Unexpected path alias: {target}")
        return self.root / relative

    @contextlib.contextmanager
    def write_lock(self, *, timeout_seconds: float = 10.0) -> Iterator[None]:
        """Acquire an exclusive cross-process file lock for mutating vault metadata."""
        self.checked_path(self.lock_path)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout_seconds
        with self.lock_path.open("a+", encoding="utf-8") as lock_file:
            while True:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise WikiError(
                            ErrorCode.LOCK_TIMEOUT,
                            f"Timed out waiting for vault lock: {self.lock_path}",
                            repair_hints={"lock_path": str(self.lock_path)},
                        ) from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def record_local_metric(vault: Vault, record: dict[str, Any]) -> Path:
    """Append a privacy-filtered local runtime metric."""
    sanitized = {key: value for key, value in record.items() if key in METRIC_ALLOWED_FIELDS}
    ts = str(sanitized.get("ts") or utc_now_iso())
    sanitized["ts"] = ts
    month = ts[:7] if re.fullmatch(r"\d{4}-\d{2}", ts[:7]) else utc_now_iso()[:7]
    path = vault.checked_path(vault.metrics_dir / f"{month}.jsonl")
    vault.metrics_dir.mkdir(parents=True, exist_ok=True)
    line = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":")) + "\n"
    with vault.write_lock():
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line)
    return path


def load_vault(vault_path: Path) -> Vault:
    """Load an already-initialized Vault strictly from the provided path."""
    root = vault_path.expanduser().resolve()
    config_path = root / STATE_DIRNAME / CONFIG_FILENAME
    Vault(root, root).checked_path(config_path)
    if not config_path.is_file():
        raise WikiError(
            ErrorCode.VAULT_NOT_INITIALIZED,
            f"Vault is not initialized at {root}",
            repair_hints={
                "command": f'folio init "{root}"',
                "resolution_order": "--vault > TRANSFOLIO_VAULT > KW_VAULT > current/parent Vault > ./vault",
                "hint": "Pass --vault <path>, set export TRANSFOLIO_VAULT=<path>, or run from inside an initialized Vault directory.",
            },
        )
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WikiError(
            ErrorCode.VAULT_NOT_INITIALIZED,
            f"Corrupted vault config at {config_path}: {exc}",
            repair_hints={"config_path": str(config_path)},
        ) from exc

    if not isinstance(config, dict):
        raise WikiError(ErrorCode.VAULT_NOT_INITIALIZED, f"Vault config must be a JSON object: {config_path}", repair_hints={"config_path": str(config_path)})
    parse_vault_format_version(config, config_path=config_path)
    attachments_raw = config.get("attachments_dir")
    if attachments_raw:
        attachments_dir = Path(attachments_raw).expanduser()
        if not attachments_dir.is_absolute():
            attachments_dir = (root / attachments_dir).resolve()
    else:
        attachments_dir = (root.parent / f"{root.name}-attachments").resolve()

    return Vault(root=root, attachments_dir=attachments_dir)


def normalize_language_tag(value: str) -> str | None:
    """Normalize ordinary language tags and POSIX locales."""
    tag = value.strip().split(".", 1)[0].split("@", 1)[0].replace("_", "-")
    if not re.fullmatch(r"[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})*", tag) or tag.lower() in {"und", "auto"}:
        return None
    language, *subtags = tag.lower().split("-")
    return "-".join([language, *(part.upper() if len(part) == 2 else
                                  part.title() if len(part) == 4 and part.isalpha() else part
                                  for part in subtags)])


def detect_system_language() -> str:
    """Read locale settings without changing the process locale."""
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(name)
        if value:
            tag = normalize_language_tag(value)
            if tag:
                return tag
            break
    if sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["/usr/bin/defaults", "read", "-g", "AppleLocale"],
                capture_output=True, text=True, timeout=2, check=True,
            )
            tag = normalize_language_tag(result.stdout)
            if tag:
                return tag
        except (OSError, subprocess.SubprocessError):
            pass
    return "en"


def _validate_preferred_language(value: str) -> str:
    tag = normalize_language_tag(value)
    if not tag:
        raise WikiError(ErrorCode.INVALID_INPUT, "Provide a language tag such as en or zh-CN.")
    return tag


def read_preferred_language(vault: Vault) -> tuple[str, bool]:
    config = json.loads(vault.checked_path(vault.config_path).read_text(encoding="utf-8"))
    value = config.get("preferred_language")
    tag = normalize_language_tag(value) if isinstance(value, str) else None
    return (tag, True) if tag else (detect_system_language(), False)


def write_preferred_language(vault: Vault, value: str) -> str:
    tag = _validate_preferred_language(value)
    with vault.write_lock():
        config = read_vault_config(vault)
        config["preferred_language"] = tag
        save_vault_config(vault, config)
    return tag


def _validate_autonomy_mode(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if normalized not in AUTONOMY_MODES:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Unsupported autonomy mode {value!r}; choose one of: {', '.join(AUTONOMY_MODES)}.",
        )
    return normalized


def read_autonomy_mode(vault: Vault) -> tuple[str, bool]:
    """Return the Vault's autonomy mode ('autonomous' default or 'supervised') and whether configured."""
    config = read_vault_config(vault)
    raw = config.get("autonomy_mode")
    if isinstance(raw, str) and raw.strip().lower() in AUTONOMY_MODES:
        return raw.strip().lower(), True
    return DEFAULT_AUTONOMY_MODE, False


def write_autonomy_mode(vault: Vault, value: str) -> str:
    """Persist the Vault's autonomy mode ('autonomous' or 'supervised')."""
    mode = _validate_autonomy_mode(value)
    with vault.write_lock():
        config = read_vault_config(vault)
        config["autonomy_mode"] = mode
        save_vault_config(vault, config)
    return mode


_SECRET_KEY = re.compile(r"(?:^|_)(?:api_key|secret|token|cookie|password|authorization)$", re.IGNORECASE)
_SECRET_VALUE = re.compile(r"(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,}|^(?i:bearer)\s+\S+|(?:^|[;\s])(?i:sessionid)=[^\s;]+)")


def assert_no_plaintext_secrets(payload: Any, *, _path: str = "") -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            field_path = f"{_path}.{key}" if _path else str(key)
            if isinstance(key, str) and _SECRET_KEY.search(key):
                _raise_secret_error(field_path)
            assert_no_plaintext_secrets(value, _path=field_path)
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            assert_no_plaintext_secrets(value, _path=f"{_path}[{index}]")
    elif isinstance(payload, str) and _SECRET_VALUE.search(payload):
        _raise_secret_error(_path)


def _raise_secret_error(field_path: str) -> None:
    raise WikiError(ErrorCode.INVALID_INPUT, "Refusing to persist plaintext credentials in vault configuration.", repair_hints={
        "field": field_path or "<root>",
        "action": "Store an environment variable name such as api_key_env instead of plaintext secrets.",
    })


def read_vault_config(vault: Vault) -> dict[str, Any]:
    path = vault.checked_path(vault.config_path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WikiError(ErrorCode.VAULT_NOT_INITIALIZED, f"Corrupted vault config at {path}: {exc}", repair_hints={"config_path": str(path)}) from exc
    if not isinstance(payload, dict):
        raise WikiError(ErrorCode.VAULT_NOT_INITIALIZED, f"Vault config must be a JSON object: {path}", repair_hints={"config_path": str(path)})
    return payload


def save_vault_config(vault: Vault, config: dict[str, Any]) -> None:
    assert_no_plaintext_secrets(config)
    atomic_write_json(vault.checked_path(vault.config_path), config)


def parse_vault_format_version(config: dict[str, Any], *, config_path: Path | None = None) -> int:
    version = config.get("vault_format_version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise WikiError(ErrorCode.VAULT_NOT_INITIALIZED, f"Invalid vault_format_version in {config_path or 'vault config'}.", repair_hints={"config_path": str(config_path) if config_path else None})
    if version > SUPPORTED_MAX_VAULT_FORMAT_VERSION:
        raise WikiError(ErrorCode.UNSUPPORTED_VAULT_VERSION, f"Vault format version {version} is newer than supported maximum {SUPPORTED_MAX_VAULT_FORMAT_VERSION}.", repair_hints={"found_version": version, "supported_max_version": SUPPORTED_MAX_VAULT_FORMAT_VERSION, "action": "folio update"})
    return version


def read_link_style(vault: Vault) -> str:
    """Return the preferred digest link syntax, defaulting to portable Markdown."""
    config = json.loads(vault.checked_path(vault.config_path).read_text(encoding="utf-8"))
    if config.get("link_style") == "obsidian_wikilink":
        return "obsidian_wikilink"
    return "standard_markdown"


def read_glossary(vault: Vault) -> dict[str, Any]:
    """Read optional digest spelling and translation context from a regular Vault file."""
    path = vault.checked_path(vault.state_dir / "glossary.json")
    if not path.is_file():
        return {}
    try:
        glossary = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return glossary if isinstance(glossary, dict) else {}


def iter_glossary_entries(glossary: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(glossary, dict):
        return []
    reserved = {"entries", "terms", "whitelist", "do_not_translate", "schema_version", "version", "updated_at", "description", "notes"}
    entries: list[dict[str, Any]] = []

    def add_mapping_entry(key: Any, value: Any) -> None:
        term = key.strip() if isinstance(key, str) else ""
        if isinstance(value, str):
            entry = {"term": term}
            if value.strip():
                entry["target"] = value.strip()
            if term:
                entries.append(entry)
        elif isinstance(value, dict):
            entry = dict(value)
            if term and (not isinstance(entry.get("term"), str) or not entry["term"].strip()):
                entry["term"] = term
            entries.append(entry)

    has_container = False
    for name in ("entries", "terms", "whitelist", "do_not_translate"):
        values = glossary.get(name)
        if isinstance(values, list):
            has_container = True
            for item in values:
                if isinstance(item, str):
                    if item.strip():
                        entries.append({"term": item.strip()})
                elif isinstance(item, dict):
                    entries.append(dict(item))
        elif isinstance(values, dict):
            has_container = True
            for key, value in values.items():
                add_mapping_entry(key, value)
    if not has_container:
        for key, value in glossary.items():
            if key not in reserved and isinstance(value, (str, dict)):
                add_mapping_entry(key, value)
    return entries


def extract_glossary_terms(glossary: dict[str, Any]) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for entry in iter_glossary_entries(glossary):
        values = [entry.get("term"), entry.get("source"), entry.get("from")]
        aliases = entry.get("aliases")
        if isinstance(aliases, list):
            values.extend(aliases)
        values.extend((entry.get("preferred"), entry.get("target")))
        for value in values:
            if isinstance(value, str) and value.strip() and value.strip() not in seen:
                term = value.strip()
                seen.add(term)
                terms.append(term)
    return terms


def init_vault(
    vault_path: Path,
    *,
    attachments_dir: Path | None = None,
    preferred_language: str | None = None,
    autonomy_mode: str | None = None,
) -> dict[str, Any]:
    """Initialize a fresh Knowledge Wiki Vault, Git repository, and initial index."""
    root = vault_path.expanduser().resolve()
    config_path = root / STATE_DIRNAME / CONFIG_FILENAME
    if config_path.exists():
        raise WikiError(
            ErrorCode.VAULT_ALREADY_INITIALIZED,
            f"Vault is already initialized at {root}",
            repair_hints={"vault_path": str(root), "config_path": str(config_path)},
        )

    if root.exists() and any(root.iterdir()):
        # Allow initializing inside an empty git repo (e.g. only .git present), refuse non-empty user dir.
        non_git_entries = [p.name for p in root.iterdir() if p.name != ".git"]
        if non_git_entries:
            raise WikiError(
                ErrorCode.INVALID_INPUT,
                f"Target vault directory is not empty: {root}",
                repair_hints={
                    "existing_entries": non_git_entries[:10],
                    "action": "Choose an empty or new directory for `folio init`.",
                },
            )

    language = detect_system_language() if preferred_language is None else _validate_preferred_language(preferred_language)
    autonomy = DEFAULT_AUTONOMY_MODE if autonomy_mode is None else _validate_autonomy_mode(autonomy_mode)
    root.mkdir(parents=True, exist_ok=True)

    # Initialize git repository first so git config checks can inspect repo or global config.
    if not (root / ".git").exists():
        run_git(root, ["init", "-b", "main"])

    # Verify git author config before making any commits.
    author_name, author_email = check_git_author(root)

    if attachments_dir is None:
        resolved_attachments = (root.parent / f"{root.name}-attachments").resolve()
    else:
        resolved_attachments = attachments_dir.expanduser().resolve()
    resolved_attachments.mkdir(parents=True, exist_ok=True)

    vault = Vault(root=root, attachments_dir=resolved_attachments)

    for directory in (
        vault.sources_dir,
        vault.library_dir,
        vault.wiki_dir,
        vault.reviews_dir,
        vault.source_registry_dir,
        vault.topic_relations_dir,
        vault.runs_dir,
        vault.transactions_dir,
        vault.briefings_dir,
        vault.notes_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    now = utc_now_iso()
    atomic_write_text(root / ".gitignore", DEFAULT_GITIGNORE)
    atomic_write_text(root / "START_HERE.md", START_HERE_MD)
    atomic_write_text(vault.wiki_dir / "_index.md", INITIAL_INDEX_MD.format(updated=now[:10]))
    save_vault_config(
        vault,
        {
            "schema_version": SCHEMA_VERSION,
            "contract_version": CONTRACT_VERSION,
            "vault_format_version": VAULT_FORMAT_VERSION,
            "created_at": now,
            "attachments_dir": str(resolved_attachments),
            "preferred_language": language,
            "autonomy_mode": autonomy,
        },
    )

    run_git(root, ["add", ".gitignore", "wiki/_index.md"])
    run_git(root, ["commit", "-m", "chore(wiki): initialize knowledge wiki vault"])
    head = vault.git_head()

    return {
        "vault_path": str(root),
        "vault_format_version": VAULT_FORMAT_VERSION,
        "attachments_dir": str(resolved_attachments),
        "git_head": head,
        "preferred_language": language,
        "autonomy_mode": autonomy,
        "git_author": {"name": author_name, "email": author_email},
        "index_path": "wiki/_index.md",
        "start_here_path": "START_HERE.md",
        "obsidian_open_path": str(root),
        "prerequisites": {
            "git": True,
            "git_author": True,
            "attachments_dir_ready": resolved_attachments.is_dir(),
        },
    }


def inspect_vault_format(vault_path: Path) -> dict[str, Any]:
    root = vault_path.expanduser().resolve()
    config_path = root / STATE_DIRNAME / CONFIG_FILENAME
    base = {"vault_path": str(root), "supported_max_version": SUPPORTED_MAX_VAULT_FORMAT_VERSION}
    try:
        checked_config = Vault(root, root).checked_path(config_path)
    except WikiError as exc:
        return {**base, "vault_format_version": None, "unsupported": False, "suggested_command": None, "error": str(exc)}
    if not checked_config.is_file():
        return {**base, "vault_format_version": None, "unsupported": False, "suggested_command": None, "error": "Vault config is missing."}
    try:
        config = json.loads(checked_config.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("Vault config must be a JSON object.")
        version = config.get("vault_format_version", 1)
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError("Invalid vault_format_version.")
    except (OSError, json.JSONDecodeError, ValueError, WikiError) as exc:
        return {**base, "vault_format_version": None, "unsupported": False, "suggested_command": None, "error": str(exc)}
    unsupported = version > SUPPORTED_MAX_VAULT_FORMAT_VERSION
    return {**base, "vault_format_version": version, "unsupported": unsupported,
            "suggested_command": "folio update" if unsupported else None}
