"""Base adapter contract for URL capture."""

from __future__ import annotations

from dataclasses import dataclass, field
import errno
from pathlib import Path
import socket
from typing import Any, Callable, Protocol
from urllib.error import HTTPError, URLError

from ..asr import ASRAdapter, TranscriptDocument

HttpFetcher = Callable[[str, int], bytes]

_NETWORK_BLOCK_ERRNOS = {
    errno.ENETUNREACH,
    errno.EHOSTUNREACH,
    errno.EPERM,
    errno.EACCES,
}
_NETWORK_BLOCK_PATTERNS = (
    "nodename nor servname provided",
    "name or service not known",
    "temporary failure in name resolution",
    "getaddrinfo failed",
    "network is unreachable",
    "no route to host",
    "operation not permitted",
)


def is_network_restricted_error(exc: BaseException | None) -> bool:
    """Return True if an exception indicates DNS or outbound network is blocked (e.g. offline sandbox)."""
    visited: set[int] = set()
    queue: list[BaseException] = [exc] if exc is not None else []
    while queue:
        cur = queue.pop(0)
        if id(cur) in visited:
            continue
        visited.add(id(cur))
        if isinstance(cur, socket.gaierror):
            return True
        if isinstance(cur, OSError) and getattr(cur, "errno", None) in _NETWORK_BLOCK_ERRNOS:
            return True
        msg = str(cur).lower()
        if any(pat in msg for pat in _NETWORK_BLOCK_PATTERNS):
            return True
        if isinstance(cur, URLError) and isinstance(cur.reason, BaseException):
            queue.append(cur.reason)
        if cur.__cause__ is not None:
            queue.append(cur.__cause__)
        if cur.__context__ is not None:
            queue.append(cur.__context__)
    return False


def enrich_network_repair_hints(
    hints: dict[str, Any],
    exc: BaseException | None,
    *,
    target_url: str,
) -> dict[str, Any]:
    """Attach structured sandbox-network diagnostics when DNS/outbound network is restricted."""
    out = dict(hints)
    if isinstance(exc, HTTPError) and exc.code in {401, 403, 429, 451}:
        out.setdefault("failure_category", "http_blocked")
        out["http_status"] = exc.code
    if is_network_restricted_error(exc):
        out["failure_category"] = "network_restricted"
        out["network_restricted"] = True
        out["likely_cause"] = (
            "Outbound network/DNS appears blocked in the current shell sandbox "
            "(for example, Codex CLI's default workspace-write sandbox)."
        )
        out["recommended_actions"] = [
            "Call the `wiki_capture` MCP tool from the `knowledge-wiki` MCP server if available.",
            "If running inside an Agent without MCP, request escalated execution approval to run `folio capture` with network access.",
            f"Or register the MCP server once via `folio setup` (or run `folio capture \"{target_url}\"` in a normal host terminal).",
        ]
    return out


def transcript_repair_hints(source_id: str) -> dict[str, str]:
    return {
        "source_id": source_id,
        "failure_category": "asr_required",
        "action": (
            "Check `folio asr status`, start or configure ASR, then retry capture. "
            "If you have a transcript, import it with the same source ID."
        ),
        "fallback_command": f"folio import <transcript-file> --kind transcript --source-id {source_id}",
    }


@dataclass
class CapturePayload:
    """Normalized source artifact returned by a capture adapter."""

    source_id: str
    kind: str  # "paper" | "transcript" | "article"
    title: str
    original_url: str
    canonical_url: str
    evidence_md: str
    public_safe: bool = True
    source_revision: str | None = None
    transcript: TranscriptDocument | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


class SourceAdapter(Protocol):
    """Protocol implemented by URL source adapters."""

    name: str

    def matches(self, url: str) -> bool:
        """Return True if this adapter handles the given URL."""

    def capture(
        self,
        url: str,
        *,
        attachments_dir: Path,
        asr_adapter: ASRAdapter | None = None,
        language: str = "auto",
        download_media: bool = False,
        episode_hint: str | None = None,
        fetcher: HttpFetcher | None = None,
    ) -> CapturePayload:
        """Fetch and normalize a source into a CapturePayload."""
