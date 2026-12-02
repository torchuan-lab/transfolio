"""Publish a verified proposal with a narrow Git commit and a recovery journal."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from . import CONTRACT_VERSION
from .errors import ErrorCode, WikiError
from .evidence import parse_frontmatter, verify_candidate_markdown
from .proposals import (
    _read_json, load_proposal, read_sealed_files, require_fresh, require_pending, revert_target, topic_paths,
)
from .transactions import commit_publication, published_transaction, recover_vault_locked
from .vault import (
    Vault, atomic_write_bytes, atomic_write_json, check_formal_tree_clean, check_git_author, run_git,
)

INDEX_HEADER = "# Knowledge Wiki Index"
INDEX_ENTRY_PREFIX = "<!-- knowledge-wiki-topic "
INDEX_ENTRY_SUFFIX = " -->"


def _topic_entry(topic_id: str, markdown: str, relation: dict[str, Any]) -> dict[str, Any]:
    frontmatter, _ = parse_frontmatter(markdown)
    return {"topic_id": topic_id, **frontmatter, "source_count": len(relation.get("sources", []))}


def _render_index(
    vault: Vault, replacement: dict[str, Any] | None = None, *, exclude_topic: str | None = None,
) -> str:
    vault.checked_path(vault.wiki_dir)
    entries = {}
    for page in sorted(vault.wiki_dir.glob("*.md")):
        if page.name == "_index.md" or page.stem == exclude_topic:
            continue
        page, relation = topic_paths(vault, page.stem)
        if page.is_file():
            entries[page.stem] = _topic_entry(
                page.stem, page.read_text(encoding="utf-8"), _read_json(relation) if relation.is_file() else {},
            )
    if replacement:
        entries[replacement["topic_id"]] = replacement

    lines = [INDEX_HEADER, ""]
    for topic_id, entry in sorted(entries.items()):
        title = html.escape(" ".join(entry["title"].split())).replace("|", "&#124;").replace("]", "&#93;")
        summary = " ".join(entry["summary"].split())
        tags = ", ".join(" ".join(tag.split()) for tag in entry["tags"])
        lines.append(f"- [[wiki/{topic_id}|{title}]] — {summary} ({entry['source_count']} sources)")
        if tags:
            lines.append(f"  - Tags: {tags}")
        record = json.dumps(entry, ensure_ascii=False, sort_keys=True)
        record = record.replace("--", r"\u002d\u002d").replace("<", r"\u003c").replace(">", r"\u003e")
        lines.extend([f"  {INDEX_ENTRY_PREFIX}{record}{INDEX_ENTRY_SUFFIX}", ""])
    return "\n".join(lines)


def rebuild_index_md(vault: Vault) -> str:
    """Render the formal index deterministically from wiki pages and topic relations."""
    return _render_index(vault)


def publish_proposal(vault: Vault, proposal_id: str, revision: int, seal_sha256: str) -> dict[str, Any]:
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
            for result in recovery["finalized"]:
                if (result["proposal_id"], result["revision"]) == (proposal_id, revision):
                    return {**result, **proposal}
            return {**published_transaction(vault, proposal), **proposal}

        check_git_author(vault.root)
        check_formal_tree_clean(vault)
        is_revert = proposal.get("operation") == "revert"
        sources = proposal["target_sources"]
        freshness_sources = [] if is_revert else sources

        def verify_baseline() -> None:
            require_fresh(vault, proposal, freshness_sources)

        verify_baseline()
        topic_id = proposal["topic_id"]
        page, relation_path = topic_paths(vault, topic_id)
        index = vault.checked_path(vault.wiki_dir / "_index.md")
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
            page_bytes = candidate.encode("utf-8")
            relation_bytes = (json.dumps(relation, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

        replacement = _topic_entry(topic_id, candidate, relation) if page_bytes is not None else None
        artifacts = {
            page: page_bytes,
            relation_path: relation_bytes,
            index: _render_index(vault, replacement, exclude_topic=topic_id).encode("utf-8"),
        }
        # Keep the publication I/O injectable for fault testing.
        return commit_publication(
            vault, proposal_path, proposal, artifacts, verify_baseline=verify_baseline,
            git=run_git, write_json=atomic_write_json, write_bytes=atomic_write_bytes,
        )
