"""Guarded, validated headless digest generation."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Protocol

from .digest import validate_digest
from .errors import ErrorCode, WikiError
from .vault import Vault, atomic_write_json

# This contract constant is specific to the headless digest validation boundary.
if not hasattr(ErrorCode, "VALIDATION_FAILED"):
    ErrorCode.VALIDATION_FAILED = "VALIDATION_FAILED"

DEFAULT_AUTO_DIGEST_CONFIG = {
    "enabled": False,
    "backend": "auto",
    "max_digests_per_run": 2,
    "max_digests_per_day": 3,
    "max_source_chars": 120000,
    "command_template": None,
}
VALID_DIGEST_BACKENDS = ("auto", "codex", "claude", "command")


def _validate_config(config: dict[str, Any]) -> dict[str, Any]:
    merged = {**DEFAULT_AUTO_DIGEST_CONFIG, **config}
    if not isinstance(merged["enabled"], bool):
        raise WikiError(ErrorCode.INVALID_INPUT, "enabled must be a boolean")
    if merged["backend"] not in VALID_DIGEST_BACKENDS:
        raise WikiError(ErrorCode.INVALID_INPUT, "Invalid digest backend")
    for name in ("max_digests_per_run", "max_digests_per_day", "max_source_chars"):
        value = merged[name]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise WikiError(
                ErrorCode.INVALID_INPUT, f"{name} must be a non-negative integer"
            )
    if merged["backend"] == "command" and not merged.get("command_template"):
        raise WikiError(
            ErrorCode.INVALID_INPUT, "command_template is required for command backend"
        )
    template = merged.get("command_template")
    if template is not None and not isinstance(template, str):
        raise WikiError(ErrorCode.INVALID_INPUT, "command_template must be a string")
    return merged


def read_auto_digest_config(vault: Vault) -> dict[str, Any]:
    try:
        raw = json.loads(vault.config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    config = raw.get("auto_digest", {}) if isinstance(raw, dict) else {}
    return {
        **DEFAULT_AUTO_DIGEST_CONFIG,
        **(config if isinstance(config, dict) else {}),
    }


def configure_auto_digest(
    vault: Vault,
    *,
    enabled: bool | None = None,
    backend: str | None = None,
    max_digests_per_run: int | None = None,
    max_digests_per_day: int | None = None,
    max_source_chars: int | None = None,
    command_template: str | None = None,
) -> dict[str, Any]:
    with vault.write_lock():
        try:
            raw = json.loads(vault.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        current = read_auto_digest_config(vault)
        updates = {
            "enabled": enabled,
            "backend": backend,
            "max_digests_per_run": max_digests_per_run,
            "max_digests_per_day": max_digests_per_day,
            "max_source_chars": max_source_chars,
            "command_template": command_template,
        }
        current.update(
            {key: value for key, value in updates.items() if value is not None}
        )
        validated = _validate_config(current)
        raw["auto_digest"] = validated
        atomic_write_json(vault.config_path, raw)
        return validated


class DigestRunner(Protocol):
    backend_name: str

    def run(
        self, vault: Vault, prompt: str, *, timeout_seconds: int
    ) -> dict[str, Any]: ...


class _CliRunner:
    executable: str

    def _invoke(
        self, vault: Vault, argv: list[str], timeout_seconds: int
    ) -> dict[str, Any]:
        proc = subprocess.run(
            argv,
            cwd=vault.root,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        return {
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }


class CodexDigestRunner(_CliRunner):
    backend_name = "codex"

    def run(self, vault: Vault, prompt: str, *, timeout_seconds: int) -> dict[str, Any]:
        if not shutil.which("codex"):
            raise WikiError(
                ErrorCode.ADAPTER_UNSUPPORTED,
                "codex CLI is unavailable",
                stage="auto_digest",
            )
        return self._invoke(
            vault, ["codex", "exec", "-s", "workspace-write", prompt], timeout_seconds
        )


class ClaudeDigestRunner(_CliRunner):
    backend_name = "claude"

    def run(self, vault: Vault, prompt: str, *, timeout_seconds: int) -> dict[str, Any]:
        if not shutil.which("claude"):
            raise WikiError(
                ErrorCode.ADAPTER_UNSUPPORTED,
                "claude CLI is unavailable",
                stage="auto_digest",
            )
        return self._invoke(
            vault,
            ["claude", "-p", prompt, "--allowedTools", "Read,Write,Edit,Bash"],
            timeout_seconds,
        )


class CustomCommandDigestRunner(_CliRunner):
    backend_name = "command"

    def __init__(self, command_template: str, values: dict[str, str] | None = None):
        self.command_template = command_template
        self.values = values or {}

    def run(self, vault: Vault, prompt: str, *, timeout_seconds: int) -> dict[str, Any]:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", suffix=".md", delete=False
        ) as handle:
            handle.write(prompt)
            prompt_file = Path(handle.name)
        try:
            values = {
                "vault": str(vault.root),
                "prompt_file": str(prompt_file),
                **self.values,
            }
            argv = [
                part.format(**values) for part in shlex.split(self.command_template)
            ]
            return self._invoke(vault, argv, timeout_seconds)
        finally:
            prompt_file.unlink(missing_ok=True)


def resolve_digest_runner(
    backend: str = "auto", *, command_template: str | None = None
) -> DigestRunner:
    if backend not in VALID_DIGEST_BACKENDS:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Invalid digest backend: {backend}",
            stage="auto_digest",
        )
    if backend == "auto":
        if shutil.which("codex"):
            return CodexDigestRunner()
        if shutil.which("claude"):
            return ClaudeDigestRunner()
    elif backend == "codex" and shutil.which("codex"):
        return CodexDigestRunner()
    elif backend == "claude" and shutil.which("claude"):
        return ClaudeDigestRunner()
    elif backend == "command" and command_template:
        return CustomCommandDigestRunner(command_template)
    raise WikiError(
        ErrorCode.ADAPTER_UNSUPPORTED,
        f"Digest backend '{backend}' is unavailable",
        stage="auto_digest",
    )


def _snapshot_wiki_tree(vault: Vault) -> dict[str, str]:
    from .vault import sha256_file

    paths = list(vault.wiki_dir.rglob("*")) if vault.wiki_dir.exists() else []
    index = vault.root / "index.md"
    if index.is_file():
        paths.append(index)
    return {vault.relpath(path): sha256_file(path) for path in paths if path.is_file()}


def _build_digest_prompt(
    vault: Vault,
    source_id: str,
    version: str,
    evidence_rel: str,
    digest_rel: str,
    repair_hints=None,
) -> str:
    prompt = (
        f"Read {evidence_rel} in bounded windows and write a faithful chronological Chinese digest to {digest_rel}. "
        "Follow skills/digest/SKILL.md: preserve [SEG-xxxx] IDs and timestamps, do not over-compress, "
        "do not paste untranslated raw text, and include [["
        + evidence_rel[:-3]
        + "|原始证据]]. "
        "Never edit wiki/, .knowledge-wiki/, or run git or publish commands."
    )
    if repair_hints is not None:
        prompt += "\nRepair hints (JSON):\n" + json.dumps(
            repair_hints, ensure_ascii=False, sort_keys=True
        )
    return prompt


def run_auto_digest(
    vault: Vault,
    source_id: str,
    *,
    version: str | None = None,
    backend: str = "auto",
    command_template: str | None = None,
    max_source_chars: int | None = None,
    timeout_seconds: int = 900,
    runner: DigestRunner | None = None,
) -> dict[str, Any]:
    reg_path = vault.source_registry_dir / f"{source_id}.json"
    if not reg_path.is_file():
        raise WikiError(
            ErrorCode.SOURCE_NOT_FOUND,
            f"Unknown source_id: {source_id}",
            stage="auto_digest",
        )
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    ver = version or reg.get("current_version")
    if not ver:
        raise WikiError(
            ErrorCode.SOURCE_NOT_FOUND,
            f"Source '{source_id}' has no ready version",
            stage="auto_digest",
        )
    evidence = vault.sources_dir / source_id / ver / "evidence.md"
    if not evidence.is_file():
        raise WikiError(
            ErrorCode.SOURCE_UNAVAILABLE,
            f"Source evidence file missing: {evidence}",
            stage="auto_digest",
        )
    evidence_text = evidence.read_text(encoding="utf-8")
    cap = (
        max_source_chars
        if max_source_chars is not None
        else DEFAULT_AUTO_DIGEST_CONFIG["max_source_chars"]
    )
    if len(evidence_text) > cap:
        return {
            "ok": False,
            "skipped": True,
            "reason": "exceeds_max_source_chars",
            "source_chars": len(evidence_text),
            "max_source_chars": cap,
        }
    digest = vault.library_dir / source_id / ver / "digest.md"
    digest_rel, evidence_rel = vault.relpath(digest), vault.relpath(evidence)
    resolved_runner = runner or resolve_digest_runner(
        backend, command_template=command_template
    )
    if isinstance(resolved_runner, CustomCommandDigestRunner):
        resolved_runner.values = {
            "source_id": source_id,
            "version": ver,
            "digest_path": digest_rel,
        }
    before = _snapshot_wiki_tree(vault)
    hints = None
    validation = None
    for attempt in range(1, 3):
        prompt = _build_digest_prompt(
            vault, source_id, ver, evidence_rel, digest_rel, hints
        )
        resolved_runner.run(vault, prompt, timeout_seconds=timeout_seconds)
        if _snapshot_wiki_tree(vault) != before:
            raise WikiError(
                "VALIDATION_FAILED",
                "Headless digest runner modified published wiki files.",
                stage="auto_digest",
            )
        try:
            validation = validate_digest(vault, source_id, digest, version=ver)
            if validation.get("valid") and not validation.get("errors"):
                return {
                    "ok": True,
                    "source_id": source_id,
                    "version": ver,
                    "digest_path": digest_rel,
                    "attempts": attempt,
                    "quality_metrics": validation.get("quality_metrics"),
                    "validation": validation,
                }
            hints = validation.get("errors", [])
        except WikiError as exc:
            hints = {
                "error_code": exc.error_code,
                "message": exc.message,
                "repair_hints": exc.repair_hints,
            }
        if attempt == 2:
            break
    return {
        "ok": False,
        "source_id": source_id,
        "version": ver,
        "digest_path": digest_rel,
        "attempts": 2,
        "error_code": (
            (hints or [{}])[0].get("error_code", "VALIDATION_FAILED")
            if isinstance(hints, list) and hints
            else "VALIDATION_FAILED"
        ),
        "message": "Digest validation failed after one repair pass.",
        "repair_hints": hints,
    }


def find_pending_digest_sources(
    vault: Vault, *, source_sub_map: dict[str, str], digest_sub_ids: set[str]
) -> list[dict[str, Any]]:
    pending = []
    for path in vault.source_registry_dir.glob("*.json"):
        try:
            reg = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        sid, ver = reg.get("source_id", path.stem), reg.get("current_version")
        sub_id = source_sub_map.get(sid)
        if not ver or sub_id not in digest_sub_ids:
            continue
        digest = vault.library_dir / sid / ver / "digest.md"
        validation = digest.parent / "validation.json"
        valid = False
        if validation.is_file():
            try:
                valid = bool(
                    json.loads(validation.read_text(encoding="utf-8")).get("valid")
                )
            except (OSError, ValueError):
                pass
        if not digest.is_file() or not valid:
            pending.append(
                (
                    str(
                        reg.get("last_captured_at")
                        or reg.get("retrieved_at")
                        or reg.get("created_at")
                        or ""
                    ),
                    {
                        "source_id": sid,
                        "version": ver,
                        "sub_id": sub_id,
                        "title": reg.get("title", sid),
                        "evidence_path": vault.relpath(
                            vault.sources_dir / sid / ver / "evidence.md"
                        ),
                        "digest_path": vault.relpath(digest),
                    },
                )
            )
    pending.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in pending]
