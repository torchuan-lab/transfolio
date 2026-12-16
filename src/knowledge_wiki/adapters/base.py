"""Base adapter contract for URL capture."""

from __future__ import annotations

import errno
import ipaddress
import os
import socket
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)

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


_TUN_FAKE_IP_V4 = ipaddress.ip_network("198.18.0.0/15")  # RFC 2544 TUN Fake-IP (Clash/Surge/Mihomo)
_TEREDO_V6 = ipaddress.ip_network("2001::/32")  # RFC 4380 Teredo / dummy AAAA alongside public IPv4


def _is_blocked_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    is_literal_ip: bool,
) -> bool:
    if address.is_multicast or address.is_loopback or address.is_link_local or address.is_unspecified:
        return True
    if address.is_global:
        return False
    if is_literal_ip:
        return True
    # Allow TUN Fake-IP (198.18.0.0/15) and Teredo/dummy AAAA (2001::/32) when resolved
    # from a public domain name, while still strictly blocking RFC 1918 / ULA / loopback / link-local.
    if isinstance(address, ipaddress.IPv4Address) and address in _TUN_FAKE_IP_V4:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address in _TEREDO_V6:
        return False
    return True


def validate_http_url(url: str, *, allow_private: bool = False) -> str:
    """Validate an HTTP(S) URL and, by default, reject non-public destinations."""
    try:
        parsed = urlsplit(url.strip())
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise URLError(f"Invalid HTTP URL: {url}") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not hostname:
        raise URLError(f"Unsupported HTTP URL: {url}")
    if allow_private:
        return url.strip()
    lower_host = hostname.lower().rstrip(".")
    if lower_host == "localhost" or lower_host.endswith((".localhost", ".local", ".internal")):
        raise URLError(f"Blocked non-public host {hostname!r}")
    is_literal_ip = False
    try:
        addresses = [ipaddress.ip_address(hostname)]
        is_literal_ip = True
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(
                hostname, port or (443 if parsed.scheme.lower() == "https" else 80),
                type=socket.SOCK_STREAM,
            )]
        except (socket.gaierror, OSError):
            addresses = []
    if any(_is_blocked_address(address, is_literal_ip=is_literal_ip) for address in addresses):
        raise URLError(f"Blocked non-public IP address {hostname!r}")
    return url.strip()


class _ValidatingRedirectHandler(HTTPRedirectHandler):
    def __init__(self, *, allow_private: bool = False) -> None:
        super().__init__()
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        destination = urljoin(req.full_url, newurl)
        validate_http_url(destination, allow_private=self.allow_private)
        return super().redirect_request(req, fp, code, msg, headers, destination)


def build_safe_http_opener(*, allow_private: bool = False, bypass_proxy: bool = False):
    handlers = [_ValidatingRedirectHandler(allow_private=allow_private)]
    if bypass_proxy:
        handlers.append(ProxyHandler({}))
    return build_opener(*handlers)


def safe_http_get(
    url: str, timeout: int = 30, *, headers: dict[str, str] | None = None,
    allow_private: bool = False,
) -> bytes:
    validate_http_url(url, allow_private=allow_private)
    with build_safe_http_opener(allow_private=allow_private).open(
        Request(url.strip(), headers=headers or {}), timeout=timeout
    ) as resp:
        return resp.read()


def safe_http_download(
    url: str,
    destination: Path,
    *,
    timeout: int = 60,
    max_bytes: int = 1024**3,
    headers: dict[str, str] | None = None,
    progress_fn: Callable[[str], None] | None = None,
) -> Path:
    """Stream public media to disk, publishing only a complete download."""
    request = Request(validate_http_url(url), headers=headers or {})
    with build_safe_http_opener().open(request, timeout=timeout) as response:
        if response.status == 206 or response.headers.get("Content-Range") is not None:
            raise OSError("Unexpected partial audio download.")
        declared = response.headers.get("Content-Length")
        expected = int(declared) if declared is not None else None
        if expected is not None and not 0 < expected <= max_bytes:
            raise OSError(f"Invalid audio download size: {expected} bytes (limit {max_bytes}).")

        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".tmp", delete=False) as output:
                temporary = Path(output.name)
                size = 0
                next_update = 16 * 1024**2
                while chunk := response.read1(64 * 1024):
                    size += len(chunk)
                    if size > max_bytes:
                        raise OSError(f"Audio download exceeds {max_bytes} bytes.")
                    output.write(chunk)
                    if progress_fn is not None and size >= next_update:
                        progress_fn(f"[download] {size // 1024**2} MiB received")
                        next_update += 16 * 1024**2
                if not size or (expected is not None and size != expected):
                    raise OSError("Audio download ended before the full response was received.")
            if progress_fn is not None:
                progress_fn(f"[download] {size:,} bytes received")
            os.replace(temporary, destination)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return destination


def lock_audio_cache(attachments_dir: Path, collection: str, source_id: str, leases: ExitStack) -> Path:
    from ..scheduler import acquire_compute_lock

    cache = attachments_dir / ".asr-cache"
    lock = cache / ".locks" / f"{source_id}.lock"
    root = attachments_dir.resolve() / cache.name
    if lock.resolve() != root / ".locks" / lock.name or (cache / collection).resolve() != root / collection:
        raise OSError("ASR audio cache or lock is redirected by a symlink.")
    leases.enter_context(acquire_compute_lock(lock_path=lock))
    return cache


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
    transient_audio: Path | None = None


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
