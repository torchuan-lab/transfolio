"""Atomic staging for validated Vault artifacts."""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

from . import CONTRACT_VERSION
from .errors import ErrorCode, WikiError
from .vault import (
    BRIEFING_NAV_END,
    BRIEFING_NAV_START,
    LEGACY_START_HERE_MD,
    START_HERE_MD,
    Vault,
    atomic_write_json,
    atomic_write_text,
    run_git,
    sha256_bytes,
)


class StagingSandbox:
    def __init__(self, vault: Vault, target_dir: Path):
        self.vault = vault
        self.target_dir = vault.checked_path(target_dir)
        self.token = secrets.token_hex(8)
        self.staged: dict[str, Path] = {}
        self.committed = False

    def __enter__(self) -> "StagingSandbox":
        if not self.target_dir.is_relative_to(self.vault.library_dir):
            raise ValueError("Staging directory must be under library/")
        self.target_dir.mkdir(parents=True, exist_ok=True)
        return self

    def stage_path(self, filename: str) -> Path:
        target = self.vault.checked_path(self.target_dir / filename)
        if target.parent != self.target_dir:
            raise ValueError("Staged files must share the target directory")
        path = self.vault.checked_path(self.target_dir / f".staging-{self.token}-{filename}")
        self.staged[filename] = path
        return path

    def write_text(self, target_filename: str, content: str) -> Path:
        path = self.stage_path(target_filename); path.write_text(content, encoding="utf-8"); return path

    def write_json(self, target_filename: str, payload: Any) -> Path:
        return self.write_text(target_filename, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def commit(self) -> None:
        for filename, staged in self.staged.items():
            os.replace(staged, self.vault.checked_path(self.target_dir / filename))
        self.committed = True

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self.committed:
            for path in self.staged.values():
                path.unlink(missing_ok=True)


BRIEFING_MARKER = "<!-- transfolio:briefing -->"
BRIEFING_JOURNAL = ".knowledge-wiki/briefings/.promotion.json"
_BRIEFING_INDEX = "briefings/_index.md"
_BRIEFING_GUIDE = "START_HERE.md"
_ISSUE_FILE_RE = re.compile(r"briefings/(daily|weekly)/([0-9]{4}-(?:[0-9]{2}-[0-9]{2}|W[0-9]{2}))\.md")
_SHA_RE = re.compile(r"[0-9a-f]{64}")


def _require_clear_briefing_journal(vault: Vault) -> None:
    if vault.checked_path(vault.root / BRIEFING_JOURNAL).exists():
        raise WikiError(
            ErrorCode.GIT_DIRTY_CONFLICT,
            "A briefing write was interrupted.",
            {"command": "folio briefing build", "path": BRIEFING_JOURNAL},
        )


@contextmanager
def read_briefing_lock(vault: Vault) -> Iterator[None]:
    """Read under a shared Vault lock without creating a lock file."""
    lock_path = vault.checked_path(vault.lock_path)
    busy = WikiError(
        ErrorCode.LOCK_TIMEOUT,
        "The Vault is busy. Try reading the briefing again.",
        {"action": "Retry folio briefing show."},
    )
    if not lock_path.exists():
        _require_clear_briefing_journal(vault)
        yield
        if lock_path.exists():
            raise busy
        return
    if not lock_path.is_file():
        raise WikiError(ErrorCode.SCOPE_VIOLATION, "The Vault lock is not a regular file.")
    with lock_path.open("rb") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise busy from exc
        _require_clear_briefing_journal(vault)
        yield


def _managed_briefing_json(data: str, period: str, key: str) -> bool:
    try:
        ir = json.loads(data)
    except ValueError:
        return False
    if not isinstance(ir, dict):
        return False
    version = ir.get("schema_version")
    if type(version) is int and version > 1:
        raise WikiError(
            ErrorCode.UNSUPPORTED_VAULT_VERSION,
            f"Briefing schema version {version} is newer than the supported maximum 1.",
            {"found_version": version, "supported_max_version": 1, "action": "folio update"},
        )
    return (
        type(version) is int and version == 1
        and ir.get("contract_version") == CONTRACT_VERSION
        and ir.get("period") == period and ir.get("key") == key
        and ir.get("rendered_files") == [f"briefings/{period}/{key}.md"]
    )


def _briefing_targets(vault: Vault, files: dict[str, str]) -> list[Path]:
    issues = [match for path in files if (match := _ISSUE_FILE_RE.fullmatch(path))]
    if len(issues) != 1:
        raise WikiError(ErrorCode.SCOPE_VIOLATION, "A briefing write must target one canonical issue.")
    issue = issues[0]
    period, key = issue.groups()
    try:
        if period == "daily":
            canonical = date.fromisoformat(key).isoformat()
        else:
            year, week = date.fromisocalendar(int(key[:4]), int(key[6:]), 1).isocalendar()[:2]
            canonical = f"{year:04d}-W{week:02d}"
    except ValueError as exc:
        raise WikiError(ErrorCode.SCOPE_VIOLATION, "Invalid briefing issue path.") from exc
    if key != canonical:
        raise WikiError(ErrorCode.SCOPE_VIOLATION, "Invalid briefing issue path.")
    ir = f".knowledge-wiki/briefings/{period}/{key}.json"
    ordered = [issue[0], ir, _BRIEFING_INDEX]
    if _BRIEFING_GUIDE in files:
        ordered.append(_BRIEFING_GUIDE)
    if set(files) != set(ordered):
        raise WikiError(ErrorCode.SCOPE_VIOLATION, "Unexpected path in a briefing write.")
    paths = [vault.checked_path(vault.root / name) for name in ordered]
    if not vault.checked_path(vault.root / ".git").is_dir():
        raise WikiError(ErrorCode.GIT_DIRTY_CONFLICT, "Briefing writes require the Vault's own Git directory.")
    ignored = run_git(vault.root, ["check-ignore", "--", *ordered, BRIEFING_JOURNAL], check=False)
    if ignored.returncode or set(ignored.stdout.splitlines()) != {*ordered, BRIEFING_JOURNAL}:
        raise WikiError(
            ErrorCode.GIT_DIRTY_CONFLICT,
            "Briefing paths must be ignored by the Vault's Git repository.",
            {"paths": [name for name in [*ordered, BRIEFING_JOURNAL] if name not in ignored.stdout.splitlines()]},
        )
    if not _managed_briefing_json(files[ir], period, key):
        raise WikiError(ErrorCode.INVALID_INPUT, "The briefing snapshot does not identify its issue.")
    if any(BRIEFING_MARKER not in files[name].splitlines() for name in (issue[0], _BRIEFING_INDEX)):
        raise WikiError(ErrorCode.INVALID_INPUT, "Briefing Markdown needs a managed marker.")
    return paths


def _guide_outside_nav(text: str) -> tuple[str, str] | None:
    lines = text.splitlines(keepends=True)
    starts = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == BRIEFING_NAV_START]
    ends = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == BRIEFING_NAV_END]
    if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
        return None
    return "".join(lines[:starts[0] + 1]), "".join(lines[ends[0]:])


def _read_briefing_target(target: Path) -> bytes | None:
    if not target.exists():
        return None
    if not target.is_file():
        raise WikiError(ErrorCode.SCOPE_VIOLATION, f"Briefing target is not a regular file: {target.name}")
    return target.read_bytes()


def _prepare_briefing_entries(
    vault: Vault, targets: list[Path], files: dict[str, str],
) -> dict[str, dict[str, str | None]]:
    entries: dict[str, dict[str, str | None]] = {}
    for target in targets:
        relative = vault.relpath(target)
        content = files[relative]
        previous = _read_briefing_target(target)
        text = previous.decode("utf-8") if previous is not None else None
        managed = True
        if relative == _BRIEFING_GUIDE:
            guide = START_HERE_MD if text == LEGACY_START_HERE_MD else text
            outside = _guide_outside_nav(guide) if guide is not None else None
            managed = outside is not None and outside == _guide_outside_nav(content)
        elif text is not None and target.suffix == ".json":
            managed = _managed_briefing_json(text, target.parent.name, target.stem)
        elif text is not None:
            managed = BRIEFING_MARKER in text.splitlines()
        if not managed:
            raise WikiError(
                ErrorCode.GIT_DIRTY_CONFLICT,
                f"Refusing to replace an unmanaged briefing file: {relative}",
                {"path": relative},
            )
        entries[relative] = {
            "before_sha256": sha256_bytes(previous) if previous is not None else None,
            "content": content,
        }
    return entries


def _apply_briefing_entries(
    vault: Vault, targets: list[Path], files: dict[str, str], expected: dict[str, str | None],
) -> None:
    writes: list[tuple[Path, str]] = []
    for target in targets:
        relative = vault.relpath(target)
        content = files[relative]
        previous = _read_briefing_target(target)
        if previous == content.encode("utf-8"):
            continue
        current_sha = sha256_bytes(previous) if previous is not None else None
        if current_sha != expected[relative]:
            raise WikiError(
                ErrorCode.GIT_DIRTY_CONFLICT,
                f"A briefing file changed during publication: {relative}",
                {"path": relative, "journal": BRIEFING_JOURNAL},
            )
        writes.append((target, content))
    for target, content in writes:
        atomic_write_text(vault.checked_path(target), content)


def recover_briefing(vault: Vault) -> None:
    """Resume a checked, interrupted batch while the caller holds the Vault write lock."""
    journal = vault.checked_path(vault.root / BRIEFING_JOURNAL)
    text = _read_briefing_target(journal)
    if text is None:
        return
    try:
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError
        expected: dict[str, str | None] = {}
        files: dict[str, str] = {}
        for relative, entry in payload.items():
            before = entry["before_sha256"]
            content = entry["content"]
            if not isinstance(content, str) or (
                before is not None and (not isinstance(before, str) or not _SHA_RE.fullmatch(before))
            ):
                raise ValueError
            files[relative] = content
            expected[relative] = before
    except (TypeError, KeyError, ValueError) as exc:
        raise WikiError(
            ErrorCode.INVALID_INPUT, "The briefing journal is invalid.", {"path": BRIEFING_JOURNAL},
        ) from exc
    targets = _briefing_targets(vault, files)
    _prepare_briefing_entries(vault, targets, files)
    _apply_briefing_entries(vault, targets, files, expected)
    journal.unlink()


def promote_briefing(vault: Vault, files: dict[str, str]) -> None:
    """Publish a validated issue and archive, with a journal for multi-file recovery."""
    _require_clear_briefing_journal(vault)
    targets = _briefing_targets(vault, files)
    entries = _prepare_briefing_entries(vault, targets, files)
    journal = vault.checked_path(vault.root / BRIEFING_JOURNAL)
    atomic_write_json(journal, entries)
    _apply_briefing_entries(vault, targets, files, {path: entry["before_sha256"] for path, entry in entries.items()})
    journal.unlink()
