"""Privacy classification and enforcement for local-only sources and topics."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .errors import ErrorCode, WikiError
from .vault import Vault, read_vault_config


def is_loopback_url(url: str | None) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme in {"http", "https"}
            and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            and parsed.username is None
            and parsed.port != 0
        )
    except ValueError:
        return False

DEFAULT_PRIVACY_CONFIG = {"vault_local_only": False, "block_local_only_in_public_topic": True, "mcp_expose_local_only": False}
PRIVACY_SCOPES = ("public", "local_only")


def read_privacy_config(vault: Vault) -> dict[str, bool]:
    try:
        config = read_vault_config(vault)
    except Exception:
        config = {}
    configured = config.get("privacy", {}) if isinstance(config, dict) else {}
    return {key: configured.get(key, default) if isinstance(configured, dict) and isinstance(configured.get(key, default), bool) else default for key, default in DEFAULT_PRIVACY_CONFIG.items()}


def is_http_url(url: str | None) -> bool:
    return isinstance(url, str) and url.strip().lower().startswith(("http://", "https://"))


def infer_source_privacy_scope(*, explicit_local_only: bool = False, public_safe: bool | None = None, canonical_url: str | None = None, original_url: str | None = None) -> str:
    if explicit_local_only:
        return "local_only"
    if public_safe is True or is_http_url(canonical_url) or is_http_url(original_url):
        return "public"
    return "local_only"


def _privacy(vault: Vault, config: dict[str, Any] | None) -> dict[str, Any]:
    if config is None:
        return read_privacy_config(vault)
    value = config.get("privacy", config)
    return {**DEFAULT_PRIVACY_CONFIG, **(value if isinstance(value, dict) else {})}


def effective_source_privacy(vault: Vault, source_meta: dict[str, Any] | None, config: dict[str, Any] | None = None) -> str:
    privacy = _privacy(vault, config)
    if privacy.get("vault_local_only") is True:
        return "local_only"
    meta = source_meta if isinstance(source_meta, dict) else {}
    if meta.get("privacy_scope") in PRIVACY_SCOPES:
        return meta["privacy_scope"]
    if meta.get("public_safe") is False and not (is_http_url(meta.get("canonical_url")) or is_http_url(meta.get("original_url"))):
        return "local_only"
    return "public"


def effective_source_privacy_by_id(vault: Vault, source_id: str, *, version: str | None = None, config: dict[str, Any] | None = None) -> str:
    if not source_id or source_id in {".", ".."} or "/" in source_id or "\\" in source_id:
        return "public"
    try:
        reg_path = vault.checked_path(vault.source_registry_dir / f"{source_id}.json")
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        if not isinstance(reg, dict):
            reg = {}
    except (OSError, ValueError, WikiError):
        reg = {}
    ver = version or reg.get("current_version")
    meta: dict[str, Any] = {}
    if isinstance(ver, str) and ver and ver not in {".", ".."} and "/" not in ver and "\\" not in ver:
        try:
            meta_path = vault.checked_path(vault.sources_dir / source_id / ver / "metadata.json")
            parsed = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                meta = parsed
        except (OSError, ValueError, WikiError):
            meta = {}
    if reg.get("privacy_scope") == "local_only" or meta.get("privacy_scope") == "local_only":
        merged = {**reg, **meta, "privacy_scope": "local_only"}
    else:
        merged = {**reg, **meta}
    return effective_source_privacy(vault, merged, config)


def read_reading_metadata(vault: Vault, evidence: Path) -> dict[str, Any]:
    path = vault.checked_path(evidence.with_name("metadata.json"))
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        record = None
    return record if isinstance(record, dict) else {"privacy_scope": "local_only"}


def effective_reading_privacy(
    vault: Vault, registry: dict[str, Any], metadata: dict[str, Any], version: str,
) -> str:
    if "versions" in registry:
        permission = metadata or (registry if version == registry.get("current_version") else {})
        scope = permission.get("privacy_scope")
        if scope not in (*PRIVACY_SCOPES, None) or (
            "public_safe" in permission and not isinstance(permission["public_safe"], bool)
        ):
            return "local_only"
        if (not metadata or (scope is None and permission.get("public_safe") is not True)) and not any(
            public_digest_url(permission.get(key)) for key in ("canonical_url", "original_url")
        ):
            return "local_only"
    config = read_privacy_config(vault)
    # Registry permissions cannot broaden the pinned version's own permissions.
    local = any(effective_source_privacy(vault, record, config) == "local_only" for record in (registry, metadata))
    return "local_only" if local else "public"


_LOCAL_REFERENCE = re.compile(
    r"""(?i)(?<![\w-])file:(?!line(?::column)?(?=[.`,;'")\]]?(?:\s|$)))(?:\S|[ \t]+[/\\])"""
    r"|(?<![\w/])(?:/Users/|/home/|/private/|~/|[a-z]:[/\\])"
)


def outbound_digest_text(value: Any) -> str | None:
    return value if isinstance(value, str) and not _LOCAL_REFERENCE.search(unquote(value)) else None


def public_digest_url(value: Any) -> str | None:
    from .feeds import _public_rss_option

    if url := outbound_digest_text(value):
        try:
            safe = _public_rss_option(url)
        except WikiError:
            return None
        host = urlsplit(safe).hostname.rstrip(".")
        if "." in host and not host.endswith((".local", ".internal")):
            return safe
    return None


def effective_topic_privacy(vault: Vault, topic_relation: dict[str, Any] | None, config: dict[str, Any] | None = None, *, frontmatter: dict[str, Any] | None = None) -> str:
    privacy = _privacy(vault, config)
    if privacy.get("vault_local_only") is True:
        return "local_only"
    relation = topic_relation if isinstance(topic_relation, dict) else {}
    if relation.get("privacy_scope") == "local_only" or (isinstance(frontmatter, dict) and frontmatter.get("privacy_scope") == "local_only"):
        return "local_only"
    return "local_only" if any(
        isinstance(s, dict)
        and effective_source_privacy_by_id(
            vault,
            str(s.get("source_id", "")),
            version=s.get("version") if isinstance(s.get("version"), str) else None,
            config=config,
        ) == "local_only"
        for s in relation.get("sources", [])
    ) else "public"


def privacy_blocked_error(*, reason: str, target: str, message: str, privacy_scope: str = "local_only", suggested_actions: list[str] | None = None, stage: str | None = None) -> WikiError:
    return WikiError(ErrorCode.PRIVACY_BLOCKED, message, {"reason": reason, "privacy_scope": privacy_scope, "target": target, "suggested_actions": suggested_actions or []}, stage=stage)


def assert_endpoint_allowed(endpoint: str | None, *, privacy_scope: str, target: str, stage: str | None = None) -> None:
    if privacy_scope == "local_only" and not is_loopback_url(endpoint):
        raise privacy_blocked_error(reason="non_loopback_endpoint", target=target, message="This operation requires an HTTP(S) loopback model endpoint.", suggested_actions=["Configure a local loopback model endpoint (e.g. http://127.0.0.1:8001/v1) via `folio model detect --apply`.", "Read the original evidence locally with `folio evidence`."], stage=stage)


def assert_cli_backend_allowed(backend: str | None, *, privacy_scope: str, target: str, stage: str | None = None) -> None:
    if privacy_scope == "local_only" and backend != "local":
        raise privacy_blocked_error(reason="external_cli_backend_disallowed", target=target, message=f"Source '{target}' requires the built-in local model runner.", suggested_actions=["Use a local loopback model runtime instead of an external CLI runner for local_only sources."], stage=stage)


def assert_topic_ingest_allowed(vault: Vault, topic_id: str, existing_relation: dict[str, Any] | None, source_ids: list[str], *, is_existing_published: bool, existing_frontmatter: dict[str, Any] | None = None, promote_topic_local_only: bool = False) -> tuple[str, bool]:
    has_local = any(effective_source_privacy_by_id(vault, sid) == "local_only" for sid in source_ids)
    privacy = read_privacy_config(vault)
    if is_existing_published:
        current = effective_topic_privacy(vault, existing_relation, frontmatter=existing_frontmatter)
        if current == "public" and has_local and privacy["block_local_only_in_public_topic"] and not promote_topic_local_only:
            raise privacy_blocked_error(reason="local_only_in_public_topic", target=topic_id, message=f"Refusing to mix local_only source(s) into published public topic '{topic_id}'.", suggested_actions=[f"Use a separate private topic ID instead of '{topic_id}'.", f"Re-run `folio prepare {topic_id} ... --promote-topic-local-only` to explicitly promote the topic to local_only."], stage="prepare")
        resulting = "local_only" if current == "local_only" or has_local or promote_topic_local_only or privacy["vault_local_only"] else "public"
        return resulting, bool(current == "public" and resulting == "local_only" and promote_topic_local_only)
    return ("local_only" if has_local or promote_topic_local_only or privacy["vault_local_only"] else "public"), False
