"""Publish a verified proposal with a narrow Git commit and a recovery journal."""

from __future__ import annotations

import html
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import CONTRACT_VERSION
from .errors import ErrorCode, WikiError
from .evidence import PAGE_TYPES, parse_frontmatter, verify_candidate_markdown
from .privacy import effective_topic_privacy
from .proposals import (
    _read_json,
    amend_proposal,
    load_proposal,
    read_sealed_files,
    require_fresh,
    require_pending,
    revert_target,
    seal_proposal,
    topic_paths,
)
from .transactions import (
    commit_publication,
    published_transaction,
    recover_vault_locked,
)
from .vault import (
    Vault,
    atomic_write_bytes,
    atomic_write_json,
    check_formal_tree_clean,
    check_git_author,
    read_autonomy_mode,
    read_git_blob,
    run_git,
    sha256_bytes,
    utc_now_iso,
)

INDEX_HEADER = "# Knowledge Wiki Index"
INDEX_ENTRY_PREFIX = "<!-- knowledge-wiki-topic "
INDEX_ENTRY_SUFFIX = " -->"
INDEX_MAX_LINES = 200
INDEX_MAX_BYTES = 25_000


def index_size(contents: bytes) -> dict[str, int]:
    return {"lines": len(contents.splitlines()), "bytes": len(contents)}


def index_budget_exceeded(size: dict[str, int]) -> bool:
    return size["lines"] > INDEX_MAX_LINES or size["bytes"] > INDEX_MAX_BYTES


def _publication_receipt(receipt: dict[str, Any], contents: bytes, candidate: str) -> dict[str, Any]:
    if receipt.get("auto_published"):
        frontmatter, _ = parse_frontmatter(candidate)
        commit = receipt.get("published_commit") or receipt.get("git_head")
        receipt = {
            **receipt,
            "needs_review": frontmatter["status"] == "needs_review",
            "revert_command": f"folio revert {commit}" if commit else None,
        }
    size = index_size(contents)
    if not index_budget_exceeded(size):
        return receipt
    warning = {
        "error_code": "INDEX_BUDGET_EXCEEDED",
        "message": "The wiki index exceeds 200 lines or 25 KB.",
        "repair_hints": {"action": "Use an overview page to organize related topics."},
        **size,
    }
    return {**receipt, "index_budget_exceeded": True, "warnings": [*receipt.get("warnings", []), warning]}


def _topic_entry(topic_id: str, markdown: str, relation: dict[str, Any]) -> dict[str, Any]:
    frontmatter, _ = parse_frontmatter(markdown)
    return {"topic_id": topic_id, **frontmatter, "source_count": len(relation.get("sources", []))}


def _uses_wikilinks(vault: Vault) -> bool:
    try:
        config = json.loads(vault.checked_path(vault.config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(config, dict) and config.get("link_style") == "obsidian_wikilink"


def _render_index(
    vault: Vault, replacement: dict[str, Any] | None = None, *, exclude_topic: str | None = None,
    log: bytes = b"",
) -> str:
    vault.checked_path(vault.wiki_dir)
    entries = {}
    for page in sorted(vault.wiki_dir.glob("*.md")):
        if page.name in {"_index.md", "_log.md"} or page.stem == exclude_topic:
            continue
        page, relation = topic_paths(vault, page.stem)
        if page.is_file():
            entries[page.stem] = _topic_entry(
                page.stem, page.read_text(encoding="utf-8"), _read_json(relation) if relation.is_file() else {},
            )
    if replacement:
        entries[replacement["topic_id"]] = replacement

    groups: dict[str, list[str]] = {page_type: [] for page_type in PAGE_TYPES}
    wikilinks = _uses_wikilinks(vault)
    for topic_id, entry in sorted(entries.items()):
        title = html.escape(" ".join(entry["title"].split())).replace("|", "&#124;")
        title = title.replace("[", "&#91;").replace("]", "&#93;").replace("\\", "&#92;")
        link = f"[[wiki/{topic_id}|{title}]]" if wikilinks else f"[{title}](./{topic_id}.md)"
        summary = " ".join(entry["summary"].split())
        tags = ", ".join(" ".join(tag.split()) for tag in entry["tags"])
        group = groups[entry["type"]]
        group.append(f"- {link} — {summary} ({entry['source_count']} sources)")
        if tags:
            group.append(f"  - Tags: {tags}")
        record = json.dumps(entry, ensure_ascii=False, sort_keys=True)
        record = record.replace("--", r"\u002d\u002d").replace("<", r"\u003c").replace(">", r"\u003e")
        group.extend([f"  {INDEX_ENTRY_PREFIX}{record}{INDEX_ENTRY_SUFFIX}", ""])
    lines = [INDEX_HEADER, ""]
    if log:
        # Give the index a revision marker even when only the body of a topic changed.
        lines.extend([f"<!-- knowledge-wiki-log-sha256 {sha256_bytes(log)} -->", ""])
    for page_type, group in groups.items():
        if group:
            lines.extend([f"## {page_type.title()}", "", *group])
    return "\n".join(lines)


def rebuild_index_md(vault: Vault) -> str:
    """Render the formal index deterministically from wiki pages and topic relations."""
    log = vault.checked_path(vault.wiki_dir / "_log.md")
    return _render_index(vault, log=log.read_bytes() if log.is_file() else b"")


def _append_log(
    previous: bytes,
    topic_id: str,
    revision: int,
    *,
    is_revert: bool,
    auto_published: bool = False,
) -> bytes:
    log = previous or b"# Knowledge Wiki Log\n\n"
    if not log.endswith(b"\n"):
        log += b"\n"
    if not log.endswith(b"\n\n"):
        log += b"\n"
    operation = "revert" if is_revert else "publish"
    suffix = " [auto]" if auto_published and not is_revert else ""
    return log + f"## [{utc_now_iso()[:10]}] {operation} | {topic_id} (r{revision}){suffix}\n\n".encode("utf-8")


def publish_proposal(
    vault: Vault,
    proposal_id: str,
    revision: int,
    seal_sha256: str,
    *,
    auto_published: bool = False,
    execution_guard: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Verify approval, materialize formal files, and record one scoped Git commit."""
    with vault.write_lock():
        recovery = recover_vault_locked(vault)
        proposal, proposal_path = load_proposal(vault, proposal_id, revision)
        if proposal["status"] != "published":
            require_pending(proposal)
        if seal_sha256 != proposal.get("seal_sha256"):
            raise WikiError(ErrorCode.SEAL_MISMATCH, "Approval seal does not match the revision.")
        candidate, _ = read_sealed_files(vault, proposal_path, proposal)
        if proposal["status"] == "published":
            contents = read_git_blob(vault, proposal["published_commit"], "wiki/_index.md") or b""
            for result in recovery["finalized"]:
                if (result["proposal_id"], result["revision"]) == (proposal_id, revision):
                    return _publication_receipt({**result, **proposal}, contents, candidate)
            return _publication_receipt({**published_transaction(vault, proposal), **proposal}, contents, candidate)

        is_revert = proposal.get("operation") == "revert"
        if is_revert and auto_published:
            raise WikiError(
                ErrorCode.INVALID_INPUT,
                "Revert proposals require explicit publish approval and cannot be auto-published.",
            )
        if auto_published:
            autonomy_mode, _ = read_autonomy_mode(vault)
            if autonomy_mode != "autonomous":
                return {
                    **proposal,
                    "auto_published": False,
                    "auto_publish_skipped_reason": f"Vault autonomy_mode is '{autonomy_mode}'.",
                }
            proposal["auto_published"] = True

        check_git_author(vault.root)
        check_formal_tree_clean(vault)
        sources = proposal["target_sources"]
        freshness_sources = [] if is_revert else sources

        def verify_baseline() -> None:
            if execution_guard:
                execution_guard()
            require_fresh(vault, proposal, freshness_sources)

        verify_baseline()
        topic_id = proposal["topic_id"]
        page, relation_path = topic_paths(vault, topic_id)
        index = vault.checked_path(vault.wiki_dir / "_index.md")
        log = vault.checked_path(vault.wiki_dir / "_log.md")
        if is_revert:
            page_bytes, relation_bytes, relation = revert_target(vault, proposal, candidate)
        else:
            citations = verify_candidate_markdown(vault, topic_id, candidate, sources)
            if citations != proposal.get("verified_citations"):
                raise WikiError(ErrorCode.SEAL_MISMATCH, "Verified citation metadata changed after sealing.")
            relation = {
                "contract_version": CONTRACT_VERSION, "topic_id": topic_id, "sources": sources,
                "verified_citations": citations, "proposal_id": proposal_id, "revision": revision,
                "seal_sha256": seal_sha256,
            }
            frontmatter, _ = parse_frontmatter(candidate)
            if effective_topic_privacy(vault, {**relation, "privacy_scope": proposal.get("privacy_scope")}, frontmatter=frontmatter) == "local_only":
                relation["privacy_scope"] = "local_only"
            page_bytes = candidate.encode("utf-8")
            relation_bytes = (json.dumps(relation, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

        replacement = _topic_entry(topic_id, candidate, relation) if page_bytes is not None else None
        previous_log = read_git_blob(vault, proposal["base_commit"], "wiki/_log.md") or b""
        log_contents = _append_log(
            previous_log, topic_id, revision, is_revert=is_revert, auto_published=auto_published,
        )
        index_contents = _render_index(vault, replacement, exclude_topic=topic_id, log=log_contents).encode("utf-8")
        artifacts = {
            page: page_bytes,
            relation_path: relation_bytes,
            index: index_contents,
            log: log_contents,
        }
        # Keep the publication I/O injectable for fault testing.
        receipt = commit_publication(
            vault, proposal_path, proposal, artifacts, verify_baseline=verify_baseline,
            git=run_git, write_json=atomic_write_json, write_bytes=atomic_write_bytes,
        )
        return _publication_receipt(receipt, index_contents, candidate)


def _maybe_auto_publish_sealed(
    vault: Vault,
    sealed: dict[str, Any],
    *,
    execution_guard: Callable[[], None] | None = None,
) -> dict[str, Any]:
    if sealed.get("status") == "no_changes":
        return sealed
    published = publish_proposal(
        vault,
        sealed["proposal_id"],
        sealed["revision"],
        sealed["seal_sha256"],
        auto_published=True,
        execution_guard=execution_guard,
    )
    if published["status"] == "pending":
        return {**sealed, **published}
    return {
        **published,
        "review_md_path": sealed.get("review_md_path"),
        "review_card": {**sealed["review_card"], "status": "published", "actions": []},
        "existing_pending_proposals": sealed.get("existing_pending_proposals", []),
    }


def seal_and_publish(
    vault: Vault,
    run_id: str,
    candidate_path: Path,
    summary_path: Path,
    *,
    model_id: str | None = None,
    execution_guard: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Seal a candidate under an explicit request for local publication."""
    sealed = seal_proposal(vault, run_id, candidate_path, summary_path, model_id=model_id)
    return _maybe_auto_publish_sealed(vault, sealed, execution_guard=execution_guard)


def amend_and_publish(
    vault: Vault,
    proposal_id: str,
    revision: int,
    candidate_path: Path,
    summary_path: Path,
    *,
    model_id: str | None = None,
) -> dict[str, Any]:
    """Verify, seal a replacement revision, and immediately publish when autonomy_mode is autonomous."""
    sealed = amend_proposal(vault, proposal_id, revision, candidate_path, summary_path, model_id=model_id)
    return _maybe_auto_publish_sealed(vault, sealed)
