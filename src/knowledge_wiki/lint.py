"""Inspect committed wiki pages and source bindings without writing to the Vault."""

from __future__ import annotations

import re
from typing import Any

from .errors import WikiError
from .evidence import (
    _CITATION_ENTRY,
    WIKI_NAVIGATION_PATHS,
    linked_topic_id,
    local_markdown_links,
    markdown_prose_lines,
    parse_frontmatter,
    source_evidence_path,
)
from .publish import index_budget_exceeded, index_size
from .query import _direct_topics, _relation, _trust_metadata
from .vault import Vault, read_git_blob, run_git, utc_now_iso

_RELATIVE_DATE = re.compile(
    r"昨天|前天|今天|明天|上(?:个)?(?:周|星期|月|季度)|去年|最近|刚才"
    r"|\b(?:yesterday|today|tomorrow|recently|last\s+(?:week|month|quarter|year))\b",
    re.IGNORECASE,
)


def _source_sizes(vault: Vault, relation: dict[str, Any], sizes: dict[str, int | None]) -> dict[str, int | None]:
    bound = {}
    for source in relation.get("sources", []):
        path = source["evidence_path"]
        if path not in sizes:
            try:
                evidence = source_evidence_path(vault, source["source_id"], source["version"])
                sizes[path] = evidence.stat().st_size if evidence.is_file() and vault.relpath(evidence) == path else None
            except (OSError, WikiError):
                sizes[path] = None
        bound[path] = sizes[path]
    return bound


def lint_vault(vault: Vault) -> dict[str, Any]:
    """Report structural and freshness problems from the current committed wiki."""
    head = vault.git_head()
    today = utc_now_iso()[:10]
    pages = dict(_direct_topics(vault, head))
    diagnostics: list[dict[str, Any]] = []
    links: dict[str, dict[str, int]] = {topic_id: {} for topic_id in pages}
    incoming = set()
    source_sizes: dict[str, int | None] = {}
    current_sources: dict[str, dict[str, Any] | None] = {}
    navigation_exists: dict[str, bool] = {}

    def report(code: str, message: str, action: str, *, topic_id: str | None = None, **details: Any) -> None:
        location = {"path": "wiki/_index.md"} if topic_id is None else {
            "path": f"wiki/{topic_id}.md", "topic_id": topic_id,
        }
        diagnostics.append({
            "code": code, "message": message, "repair_hints": {"action": action},
            **location, **details,
        })

    for topic_id, text in pages.items():
        try:
            fields, _ = parse_frontmatter(text)
        except WikiError as exc:
            report("INVALID_FRONTMATTER", exc.message, "Correct the page metadata in a reviewed revision.",
                   topic_id=topic_id)
            fields = {}
        relation = _relation(vault, head, topic_id)
        bound = _source_sizes(vault, relation, source_sizes)
        for number, link, target in local_markdown_links(text, topic_id):
            related = linked_topic_id(target)
            if related in pages:
                if related != topic_id:
                    links[topic_id].setdefault(related, number)
                    incoming.add(related)
                continue
            if target in WIKI_NAVIGATION_PATHS:
                if target not in navigation_exists:
                    navigation_exists[target] = not run_git(
                        vault.root, ["cat-file", "-e", f"{head}:{target}"], check=False,
                    ).returncode
                if navigation_exists[target]:
                    continue
            if bound.get(target) is None:
                report("BROKEN_LINK", "The local target is missing or outside the page's source scope.",
                       "Link to a published topic or a bound source version.", topic_id=topic_id,
                       line=number, link=link, target=target)

        page_bytes = len(text.encode("utf-8", "surrogateescape"))
        if bound and None not in bound.values():
            source_bytes = sum(size for size in bound.values() if size is not None)
            if page_bytes > source_bytes:
                report("PAGE_BLOAT", "The page is larger than its bound evidence in bytes.",
                       "Condense repeated material and retain the cited synthesis.", topic_id=topic_id,
                       page_bytes=page_bytes, source_bytes=source_bytes,
                       ratio=round(page_bytes / source_bytes, 4) if source_bytes else None)

        freshness = _trust_metadata(vault, fields, relation, today, current_sources)
        if freshness["is_stale"]:
            report("STALE_PAGE", "The page is past its stale_after date.",
                   "Recheck the evidence with folio prepare <topic> --dream.", topic_id=topic_id,
                   stale_after=fields["stale_after"])
        if freshness["drifted_sources"]:
            report("SOURCE_DRIFT", "One or more bound sources have changed or are unavailable.",
                   "Inspect the drift with folio prepare <topic> --dream.", topic_id=topic_id,
                   source_ids=freshness["drifted_sources"])

        original_lines = text.splitlines()
        for number, line in markdown_prose_lines(text):
            if not line or _CITATION_ENTRY.fullmatch(original_lines[number - 1]):
                continue
            for phrase in _RELATIVE_DATE.finditer(line):
                report("RELATIVE_DATE", "An undated relative date can become ambiguous.",
                       "Replace the phrase with an absolute date or range supported by the evidence.",
                       topic_id=topic_id, line=number, phrase=phrase[0])

    for topic_id, related_topics in links.items():
        # The generated index and links within a page are not editorial inbound references.
        if topic_id not in incoming:
            report("ORPHAN_PAGE", "No other published topic links to this page.",
                   "Add a link from a related topic or overview in a reviewed revision.", topic_id=topic_id)
        for related, number in related_topics.items():
            if topic_id not in links[related]:
                report("MISSING_BACKLINK", "The linked topic has no return cross-reference.",
                       "Review whether a return link would help readers navigate.", topic_id=topic_id,
                       target=f"wiki/{related}.md", line=number)

    size = index_size(read_git_blob(vault, head, "wiki/_index.md") or b"")
    if index_budget_exceeded(size):
        report("INDEX_BUDGET_EXCEEDED", "The wiki index exceeds 200 lines or 25 KB.",
               "Use an overview page to organize related topics.", **size)

    return {
        "git_head": head, "topic_count": len(pages), "diagnostic_count": len(diagnostics),
        "diagnostics": diagnostics,
    }
