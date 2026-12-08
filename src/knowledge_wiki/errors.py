"""Structured errors and machine-readable JSON response envelope."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import CONTRACT_VERSION


class ErrorCode:
    """Stable machine-readable error codes shared with Skills and Phase 2 verifiers."""

    VAULT_NOT_INITIALIZED = "VAULT_NOT_INITIALIZED"
    VAULT_ALREADY_INITIALIZED = "VAULT_ALREADY_INITIALIZED"
    GIT_UNAVAILABLE = "GIT_UNAVAILABLE"
    GIT_AUTHOR_MISSING = "GIT_AUTHOR_MISSING"
    GIT_DIRTY_CONFLICT = "GIT_DIRTY_CONFLICT"
    ADAPTER_UNSUPPORTED = "ADAPTER_UNSUPPORTED"
    FETCH_FAILED = "FETCH_FAILED"
    ASR_FAILED = "ASR_FAILED"
    ASR_UNAVAILABLE = "ASR_UNAVAILABLE"
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    MODEL_FAILED = "MODEL_FAILED"
    RESOURCE_GUARD_BLOCKED = "RESOURCE_GUARD_BLOCKED"
    PRIVACY_BLOCKED = "PRIVACY_BLOCKED"
    SOURCE_NOT_FOUND = "SOURCE_NOT_FOUND"
    INVALID_INPUT = "INVALID_INPUT"
    QUOTE_NOT_FOUND = "QUOTE_NOT_FOUND"
    QUOTE_MISSING = "QUOTE_MISSING"
    ANCHOR_SHIFTED = "ANCHOR_SHIFTED"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    SCOPE_VIOLATION = "SCOPE_VIOLATION"
    STALE_BASELINE = "STALE_BASELINE"
    MISSING_SEGMENT = "MISSING_SEGMENT"
    BROKEN_LINK = "BROKEN_LINK"
    OVER_COMPRESSED = "OVER_COMPRESSED"
    UNTRANSLATED_DIGEST = "UNTRANSLATED_DIGEST"
    SEAL_MISMATCH = "SEAL_MISMATCH"
    LOCK_TIMEOUT = "LOCK_TIMEOUT"
    UNSUPPORTED_VAULT_VERSION = "UNSUPPORTED_VAULT_VERSION"


@dataclass
class WikiError(Exception):
    """Domain error serialized directly into the CLI JSON envelope."""

    error_code: str
    message: str
    repair_hints: dict[str, Any] = field(default_factory=dict)
    stage: str | None = None
    partial_artifacts: dict[str, Any] = field(default_factory=dict)
    exit_code: int = 2

    def __str__(self) -> str:
        return f"[{self.error_code}] {self.message}"


def ok_response(command: str, data: dict[str, Any]) -> dict[str, Any]:
    """Build a standardized success response envelope."""
    return {
        "ok": True,
        "command": command,
        "contract_version": CONTRACT_VERSION,
        "data": data,
    }


def error_response(command: str, exc: WikiError) -> dict[str, Any]:
    """Build a standardized failure response envelope."""
    payload: dict[str, Any] = {
        "ok": False,
        "command": command,
        "contract_version": CONTRACT_VERSION,
        "error_code": exc.error_code,
        "message": exc.message,
        "repair_hints": exc.repair_hints,
    }
    if exc.stage:
        payload["stage"] = exc.stage
    if exc.partial_artifacts:
        payload["partial_artifacts"] = exc.partial_artifacts
    return payload
