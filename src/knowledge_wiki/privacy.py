"""Privacy classification and enforcement for local-only sources and topics."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .errors import ErrorCode, WikiError
from .vault import Vault, read_git_blob, read_vault_config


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
    if re.fullmatch(r"clip-[0-9a-f]{64}", source_id):
        return "local_only"
    if not source_id or source_id in {".", ".."} or "/" in source_id or "\\" in source_id:
        return effective_source_privacy(vault, {}, config)
    try:
        reg_path = vault.checked_path(vault.source_registry_dir / f"{source_id}.json")
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        if not isinstance(reg, dict):
            return "local_only"
    except FileNotFoundError:
        reg = {}
    except (OSError, ValueError, WikiError):
        return "local_only"
    ver = version or reg.get("current_version")
    if ver is None:
        return effective_source_privacy(vault, reg, config)
    if not isinstance(ver, str) or not ver or ver in {".", ".."} or "/" in ver or "\\" in ver:
        return "local_only"
    evidence = vault.sources_dir / source_id / ver / "evidence.md"
    try:
        meta = read_reading_metadata(vault, evidence)
    except WikiError:
        return "local_only"
    return effective_reading_privacy(vault, reg, meta, ver, config=config)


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
    *, config: dict[str, Any] | None = None,
) -> str:
    versions = registry.get("versions")
    record = next((item for item in versions if isinstance(item, dict) and item.get("version") == version), {}) if isinstance(versions, list) else {}
    if any(item.get("privacy_scope") == "local_only" for item in (registry, metadata, record)):
        return "local_only"
    if any(
        isinstance(item.get(key), str) and item[key].startswith("notes/clippings/")
        for item in (registry, metadata, record) for key in ("canonical_url", "original_url")
    ):
        return "local_only"
    if "versions" in registry:
        permission = metadata or (registry if version == registry.get("current_version") else record)
        scope = permission.get("privacy_scope")
        if scope not in (*PRIVACY_SCOPES, None) or (
            "public_safe" in permission and not isinstance(permission["public_safe"], bool)
        ):
            return "local_only"
        if (not metadata or (scope is None and permission.get("public_safe") is not True)) and not any(
            public_digest_url(permission.get(key)) for key in ("canonical_url", "original_url")
        ):
            return "local_only"
    # Registry permissions cannot broaden the pinned version's own permissions.
    config = _privacy(vault, config)
    local = any(effective_source_privacy(vault, item, config) == "local_only" for item in (registry, metadata, record))
    return "local_only" if local else "public"


_LOCAL_REFERENCE = re.compile(
    r"""(?i)(?<![\w-])file:(?!line(?::column)?(?=[.`,;'")\]]?(?:\s|$)))(?:\S|[ \t]+[/\\])"""
    r"|(?<![\w/])(?:/Users/|/home/|/private/|~/|[a-z]:[/\\])"
)


def outbound_digest_text(value: Any) -> str | None:
    return value if isinstance(value, str) and not _LOCAL_REFERENCE.search(unquote(value)) else None


_MODEL_LOCAL_REFERENCE = re.compile(
    r"(?i)(?<![\w/])(?:/tmp/|/var/|/Volumes/|/mnt/|/media/|/etc/|/opt/|/root/|/srv/|\.knowledge-wiki/|notes/)"
)

_MODEL_HTTP_REFERENCE = re.compile(
    r"""(?i)https?://(?:\[[0-9a-f:.]+\][^\s<>"'()\x60\[\]{}]*|[^\s<>"'()\x60\[\]{}]+)"""
)


def model_context_privacy(*content: Any, vault: Vault | None = None, head: str | None = None) -> str:
    """Detect local references in the exact fields selected for a model request."""
    for item in content:
        if isinstance(item, str):
            decoded = unquote(item)
            if outbound_digest_text(item) is None or _MODEL_LOCAL_REFERENCE.search(decoded):
                return "local_only"
            if any(
                public_digest_url(url.partition("#")[0].rstrip(".,;:!?")) is None
                for url in _MODEL_HTTP_REFERENCE.findall(item)
            ):
                return "local_only"
            if vault and "[" in item and topic_links_are_local_only(vault, "", head or vault.git_head(), item):
                return "local_only"
        elif isinstance(item, dict):
            if model_context_privacy(*item.keys(), *item.values(), vault=vault, head=head) == "local_only":
                return "local_only"
        elif isinstance(item, (list, tuple)):
            if model_context_privacy(*item, vault=vault, head=head) == "local_only":
                return "local_only"
    return "public"


def assert_model_context_allowed(
    endpoint: str | None, payload: Any, *, privacy_scope: str, stage: str,
    vault: Vault | None = None, head: str | None = None,
) -> None:
    if not is_loopback_url(endpoint) and (
        privacy_scope == "local_only" or model_context_privacy(payload, vault=vault, head=head) == "local_only"
    ):
        raise privacy_blocked_error(
            reason="local_only_model_context", target=stage,
            message="This request contains local-only context and requires a local loopback model.",
            suggested_actions=[
                "Configure a local loopback model with `folio model detect --apply`.",
                "Read the published page with `folio show` or inspect the original with `folio evidence`.",
            ],
            stage=stage,
        )


_EVIDENCE_HEADER_OPEN = re.compile(r"(?:[ \t]*\n)*[ \t]*\ufeff?[ \t]*---[ \t]*(?:\n|$)")
_EVIDENCE_HEADER_CLOSE = re.compile(r"^[ \t]*---[ \t]*(?:\n|$)", re.MULTILINE)


def evidence_body_start(text: str) -> int:
    """Find evidence prose, including legacy import wrappers, without shifting anchors."""
    opener = _EVIDENCE_HEADER_OPEN.match(text)
    if not opener:
        return 0
    closer = _EVIDENCE_HEADER_CLOSE.search(text, opener.end())
    if not closer:
        return len(text)
    fields = text[opener.end():closer.start()]
    if re.search(r"""(?m)^[ \t]*source_format[ \t]*:[ \t]*["']?pdf["']?[ \t]*$""", fields):
        if page := re.search(r"(?m)^## Page [0-9]+[ \t]*$", text[closer.end():]):
            return closer.end() + page.start()
    if re.search(r"(?m)^[ \t]*imported_from[ \t]*:", fields):
        wrapper = re.match(r"(?:[ \t]*\n)*# [^\n]*\n", text[closer.end():])
        if wrapper:
            nested = _EVIDENCE_HEADER_OPEN.match(text, closer.end() + wrapper.end())
            if nested:
                end = _EVIDENCE_HEADER_CLOSE.search(text, nested.end())
                return end.end() if end else len(text)
    return closer.end()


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
    for key in ("sources", "verified_citations"):
        sources = relation.get(key, [])
        if not isinstance(sources, list):
            return "local_only"
        for source in sources:
            if not isinstance(source, dict):
                return "local_only"
            if source.get("privacy_scope") == "local_only" or effective_source_privacy_by_id(
                vault, str(source.get("source_id", "")),
                version=source.get("version") if isinstance(source.get("version"), str) else None,
                config=privacy,
            ) == "local_only":
                return "local_only"
    return "public"


def _cites_local_source(vault: Vault, text: str) -> bool:
    from .evidence import _CITATION_ENTRY, markdown_prose_lines

    if "[S" not in text:
        return False
    lines = text.splitlines()
    for line_number, prose in markdown_prose_lines(text):
        if not prose.strip():
            continue
        citation = _CITATION_ENTRY.fullmatch(lines[line_number - 1])
        if citation and effective_source_privacy_by_id(vault, citation[2], version=citation[3]) == "local_only":
            return True
    return False


def topic_links_are_local_only(
    vault: Vault, topic_id: str, head: str, body: str, *, frontmatter: dict[str, Any] | None = None,
) -> bool:
    """Classify wiki links and source citations, even on pages without a relation."""
    from .evidence import linked_topic_id, local_markdown_links

    metadata = frontmatter or {}
    tags = metadata.get("tags")
    fields = [body, *(metadata.get(key) for key in ("title", "summary", "description"))]
    if isinstance(tags, list):
        fields.extend(tags)
    for text in fields:
        if not isinstance(text, str):
            continue
        if _cites_local_source(vault, text):
            return True
        for _, _, path in local_markdown_links(text, topic_id):
            linked = linked_topic_id(path)
            if linked and linked != topic_id and published_topic_privacy(vault, linked, head=head) == "local_only":
                return True
    return False


def published_topic_privacy(
    vault: Vault, topic_id: str, *, head: str | None = None, inspect_body: bool = True, include_links: bool = False,
) -> str:
    from .evidence import parse_frontmatter, validate_topic_id

    try:
        validate_topic_id(topic_id)
    except WikiError:
        return effective_topic_privacy(vault, {})
    commit = head or vault.git_head()
    page = read_git_blob(vault, commit, f"wiki/{topic_id}.md")
    if page is None:
        return effective_topic_privacy(vault, {})
    relation = read_git_blob(vault, commit, f".knowledge-wiki/topics/{topic_id}.json")
    try:
        frontmatter, body = parse_frontmatter(page.decode("utf-8"))
        metadata = json.loads(relation) if relation is not None else {}
    except (UnicodeError, ValueError, WikiError):
        return "local_only"
    if not isinstance(metadata, dict):
        return "local_only"
    scope = effective_topic_privacy(vault, metadata, frontmatter=frontmatter)
    if scope == "local_only":
        return scope
    if include_links and inspect_body:
        references_local = topic_links_are_local_only(vault, topic_id, commit, body, frontmatter=frontmatter)
    else:
        references_local = _cites_local_source(vault, body)
    if references_local:
        return "local_only"
    return model_context_privacy(frontmatter, body) if inspect_body else scope


def current_model_scope(
    vault: Vault,
    sources: Iterable[tuple[str, str | None]],
    topics: Iterable[tuple[str, str | None]],
) -> str:
    config = read_privacy_config(vault)
    latest = vault.git_head()
    if config["vault_local_only"] or any(
        effective_source_privacy_by_id(vault, source_id, version=version, config=config) == "local_only"
        for source_id, version in sources
    ) or any(
        published_topic_privacy(vault, topic_id, head=head, inspect_body=False) == "local_only"
        for topic_id, origin in topics
        for head in dict.fromkeys((origin or latest, latest))
    ):
        return "local_only"
    return "public"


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
