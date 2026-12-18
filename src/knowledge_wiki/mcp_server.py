"""Zero-dependency local MCP (Model Context Protocol) stdio server for Knowledge Wiki.

Exposes Knowledge Wiki's deterministic capture, import, manuscript validation, and
read-only/workflow inspection tools over JSON-RPC 2.0 stdio so Coding Agents
(Codex CLI, Claude Code, etc.) can acquire external sources reliably with host
network access while keeping their shell sandbox locked down.
"""

from __future__ import annotations

import html
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any, BinaryIO

from . import __version__
from .adapters.base import HttpFetcher
from .asr import resolve_asr_adapter
from .asr_manager import asr_status
from .auto_digest import configure_auto_digest, read_auto_digest_config
from .capture import capture_url, import_local_file, read_source_evidence
from .digest import (
    DIGEST_DEPTHS,
    TRANSLATION_MODES,
    validate_digest,
    validate_translation,
)
from .dream import prepare_dream
from .errors import ErrorCode, WikiError, error_response, ok_response
from .evidence import linked_topic_id, parse_frontmatter
from .feed_scheduler import (
    feed_schedule_status,
    install_feed_schedule,
    uninstall_feed_schedule,
)
from .feed_sync import sync_state_file, sync_subscriptions
from .feeds import (
    add_subscription,
    check_subscriptions,
    list_episodes,
    list_subscriptions,
    remove_subscription,
    update_subscription_policy,
)
from .lint import lint_vault
from .papers import discover_papers
from .privacy import (
    effective_source_privacy_by_id,
    evidence_body_start,
    model_context_privacy,
    privacy_blocked_error,
    public_digest_url,
    published_topic_privacy,
    read_privacy_config,
    read_reading_metadata,
    topic_links_are_local_only,
)
from .proposals import (
    list_proposals,
    load_proposal,
    prepare_ingest,
    review_proposal,
)
from .publish import INDEX_HEADER, index_budget_exceeded, index_size
from .query import (
    _direct_topics,
    list_topics,
    search_wiki,
    show_topic,
    vault_status,
)
from .transactions import recover_vault
from .vault import load_vault, resolve_vault_path, run_git

_REDACTED_READ_TOOLS = frozenset({
    "wiki_sources", "wiki_read_evidence", "wiki_topics", "wiki_search", "wiki_show",
    "wiki_review", "wiki_proposals", "wiki_status", "wiki_lint", "wiki_prepare",
})


def _mcp_private_read(action: str) -> WikiError:
    return privacy_blocked_error(
        reason="mcp_local_only_redacted", target=action,
        message="Local-only Vault data is hidden from this MCP client.",
        suggested_actions=[
            f"Use `folio {action}` to inspect the item locally.",
            "Set privacy.mcp_expose_local_only = true only when you trust this local client.",
        ],
        stage="mcp",
    )


def _topic_is_local_only(vault: Any, item: dict[str, Any], *, head: str | None = None) -> bool:
    topic = str(item.get("topic_id") or "")
    commit = head or vault.git_head()
    return (
        model_context_privacy(item) == "local_only"
        or published_topic_privacy(vault, topic, head=commit, include_links=True) == "local_only"
        or topic_links_are_local_only(vault, topic, commit, str(item.get("snippet") or ""), frontmatter=item)
    )


def _prepare_is_local_only(vault: Any, topic: str, sources: list[dict[str, Any]], *, title: Any = None) -> bool:
    if _topic_is_local_only(vault, {"topic_id": topic, "title": title}):
        return True
    return any(
        effective_source_privacy_by_id(vault, source["source_id"], version=source.get("version")) == "local_only"
        or model_context_privacy(source.get("title")) == "local_only"
        for source in sources
    )


def _public_source_registry(vault: Any, item: dict[str, Any]) -> dict[str, Any]:
    fields = ("source_id", "kind", "title", "status", "public_safe", "privacy_scope", "current_version",
              "current_sha256", "last_captured_at")
    public = {key: item[key] for key in fields if key in item}
    public.update({key: public_digest_url(item.get(key)) for key in ("original_url", "canonical_url")})
    public["versions"] = [
        {key: row[key] for key in ("version", "sha256", "retrieved_at", "evidence_path") if key in row}
        for row in item.get("versions", [])
        if isinstance(row, dict) and isinstance(row.get("version"), str)
        and effective_source_privacy_by_id(vault, public["source_id"], version=row["version"]) == "public"
        and model_context_privacy(row.get("evidence_path")) == "public"
    ]
    return public


def _redact_evidence(vault: Any, data: dict[str, Any]) -> dict[str, Any]:
    path = vault.checked_path(vault.root / data["evidence_path"])
    metadata = read_reading_metadata(vault, path)
    raw = path.read_text(encoding="utf-8-sig")
    header = raw[:evidence_body_start(raw)]
    header_end = header.count("\n") + bool(header and not header.endswith("\n"))
    lines = [
        (idx, "[redacted]" if (idx <= header_end and line.strip() != "---")
         or model_context_privacy(line) == "local_only" else line)
        for idx, line in enumerate(data["content"].split("\n"), data["start_line"])
        if idx <= data["end_line"]
    ]
    title = metadata.get("title")
    return {
        **data,
        "title": title if isinstance(title, str) and model_context_privacy(title) == "public" else data["source_id"],
        "kind": metadata.get("kind") if model_context_privacy(metadata.get("kind")) == "public" else None,
        "content": "\n".join(line for _, line in lines),
        "numbered_content": "\n".join(f"{idx}: {line}" for idx, line in lines),
    }


def _require_mcp_head(vault: Any, head: str) -> None:
    if vault.git_head() != head:
        raise WikiError(ErrorCode.STALE_BASELINE, "Published topics changed. Retry this MCP read.", stage="mcp")


def _public_topics(vault: Any, head: str) -> list[dict[str, Any]]:
    _require_mcp_head(vault, head)
    topics = list_topics(vault)
    _require_mcp_head(vault, head)
    return [topic for topic in topics if not _topic_is_local_only(vault, topic, head=head)]


def _public_index(topics: list[dict[str, Any]]) -> str:
    lines = [INDEX_HEADER, ""]
    for topic in topics:
        title = html.escape(" ".join(topic["title"].split())).replace("[", "&#91;").replace("]", "&#93;")
        summary = " ".join(topic["summary"].split())
        lines.append(f"- [{title}](./{topic['topic_id']}.md) — {summary}")
    return "\n".join(lines) + "\n"


def _redacted_lint(vault: Any, report: dict[str, Any]) -> dict[str, Any]:
    head = report["git_head"]
    public_pages = {
        topic_id: markdown for topic_id, markdown in _direct_topics(vault, head)
        if published_topic_privacy(vault, topic_id, head=head, include_links=True) == "public"
    }
    diagnostics = []
    for item in report["diagnostics"]:
        if item.get("topic_id") and item["topic_id"] not in public_pages:
            continue
        target = item.get("target")
        if (linked := linked_topic_id(target)) and published_topic_privacy(
            vault, linked, head=head, include_links=True,
        ) == "local_only":
            continue
        if isinstance(target, str) and target.startswith("sources/"):
            _, source_id, *source_path = target.split("/")
            version = source_path[0] if len(source_path) >= 2 else None
            if effective_source_privacy_by_id(vault, source_id, version=version) == "local_only":
                continue
        if model_context_privacy(item) == "local_only" or any(
            effective_source_privacy_by_id(vault, sid) == "local_only" for sid in item.get("source_ids", [])
        ):
            continue
        if item["code"] == "INDEX_BUDGET_EXCEEDED" and len(public_pages) != report["topic_count"]:
            entries = [
                {"topic_id": topic_id, **parse_frontmatter(markdown)[0]} for topic_id, markdown in public_pages.items()
            ]
            size = index_size(_public_index(entries).encode("utf-8"))
            if not index_budget_exceeded(size):
                continue
            item = {**item, **size}
        diagnostics.append(item)
    return {**report, "topic_count": len(public_pages), "diagnostic_count": len(diagnostics), "diagnostics": diagnostics}


def _proposal_is_local_only(vault: Any, proposal: dict[str, Any], candidate_path: Path) -> bool:
    if read_privacy_config(vault)["vault_local_only"] or proposal.get("privacy_scope") == "local_only":
        return True
    topic = str(proposal.get("topic_id", ""))
    if _topic_is_local_only(vault, {"topic_id": topic}):
        return True
    for source in proposal.get("target_sources") or []:
        if isinstance(source, dict) and effective_source_privacy_by_id(
            vault, str(source.get("source_id", "")),
            version=source.get("version") if isinstance(source.get("version"), str) else None,
        ) == "local_only":
            return True
    try:
        candidate = vault.checked_path(candidate_path).read_text(encoding="utf-8")
        if not candidate and proposal.get("revert_action") == "delete_page":
            return False
        frontmatter, body = parse_frontmatter(candidate)
    except (OSError, UnicodeError, WikiError):
        return True
    return (
        frontmatter.get("privacy_scope") == "local_only"
        or model_context_privacy(frontmatter, body) == "local_only"
        or topic_links_are_local_only(vault, topic, vault.git_head(), body, frontmatter=frontmatter)
    )


def _proposal_entry_is_local_only(vault: Any, item: dict[str, Any]) -> bool:
    if model_context_privacy(item.get("title"), item.get("summary_first_line")) == "local_only":
        return True
    try:
        loaded, path = load_proposal(vault, str(item.get("proposal_id", "")), int(item.get("revision", 1)))
        return _proposal_is_local_only(vault, loaded, path.with_name("candidate.md"))
    except (WikiError, ValueError, TypeError):
        return True


def _redact_prepared_snapshot(vault: Any, data: dict[str, Any]) -> None:
    data["existing_pending_proposals"] = [
        item for item in data.get("existing_pending_proposals", []) if not _proposal_entry_is_local_only(vault, item)
    ]
    if (item := data.get("reused_pending_proposal")) and _proposal_entry_is_local_only(vault, item):
        data["reused_pending_proposal"] = None
    for key in ("citation_diagnostics", "drift_report"):
        if key in data:
            data[key] = [
                {**{field: value for field, value in item.items() if field not in {"closest_lines", "reason"}},
                 "old_evidence": {field: value for field, value in item["old_evidence"].items() if field != "excerpt"}}
                for item in data[key]
            ]


def _redacted_status(vault: Any) -> dict[str, Any]:
    head = vault.git_head()
    data = vault_status(vault)
    _require_mcp_head(vault, head)
    data["vault_path"] = ""
    hidden_sources = [
        s for s in data["sources"] if model_context_privacy(s) == "local_only"
        or effective_source_privacy_by_id(vault, str(s.get("source_id", ""))) == "local_only"
    ]
    hidden_topics = [t for t in data["topics"] if _topic_is_local_only(vault, t, head=data["git_head"])]
    data["subscriptions"] = [
        item for item in data["subscriptions"]
        if not _topic_is_local_only(vault, item, head=data["git_head"])
    ]
    data["subscriptions_count"] = len(data["subscriptions"])
    data["sources"] = [s for s in data["sources"] if s not in hidden_sources]
    data["topics"] = [t for t in data["topics"] if t not in hidden_topics]
    visible_proposals: list[dict[str, Any]] = []
    hidden_proposals: list[dict[str, Any]] = []
    for item in data.get("pending_proposals", []):
        if _proposal_entry_is_local_only(vault, item):
            hidden_proposals.append(item)
        else:
            visible_proposals.append(item)
    data["pending_proposals"] = visible_proposals
    data["sources_count"] = len(data["sources"])
    data["topics_count"] = len(data["topics"])
    data["pending_proposals_count"] = len(data["pending_proposals"])
    data["redacted_local_only_sources_count"] = len(hidden_sources)
    data["redacted_local_only_topics_count"] = len(hidden_topics)
    data["redacted_local_only_proposals_count"] = len(hidden_proposals)
    data["redacted_local_only_count"] = len(hidden_sources) + len(hidden_topics) + len(hidden_proposals)
    return data

DEFAULT_PROTOCOL_VERSION = "2024-11-05"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "wiki_capture",
        "description": (
            "Capture an arXiv paper, YouTube video/podcast, public podcast (RSS / Apple Podcasts / Xiaoyuzhou), "
            "web article, direct web PDF, or local .pdf path into the Vault's content-addressed sources/ directory. "
            "Runs via the local MCP host process so it works even when the Agent's shell sandbox blocks network."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Source URL (arXiv, YouTube, podcast RSS/Apple/Xiaoyuzhou, web article/PDF) or local .pdf path.",
                },
                "vault": {
                    "type": "string",
                    "description": "Path to the Knowledge Wiki Vault (optional; defaults to server --vault, KW_VAULT, cwd, or ./vault).",
                },
                "asr": {
                    "type": "string",
                    "enum": ["auto", "none", "qwen3-asr", "whisper", "openai-compatible"],
                    "default": "auto",
                    "description": "ASR backend when audio lacks a transcript (auto uses Vault config if set).",
                },
                "asr_endpoint": {
                    "type": "string",
                    "description": "Optional ASR HTTP endpoint override.",
                },
                "asr_model": {
                    "type": "string",
                    "description": "Optional ASR model name override.",
                },
                "lang": {
                    "type": "string",
                    "default": "auto",
                    "description": "Language hint (e.g. en, zh, auto).",
                },
                "download_media": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also download raw PDF or audio into the Vault's attachments directory.",
                },
                "episode": {
                    "type": "string",
                    "description": "Optional episode title or GUID substring for multi-episode RSS feeds.",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "wiki_import",
        "description": "Import a local PDF, Markdown, HTML, text, subtitle (.vtt/.srt/.json3), or transcript JSON file into sources/.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Local file path to import."},
                "kind": {
                    "type": "string",
                    "enum": ["paper", "transcript", "article"],
                    "description": "Normalized source kind.",
                },
                "vault": {"type": "string", "description": "Optional Vault path."},
                "title": {"type": "string", "description": "Optional display title."},
                "source_id": {"type": "string", "description": "Optional stable source ID override."},
                "url": {"type": "string", "description": "Optional provenance URL to record with the import."},
                "lang": {"type": "string", "default": "unknown", "description": "Language tag for transcripts."},
                "public_safe": {
                    "type": "boolean", "default": False,
                    "description": "Allow external processing of this import, subject to prior privacy restrictions and Vault policy.",
                },
            },
            "required": ["path", "kind"],
        },
    },
    {
        "name": "wiki_validate_digest",
        "description": (
            "Validate a reading manuscript in library/<source-id>/<version>/digest.md against its evidence: "
            "checks evidence links and frontmatter. Skim checks the summary and navigation. "
            "Deep also checks source-specific structure and evidence anchors or transcript coverage and density."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_id": {"type": "string", "description": "Registered source ID."},
                "digest_path": {"type": "string", "description": "Vault-relative or absolute path to digest.md."},
                "vault": {"type": "string", "description": "Optional Vault path."},
                "version": {"type": "string", "description": "Optional specific source version (defaults to current_version)."},
                "depth": {
                    "type": "string", "enum": list(DIGEST_DEPTHS),
                    "description": "Optional validation depth (defaults to frontmatter depth, or deep if absent).",
                },
            },
            "required": ["source_id", "digest_path"],
        },
    },
    {
        "name": "wiki_validate_translation",
        "description": (
            "Validate library/<source-id>/<version>/translation.md against its pinned evidence. "
            "Checks frontmatter, evidence links, coverage, and target-language prose in full or bilingual mode. "
            "Writes translation_validation.json in the same library directory."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_id": {"type": "string", "description": "Registered source ID."},
                "translation_path": {"type": "string", "description": "Vault-relative or absolute path to translation.md."},
                "vault": {"type": "string", "description": "Optional Vault path."},
                "version": {"type": "string", "description": "Optional specific source version (defaults to current_version)."},
                "mode": {
                    "type": "string", "enum": list(TRANSLATION_MODES),
                    "description": "Optional validation mode (defaults to frontmatter translation_mode, or full if absent).",
                },
            },
            "required": ["source_id", "translation_path"],
        },
    },
    {
        "name": "wiki_sources",
        "description": "List all registered sources in the Knowledge Wiki Vault (read-only).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
        },
    },
    {
        "name": "wiki_read_evidence",
        "description": (
            "Read a bounded, line-numbered window of a registered source's evidence.md (read-only). "
            "Use start_line and max_lines to page through long papers or transcripts."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_id": {"type": "string", "description": "Registered source ID."},
                "version": {"type": "string", "description": "Optional source version (defaults to current_version)."},
                "start_line": {"type": "integer", "default": 1, "description": "1-based starting line number."},
                "max_lines": {"type": "integer", "default": 200, "description": "Maximum number of lines per window."},
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
            "required": ["source_id"],
        },
    },
    {
        "name": "wiki_topics",
        "description": "List all published wiki topics in the Knowledge Wiki Vault (read-only).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
        },
    },
    {
        "name": "wiki_search",
        "description": "Search published wiki topics in the Knowledge Wiki Vault (read-only).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query string."},
                "vault": {"type": "string", "description": "Optional Vault path."},
                "limit": {"type": "integer", "default": 10, "description": "Maximum number of hits."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "wiki_show",
        "description": "Read a published wiki topic and its verified evidence citations (read-only).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Published topic slug."},
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
            "required": ["topic"],
        },
    },
    {
        "name": "wiki_lint",
        "description": "Inspect published wiki links, size, freshness, and relative dates (read-only).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
        },
    },
    {
        "name": "wiki_prepare",
        "description": "Prepare a workspace snapshot for ingesting sources into a topic or running Dreaming recheck.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Topic slug."},
                "vault": {"type": "string", "description": "Optional Vault path."},
                "dream": {"type": "boolean", "default": False, "description": "Run Dreaming review on a published topic."},
                "sources": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Source IDs to include (required for ingest).",
                },
                "remove_sources": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Source IDs to remove (only with dream=true).",
                },
                "title": {"type": "string", "description": "Optional human-readable topic title."},
            },
            "required": ["topic"],
        },
    },
    {
        "name": "wiki_review",
        "description": "Read a sealed proposal revision, human review card, diff, and baseline status (read-only).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "proposal_id": {"type": "string", "description": "Proposal ID."},
                "vault": {"type": "string", "description": "Optional Vault path."},
                "revision": {"type": "integer", "description": "Optional revision number."},
            },
            "required": ["proposal_id"],
        },
    },
    {
        "name": "wiki_proposals",
        "description": "List pending or historical proposals in the Vault (read-only; avoids directory scanning).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["pending", "published", "rejected", "superseded", "all"],
                    "default": "pending",
                    "description": "Proposal status filter.",
                },
                "topic": {"type": "string", "description": "Optional topic ID filter."},
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
        },
    },
    {
        "name": "wiki_status",
        "description": "Show a read-only overview of captured sources, published topics, and pending proposals.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
        },
    },
    {
        "name": "wiki_list_episodes",
        "description": (
            "List recent videos or podcast episodes from a YouTube channel/playlist, Podcast RSS feed, "
            "or Apple Podcasts show URL, annotating already_captured and already_subscribed status (read-only)."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "YouTube channel/playlist or Podcast RSS/Apple show URL."},
                "limit": {"type": "integer", "default": 10, "description": "Maximum number of recent items."},
                "include_shorts": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include YouTube Shorts / short clips (<= 3 min) when listing a YouTube channel.",
                },
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
            "required": ["url"],
        },
    },
    {
        "name": "wiki_feed_add",
        "description": "Subscribe to and track a YouTube channel/playlist, Podcast RSS/show, or arXiv research topic.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "YouTube channel/playlist or Podcast RSS/Apple show URL."},
                "query": {"type": "string", "description": "Research topic query to track on arXiv (mutually exclusive with url)."},
                "name": {"type": "string", "description": "Optional display name override."},
                "categories": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional arXiv categories for research topic tracking (e.g. ['cs.AI', 'cs.CL']).",
                },
                "link_topic": {"type": "string", "description": "Optional Vault wiki topic ID associated with this feed."},
                "limit": {"type": "integer", "default": 10, "description": "Number of recent items to preview."},
                "include_shorts": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include YouTube Shorts / short clips in the initial preview.",
                },
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
        },
    },
    {
        "name": "wiki_feed_list",
        "description": "List all configured channel, podcast, and research topic subscriptions (read-only).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
        },
    },
    {
        "name": "wiki_feed_remove",
        "description": "Remove a subscription by sub_id (never deletes captured sources or published wiki notes).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "sub_id": {"type": "string", "description": "Subscription ID to remove."},
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
            "required": ["sub_id"],
        },
    },
    {
        "name": "wiki_feed_check",
        "description": "Check one or all subscriptions for new uncaptured videos, podcast episodes, or arXiv papers.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "sub_id": {"type": "string", "description": "Optional subscription ID (omit to check all)."},
                "limit": {"type": "integer", "default": 10, "description": "Max items per subscription."},
                "mark_seen": {"type": "boolean", "default": False, "description": "Update seen watermark after checking."},
                "include_shorts": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include YouTube Shorts / short clips (<= 3 min) when checking YouTube channels.",
                },
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
        },
    },
    {
        "name": "wiki_asr_status",
        "description": "Inspect Vault ASR config, isolated .venv-asr installed engines, and local ASR server /health (read-only).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
        },
    },
    {
        "name": "wiki_recover",
        "description": "Reconcile any interrupted publication transactions in the Vault.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string", "description": "Optional Vault path."},
            },
        },
    },

    {
        "name": "wiki_feed_policy",
        "description": "Update subscription capture policy.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "sub_id": {"type": "string"},
                "mode": {"type": "string", "enum": ["notify", "capture", "digest"]},
                "auto_since": {"type": "string"},
                "clear_auto_since": {"type": "boolean"},
                "min_duration_seconds": {"type": "integer"},
                "exclude_keywords": {"type": "array", "items": {"type": "string"}},
                "backfill_limit": {"type": "integer"},
                "vault": {"type": "string"},
            },
            "required": ["sub_id"],
        },
    },
    {
        "name": "wiki_feed_sync",
        "description": "Synchronize subscription updates, optionally as a dry run.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "sub_id": {"type": "string"},
                "limit": {"type": "integer", "default": 10},
                "max_items": {"type": "integer", "default": 3},
                "max_asr_minutes": {"type": "integer", "default": 180},
                "asr": {"type": "string", "default": "auto"},
                "dry_run": {"type": "boolean", "default": False},
                "retry_failed": {"type": "boolean", "default": False},
                "window": {"type": "string"},
                "include_backfill": {"type": "boolean"},
                "ac_only": {"type": "boolean"},
                "prevent_sleep": {"type": "boolean"},
                "with_digest": {"type": "boolean"},
                "max_digests": {"type": "integer"},
                "digest_backend": {
                    "type": "string",
                    "enum": ["auto", "codex", "claude", "command"],
                },
                "vault": {"type": "string"},
            },
        },
    },
    {"name":"wiki_feed_schedule_status","description":"Read scheduler installation and feed sync status.","annotations":{"readOnlyHint":True,"destructiveHint":False,"idempotentHint":True,"openWorldHint":False},"inputSchema":{"type":"object","properties":{"log_lines":{"type":"integer","default":10},"vault":{"type":"string"}}}},
    {
        "name": "wiki_feed_digest_config",
        "description": "Inspect or configure global automatic digest switch and quotas.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "backend": {
                    "type": "string",
                    "enum": ["auto", "codex", "claude", "command"],
                },
                "max_digests_per_run": {"type": "integer"},
                "max_digests_per_day": {"type": "integer"},
                "max_source_chars": {"type": "integer"},
                "command_template": {"type": "string"},
                "vault": {"type": "string"},
            },
        },
    },
    {
        "name": "wiki_feed_schedule",
        "description": "Inspect or manage the feed sync system schedule.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["install", "status", "uninstall"],
                },
                "every": {"type": "string"},
                "at": {"type": "string"},
                "window": {"type": "string"},
                "include_backfill": {"type": "boolean"},
                "ac_only": {"type": "boolean"},
                "prevent_sleep": {"type": "boolean"},
                "with_digest": {"type": "boolean"},
                "max_items": {"type": "integer"},
                "max_asr_minutes": {"type": "integer"},
                "max_digests": {"type": "integer"},
                "digest_backend": {
                    "type": "string",
                    "enum": ["auto", "codex", "claude", "command"],
                },
                "asr": {"type": "string"},
                "load": {"type": "boolean"},
                "unload": {"type": "boolean"},
                "log_lines": {"type": "integer"},
                "vault": {"type": "string"},
            },
        },
    },
    {
        "name": "wiki_discover_papers",
        "description": "Discover and filter high-quality topic papers (combining arXiv title/abstract search with zero-key OpenAlex citation, venue, open-code, and admin-flag signals). Read-only; does not mutate subscriptions or Vault state.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Research topic or keywords (e.g. 'JEPA', 'world models')."},
                "sort": {
                    "type": "string",
                    "enum": ["hybrid", "citations", "recent", "relevance"],
                    "default": "hybrid",
                },
                "categories": {"type": "array", "items": {"type": "string"}},
                "since_year": {"type": "integer"},
                "min_citations": {"type": "integer"},
                "venue_only": {"type": "boolean", "default": False},
                "with_code_only": {"type": "boolean", "default": False},
                "exclude_keywords": {"type": "array", "items": {"type": "string"}},
                "include_flagged": {"type": "boolean", "default": False},
                "enrich_citations": {"type": "boolean", "default": True},
                "limit": {"type": "integer", "default": 15},
                "vault": {"type": "string"},
            },
            "required": ["query"],
        },
    },
]

MCP_PROFILES: dict[str, tuple[str, ...]] = {
    "bridge": ("wiki_capture", "wiki_discover_papers", "wiki_list_episodes", "wiki_feed_add", "wiki_feed_check", "wiki_feed_sync", "wiki_asr_status"),
    "reader": (
        "wiki_topics", "wiki_search", "wiki_show", "wiki_read_evidence", "wiki_sources", "wiki_status", "wiki_capture",
        "wiki_discover_papers", "wiki_lint",
    ),
    "full": tuple(item["name"] for item in TOOL_DEFINITIONS),
}

_CLI_SUBCOMMANDS = {
    "asr-status": "asr status",
    "discover-papers": "discover",
    "feed-schedule-status": "feed schedule status",
    "list-episodes": "episodes",
    "read-evidence": "evidence",
}

RESOURCE_DEFINITIONS: list[dict[str, str]] = [
    {"uri": "transfolio://index", "name": "Published Wiki Index", "mimeType": "text/markdown"},
    {"uri": "transfolio://status", "name": "Vault Status Summary", "mimeType": "application/json"},
]

PROMPT_DEFINITIONS: dict[str, dict[str, Any]] = {
    "transfolio_qa": {"name": "transfolio_qa", "description": "Answer from published, verified wiki evidence only.", "arguments": [{"name": "question", "required": True}]},
    "transfolio_capture": {"name": "transfolio_capture", "description": "Capture a source and draft a faithful, validated digest.", "arguments": [{"name": "url", "required": True}]},
    "transfolio_dream_check": {"name": "transfolio_dream_check", "description": "Recheck topic drift and prepare a human-reviewed revision.", "arguments": [{"name": "topic", "required": True}]},
}


def get_profile_tool_definitions(profile: str) -> list[dict[str, Any]]:
    if profile not in MCP_PROFILES:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Unknown MCP profile: {profile}", repair_hints={"allowed_profiles": ["bridge", "reader", "full"]})
    allowed = set(MCP_PROFILES[profile])
    return [item for item in TOOL_DEFINITIONS if item["name"] in allowed]


class KnowledgeWikiMcpServer:
    """Pure-stdlib JSON-RPC 2.0 MCP server for Knowledge Wiki."""

    def __init__(
        self,
        *,
        default_vault: Path | None = None,
        fetcher: HttpFetcher | None = None,
        profile: str = "full",
    ) -> None:
        get_profile_tool_definitions(profile)
        self.default_vault = default_vault
        self.fetcher = fetcher
        self.profile = profile
        self._allowed_tools = set(MCP_PROFILES[profile])

    def _resolve_vault(self, vault_arg: str | None) -> Path:
        if vault_arg and str(vault_arg).strip():
            return resolve_vault_path(str(vault_arg).strip())
        if self.default_vault is not None:
            return resolve_vault_path(self.default_vault)
        return resolve_vault_path()

    def call_tool(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        """Dispatch a tool call and return an MCP CallToolResult payload."""
        args = arguments if isinstance(arguments, dict) else {}
        cmd_label = name.removeprefix("wiki_").replace("_", "-")
        redact_read = False
        expose_local = False
        try:
            if name in {item["name"] for item in TOOL_DEFINITIONS} and name not in self._allowed_tools:
                cli_subcommand = _CLI_SUBCOMMANDS.get(cmd_label, cmd_label.replace("feed-", "feed ", 1))
                if name == "wiki_feed_schedule":
                    action = args.get("action")
                    if action not in ("install", "uninstall"):
                        action = "status"
                    cli_subcommand = f"feed schedule {action}"
                raise WikiError(
                    ErrorCode.INVALID_INPUT,
                    f"Tool '{name}' is not enabled by the '{self.profile}' MCP profile.",
                    repair_hints={
                        "active_profile": self.profile,
                        "enable_with_profile": "full",
                        "cli_alternative": f"folio {cli_subcommand}",
                    },
                )
            if name == "wiki_discover_papers":
                query = str(args.get("query") or "").strip()
                if not query:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Missing required argument: query")
                vault_obj: Any = None
                try:
                    resolved = self._resolve_vault(args.get("vault"))
                    if (resolved / ".knowledge-wiki" / "config.json").is_file():
                        vault_obj = load_vault(resolved)
                except WikiError:
                    vault_obj = None
                cats = args.get("categories")
                if isinstance(cats, str):
                    cats = [c.strip() for c in cats.split(",") if c.strip()]
                excludes = args.get("exclude_keywords")
                if isinstance(excludes, str):
                    excludes = [w.strip() for w in excludes.split(",") if w.strip()]
                data = discover_papers(
                    query,
                    sort=str(args.get("sort") or "hybrid"),
                    categories=cats if isinstance(cats, list) else None,
                    since_year=int(args["since_year"]) if args.get("since_year") is not None else None,
                    min_citations=int(args["min_citations"]) if args.get("min_citations") is not None else None,
                    venue_only=bool(args.get("venue_only", False)),
                    with_code_only=bool(args.get("with_code_only", False)),
                    exclude_keywords=excludes if isinstance(excludes, list) else None,
                    include_flagged=bool(args.get("include_flagged", False)),
                    enrich_citations=bool(args.get("enrich_citations", True)),
                    limit=int(args.get("limit", 15)),
                    vault=vault_obj,
                    fetcher=self.fetcher,
                )
                payload = ok_response(cmd_label, data)
                return {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": False,
                }

            redact_read = name in _REDACTED_READ_TOOLS
            vault = load_vault(self._resolve_vault(args.get("vault")))
            if redact_read:
                expose_local = read_privacy_config(vault)["mcp_expose_local_only"]

            if name == "wiki_capture":
                url = str(args.get("url") or "").strip()
                if not url:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Missing required argument: url")
                asr_adapter = resolve_asr_adapter(
                    str(args.get("asr") or "auto"),
                    endpoint=args.get("asr_endpoint"),
                    model=args.get("asr_model"),
                    vault=vault,
                )
                data = capture_url(
                    vault,
                    url,
                    asr_adapter=asr_adapter,
                    language=str(args.get("lang") or "auto"),
                    download_media=bool(args.get("download_media", False)),
                    episode_hint=args.get("episode"),
                    fetcher=self.fetcher,
                )
            elif name == "wiki_import":
                raw_path = str(args.get("path") or "").strip()
                kind = str(args.get("kind") or "").strip()
                if not raw_path or not kind:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Missing required arguments: path and kind")
                data = import_local_file(
                    vault,
                    Path(raw_path),
                    kind=kind,
                    title=args.get("title"),
                    source_id=args.get("source_id"),
                    original_url=args.get("url"),
                    language=str(args.get("lang") or "unknown"),
                    public_safe=args.get("public_safe", False),
                    local_only=args.get("local_only", False),
                )
            elif name in ("wiki_validate_digest", "wiki_validate_translation"):
                source_id = str(args.get("source_id") or "").strip()
                path_arg = "translation_path" if name == "wiki_validate_translation" else "digest_path"
                raw_path = str(args.get(path_arg) or "").strip()
                if not source_id or not raw_path:
                    raise WikiError(ErrorCode.INVALID_INPUT, f"Missing required arguments: source_id and {path_arg}")
                if name == "wiki_validate_translation":
                    report = validate_translation(
                        vault, source_id, Path(raw_path), version=args.get("version"), mode=args.get("mode"),
                    )
                else:
                    report = validate_digest(
                        vault, source_id, Path(raw_path), version=args.get("version"), depth=args.get("depth"),
                    )
                if not report["valid"]:
                    first_err = report["errors"][0]
                    raise WikiError(
                        first_err["error_code"],
                        first_err["message"],
                        repair_hints={
                            "validation_path": report["validation_path"],
                            "errors": report["errors"],
                            "warnings": report["warnings"],
                        },
                        partial_artifacts=report,
                    )
                data = report
            elif name == "wiki_sources":
                items = [
                    json.loads(reg_file.read_text(encoding="utf-8"))
                    for reg_file in sorted(vault.source_registry_dir.glob("*.json"))
                ]
                if expose_local:
                    public_items, redacted = items, 0
                else:
                    public_items = [
                        _public_source_registry(vault, item) for item in items
                        if isinstance(item, dict) and isinstance(item.get("source_id"), str)
                        and item.get("privacy_scope") != "local_only"
                        and model_context_privacy(item.get("source_id"), item.get("title")) == "public"
                        and effective_source_privacy_by_id(
                            vault, str(item.get("source_id", "")), version=item.get("current_version"),
                        ) == "public"
                    ]
                    redacted = len(items) - len(public_items)
                data = {"count": len(public_items), "sources": public_items, "redacted_local_only_count": redacted}
            elif name == "wiki_read_evidence":
                source_id = str(args.get("source_id") or "").strip()
                if not source_id:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Missing required argument: source_id")
                if not expose_local and effective_source_privacy_by_id(vault, source_id, version=args.get("version")) == "local_only":
                    raise _mcp_private_read("evidence")
                data = read_source_evidence(
                    vault,
                    source_id,
                    version=args.get("version"),
                    start_line=int(args.get("start_line", 1)),
                    max_lines=int(args.get("max_lines", 200)),
                )
                if not expose_local:
                    if effective_source_privacy_by_id(vault, source_id, version=data["version"]) == "local_only":
                        raise _mcp_private_read("evidence")
                    data = _redact_evidence(vault, data)
            elif name == "wiki_topics":
                head = vault.git_head()
                topics = list_topics(vault)
                if not expose_local:
                    _require_mcp_head(vault, head)
                private = [] if expose_local else [t for t in topics if _topic_is_local_only(vault, t, head=head)]
                visible = [t for t in topics if t not in private]
                data = {"count": len(visible), "topics": visible, "redacted_local_only_count": len(private)}
            elif name == "wiki_search":
                query = str(args.get("query") or "").strip()
                if not query:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Missing required argument: query")
                limit = int(args.get("limit", 10))
                if expose_local:
                    visible = search_wiki(vault, query, limit=limit)
                    redacted = 0
                else:
                    head = vault.git_head()
                    all_hits = search_wiki(vault, query, limit=max(limit, 1000))
                    _require_mcp_head(vault, head)
                    visible = [h for h in all_hits if not _topic_is_local_only(vault, h, head=head)]
                    redacted = len(all_hits) - len(visible)
                    visible = visible[:limit]
                data = {"count": len(visible), "hits": visible, "redacted_local_only_count": redacted}
            elif name == "wiki_show":
                topic = str(args.get("topic") or "").strip()
                if not topic:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Missing required argument: topic")
                data = show_topic(vault, topic)
                if not expose_local:
                    if _topic_is_local_only(vault, {"topic_id": topic}, head=data["git_head"]):
                        raise _mcp_private_read("show")
                    frontmatter = "\n".join(
                        f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in data["frontmatter"].items()
                    )
                    data["content"] = f"---\n{frontmatter}\n---\n{data['body']}"
            elif name == "wiki_prepare":
                topic = str(args.get("topic") or "").strip()
                if not topic:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Missing required argument: topic")
                sources = [str(s) for s in (args.get("sources") or [])]
                remove_sources = [str(s) for s in (args.get("remove_sources") or [])]
                if not expose_local and _prepare_is_local_only(
                    vault, topic, [{"source_id": sid} for sid in (*sources, *remove_sources)], title=args.get("title"),
                ):
                    raise _mcp_private_read("prepare")
                if bool(args.get("dream", False)):
                    data = prepare_dream(vault, topic, add_source_ids=sources, remove_source_ids=remove_sources)
                else:
                    if remove_sources:
                        raise WikiError(ErrorCode.INVALID_INPUT, "remove_sources requires dream=true.")
                    data = prepare_ingest(vault, topic, sources, title=args.get("title"))
                if not expose_local:
                    if data.get("privacy_scope") == "local_only" or _prepare_is_local_only(
                        vault, topic, data["sources"], title=data.get("title"),
                    ):
                        raise _mcp_private_read("prepare")
                    _redact_prepared_snapshot(vault, data)
            elif name == "wiki_review":
                proposal_id = str(args.get("proposal_id") or "").strip()
                if not proposal_id:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Missing required argument: proposal_id")
                revision = int(args["revision"]) if args.get("revision") is not None else None
                review = review_proposal(vault, proposal_id, revision=revision)
                if not expose_local:
                    candidate = (vault.root / review["review_md_path"]).with_name("candidate.md")
                    if _proposal_is_local_only(vault, review, candidate):
                        raise _mcp_private_read("review")
                data = review
            elif name == "wiki_proposals":
                status_filter = str(args.get("status") or "pending")
                topic_filter = str(args["topic"]).strip() if args.get("topic") else None
                items = list_proposals(vault, status=status_filter, topic_id=topic_filter)
                if expose_local:
                    visible, redacted = items, 0
                else:
                    visible = [item for item in items if not _proposal_entry_is_local_only(vault, item)]
                    redacted = len(items) - len(visible)
                data = {"count": len(visible), "status_filter": status_filter, "proposals": visible, "redacted_local_only_count": redacted}
            elif name == "wiki_status":
                data = vault_status(vault) if expose_local else _redacted_status(vault)
            elif name == "wiki_lint":
                data = lint_vault(vault)
                if not expose_local:
                    data = _redacted_lint(vault, data)
            elif name == "wiki_list_episodes":
                url = str(args.get("url") or "").strip()
                if not url:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Missing required argument: url")
                data = list_episodes(
                    vault,
                    url,
                    limit=int(args.get("limit", 10)),
                    fetcher=self.fetcher,
                    include_shorts=bool(args.get("include_shorts", False)),
                )
            elif name == "wiki_feed_add":
                cats = [str(c) for c in (args.get("categories") or [])] if args.get("categories") else None
                data = add_subscription(
                    vault,
                    url=args.get("url"),
                    query=args.get("query"),
                    name=args.get("name"),
                    categories=cats,
                    link_topic=args.get("link_topic"),
                    limit=int(args.get("limit", 10)),
                    fetcher=self.fetcher,
                    include_shorts=bool(args.get("include_shorts", False)),
                )
            elif name == "wiki_feed_list":
                subs = list_subscriptions(vault)
                data = {"count": len(subs), "subscriptions": subs}
            elif name == "wiki_feed_remove":
                sub_id = str(args.get("sub_id") or "").strip()
                if not sub_id:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Missing required argument: sub_id")
                data = remove_subscription(vault, sub_id)
            elif name == "wiki_feed_check":
                data = check_subscriptions(
                    vault,
                    sub_id=args.get("sub_id"),
                    limit=int(args.get("limit", 10)),
                    mark_seen=bool(args.get("mark_seen", False)),
                    fetcher=self.fetcher,
                    include_shorts=bool(args.get("include_shorts", False)),
                )
            elif name == "wiki_feed_policy":
                data = update_subscription_policy(
                    vault,
                    str(args.get("sub_id") or ""),
                    mode=args.get("mode"),
                    auto_since=args.get("auto_since"),
                    clear_auto_since=bool(args.get("clear_auto_since", False)),
                    min_duration_seconds=args.get("min_duration_seconds"),
                    exclude_keywords=args.get("exclude_keywords"),
                    backfill_limit=args.get("backfill_limit"),
                )
            elif name == "wiki_feed_sync":
                requested_backend = str(args.get("digest_backend") or "").strip().lower()
                with_digest = bool(args.get("with_digest", False))
                if self.profile == "bridge" and (
                    with_digest or args.get("digest_backend") is not None or args.get("max_digests") is not None
                ):
                    raise WikiError(
                        ErrorCode.SCOPE_VIOLATION,
                        "Automatic digesting is disabled in the MCP bridge profile.",
                        stage="mcp",
                        repair_hints={"action": "Run `folio feed sync --with-digest` directly from a host terminal or configure auto-digest locally."},
                    )
                if requested_backend == "command":
                    raise WikiError(ErrorCode.SCOPE_VIOLATION, "Custom command digest backend cannot be invoked via MCP.", stage="mcp")
                if with_digest and self.profile != "bridge" and requested_backend == "":
                    if read_auto_digest_config(vault).get("backend") == "command":
                        raise WikiError(ErrorCode.SCOPE_VIOLATION, "Custom command digest backend cannot be invoked via MCP.", stage="mcp")
                data = sync_subscriptions(
                    vault,
                    sub_id=args.get("sub_id"),
                    limit=int(args.get("limit", 10)),
                    max_items=int(args.get("max_items", 3)),
                    max_asr_minutes=int(args.get("max_asr_minutes", 180)),
                    asr_name=str(args.get("asr") or "auto"),
                    dry_run=bool(args.get("dry_run", False)),
                    retry_failed=bool(args.get("retry_failed", False)),
                    fetcher=self.fetcher,
                    window=args.get("window"),
                    include_backfill=bool(args.get("include_backfill", False)),
                    ac_only=bool(args.get("ac_only", False)),
                    prevent_sleep=bool(args.get("prevent_sleep", False)),
                    with_digest=bool(args.get("with_digest", False)),
                    max_digests=args.get("max_digests"),
                    digest_backend=args.get("digest_backend"),
                )
            elif name == "wiki_feed_schedule_status":
                data = feed_schedule_status(
                    vault, log_lines=int(args.get("log_lines", 10))
                )
            elif name == "wiki_feed_digest_config":
                if str(args.get("backend") or "").strip().lower() == "command" or (
                    args.get("command_template") not in (None, "")
                ) or ("command_env_vars" in args and args.get("command_env_vars") is not None):
                    raise WikiError(ErrorCode.SCOPE_VIOLATION, "Custom command digest backend cannot be configured via MCP.", stage="mcp")
                keys = (
                    "enabled",
                    "backend",
                    "max_digests_per_run",
                    "max_digests_per_day",
                    "max_source_chars",
                    "command_template",
                )
                if any(key in args for key in keys):
                    data = configure_auto_digest(
                        vault,
                        enabled=args.get("enabled"),
                        backend=args.get("backend"),
                        max_digests_per_run=args.get("max_digests_per_run"),
                        max_digests_per_day=args.get("max_digests_per_day"),
                        max_source_chars=args.get("max_source_chars"),
                        command_template=args.get("command_template"),
                    )
                else:
                    data = read_auto_digest_config(vault)
                    try:
                        state = json.loads(sync_state_file(vault).read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        state = {}
                    data["today_used"] = int(state.get("daily_digest_counts", {}).get(date.today().isoformat(), 0))
            elif name == "wiki_feed_schedule":
                requested_backend = str(args.get("digest_backend") or "").strip().lower()
                if requested_backend == "command":
                    raise WikiError(ErrorCode.SCOPE_VIOLATION, "Custom command digest backend cannot be invoked via MCP.", stage="mcp")
                action = args.get("action")
                if action == "install":
                    if bool(args.get("with_digest", False)) and requested_backend == "":
                        if read_auto_digest_config(vault).get("backend") == "command":
                            raise WikiError(ErrorCode.SCOPE_VIOLATION, "Custom command digest backend cannot be invoked via MCP.", stage="mcp")
                    window = args.get("window")
                    every = args.get("every")
                    at = args.get("at")
                    if not every and not at:
                        if window:
                            at = window.split("-")[0]
                        else:
                            every = "6h"
                    data = install_feed_schedule(
                        vault,
                        every=every,
                        at=at,
                        window=window,
                        include_backfill=bool(args.get("include_backfill", False)),
                        ac_only=bool(args.get("ac_only", False)),
                        prevent_sleep=bool(args.get("prevent_sleep", False)),
                        with_digest=bool(args.get("with_digest", False)),
                        max_items=int(args.get("max_items", 3)),
                        max_asr_minutes=int(args.get("max_asr_minutes", 180)),
                        max_digests=args.get("max_digests"),
                        digest_backend=args.get("digest_backend"),
                        asr_name=str(args.get("asr") or "auto"),
                        load=bool(args.get("load", True)),
                    )
                elif action == "uninstall":
                    data = uninstall_feed_schedule(
                        vault, unload=bool(args.get("unload", True))
                    )
                else:
                    data = feed_schedule_status(
                        vault, log_lines=int(args.get("log_lines", 10))
                    )
            elif name == "wiki_asr_status":
                data = asr_status(vault=vault)
            elif name == "wiki_recover":
                data = recover_vault(vault)
            else:
                raise WikiError(ErrorCode.INVALID_INPUT, f"Unknown MCP tool: {name}")

            payload = ok_response(cmd_label, data)
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                "isError": False,
            }
        except WikiError as exc:
            if redact_read and not expose_local and exc.error_code != ErrorCode.PRIVACY_BLOCKED:
                exc = WikiError(exc.error_code, "Could not read the requested Vault data.", stage="mcp")
            payload = error_response(cmd_label, exc)
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                "isError": True,
            }
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            message = "Could not read the requested Vault data." if redact_read and not expose_local else str(exc)
            payload = error_response(cmd_label, WikiError(ErrorCode.INVALID_INPUT, message))
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                "isError": True,
            }

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Process a single JSON-RPC 2.0 request/notification and return a response or None."""
        method = message.get("method")
        msg_id = message.get("id")
        is_notification = "id" not in message

        if not isinstance(method, str):
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32600, "message": "Invalid JSON-RPC request: missing method"},
            }

        # Standard MCP notifications require no response.
        if is_notification or method.startswith("notifications/"):
            return None

        params = message.get("params") if isinstance(message.get("params"), dict) else {}

        if method == "initialize":
            client_proto = params.get("protocolVersion")
            proto = client_proto if isinstance(client_proto, str) and client_proto.startswith("202") else DEFAULT_PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": "knowledge-wiki",
                        "version": __version__,
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": get_profile_tool_definitions(self.profile)}}

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": "Missing tool name in tools/call"},
                }
            result = self.call_tool(tool_name, params.get("arguments"))
            return {"jsonrpc": "2.0", "id": msg_id, "result": result}

        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": RESOURCE_DEFINITIONS}}
        if method == "resources/read":
            uri = params.get("uri")
            if uri not in ("transfolio://index", "transfolio://status"):
                return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "Unknown resource URI"}}
            path = self._resolve_vault(None)
            try:
                vault = load_vault(path)
                if uri == "transfolio://index":
                    if read_privacy_config(vault)["mcp_expose_local_only"]:
                        proc = run_git(vault.root, ["show", "HEAD:wiki/_index.md"], check=False)
                        body = proc.stdout if proc.returncode == 0 else "# Published Wiki Index\n\nNo published index is available yet.\n"
                    else:
                        body = _public_index(_public_topics(vault, vault.git_head()))
                    mime = "text/markdown"
                else:
                    body = json.dumps(vault_status(vault) if read_privacy_config(vault)["mcp_expose_local_only"] else _redacted_status(vault), ensure_ascii=False, indent=2)
                    mime = "application/json"
            except WikiError:
                body = ("# Published Wiki Index\n\nVault is not initialized; no published index is available.\n" if uri.endswith("index") else json.dumps({"initialized": False, "vault_path": ""}, indent=2))
                mime = "text/markdown" if uri.endswith("index") else "application/json"
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"contents": [{"uri": uri, "mimeType": mime, "text": body}]}}
        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": list(PROMPT_DEFINITIONS.values())}}
        if method == "prompts/get":
            name = params.get("name")
            prompt = PROMPT_DEFINITIONS.get(name)
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            required = {"transfolio_qa": "question", "transfolio_capture": "url", "transfolio_dream_check": "topic"}.get(name)
            if prompt is None or required not in args or not str(args.get(required) or "").strip():
                return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "Unknown prompt or missing required argument"}}
            content = {
                "transfolio_qa": f"Answer this question using only published topics: {args[required]}. Use wiki_topics, wiki_search, wiki_show, and wiki_read_evidence; cite verified lines/timestamps, never mix unapproved drafts, and state gaps explicitly.",
                "transfolio_capture": f"Capture {args[required]} with wiki_capture, then draft a faithful digest and run folio validate-digest.",
                "transfolio_dream_check": f"Run folio prepare {args[required]} --dream; inspect source_diagnostics and citation_diagnostics, then stop for human approval before publish.",
            }[name]
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"description": prompt["description"], "messages": [{"role": "user", "content": {"type": "text", "text": content}}]}}

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def _read_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read one JSON-RPC message supporting both newline-delimited JSON and Content-Length framing."""
    while True:
        line = stream.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            # Consume remaining header lines until blank separator line.
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body:
                return None, "lsp"
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(stripped.decode("utf-8")), "ndjson"


def _write_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio(
    *,
    default_vault: Path | None = None,
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
    fetcher: HttpFetcher | None = None,
    profile: str = "full",
) -> int:
    """Run the MCP stdio loop until EOF."""
    reader = in_stream or sys.stdin.buffer
    writer = out_stream or sys.stdout.buffer
    server = KnowledgeWikiMcpServer(default_vault=default_vault, fetcher=fetcher, profile=profile)

    while True:
        try:
            msg, framing = _read_message(reader)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            _write_message(writer, err, "ndjson")
            continue
        if msg is None:
            return 0
        response = server.handle_message(msg)
        if response is not None:
            _write_message(writer, response, framing)
