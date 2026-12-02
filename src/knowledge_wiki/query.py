"""Read only committed wiki pages, their index, and published source relations."""

from __future__ import annotations

import json
from typing import Any

from .errors import ErrorCode, WikiError
from .evidence import validate_topic_id, parse_frontmatter
from .publish import INDEX_ENTRY_PREFIX, INDEX_ENTRY_SUFFIX, INDEX_HEADER, _topic_entry
from .vault import Vault, run_git


def _blob(vault: Vault, head: str, path: str) -> str | None:
    result = run_git(vault.root, ["cat-file", "blob", f"{head}:{path}"], check=False)
    return result.stdout if result.returncode == 0 else None


def _relation(vault: Vault, head: str, topic_id: str) -> dict[str, Any]:
    path = f".knowledge-wiki/topics/{topic_id}.json"
    raw = _blob(vault, head, path)
    if raw is None:
        return {}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
    except ValueError as exc:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid published topic relation: {path}") from exc
    return data


def _index_entries(vault: Vault, head: str) -> list[dict[str, Any]] | None:
    index = vault.checked_path(vault.wiki_dir / "_index.md")
    if not index.is_file():
        return None
    text = _blob(vault, head, "wiki/_index.md")
    if not text or not text.startswith(f"{INDEX_HEADER}\n"):
        return None
    entries = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith(INDEX_ENTRY_PREFIX):
            continue
        try:
            if not line.endswith(INDEX_ENTRY_SUFFIX):
                return None
            entry = json.loads(line[len(INDEX_ENTRY_PREFIX):-len(INDEX_ENTRY_SUFFIX)])
            validate_topic_id(entry["topic_id"])
            if (
                not isinstance(entry["title"], str) or not isinstance(entry["summary"], str)
                or not isinstance(entry["tags"], list) or any(not isinstance(tag, str) for tag in entry["tags"])
                or type(entry["source_count"]) is not int
            ):
                return None
        except (KeyError, TypeError, ValueError, WikiError):
            return None
        entries.append(entry)
    if not entries or len({entry["topic_id"] for entry in entries}) != len(entries):
        return None
    return sorted(entries, key=lambda entry: entry["topic_id"])


def _direct_topics(vault: Vault, head: str) -> list[tuple[str, str]]:
    listing = run_git(vault.root, ["ls-tree", "-z", f"{head}:wiki"], check=False)
    topics = []
    for item in listing.stdout.rstrip("\0").split("\0") if listing.stdout else []:
        metadata, filename = item.split("\t", 1)
        if not (metadata.startswith(("100644 blob ", "100755 blob ")) and filename.endswith(".md")):
            continue
        if filename == "_index.md":
            continue
        topic_id = validate_topic_id(filename[:-3])
        text = _blob(vault, head, f"wiki/{filename}")
        if text is not None:
            topics.append((topic_id, text))
    return sorted(topics)


def list_topics(vault: Vault) -> list[dict[str, Any]]:
    """Return published topic summaries in topic ID order."""
    head = vault.git_head()
    indexed = _index_entries(vault, head)
    if indexed is not None:
        return indexed
    return [
        _topic_entry(topic_id, text, _relation(vault, head, topic_id))
        for topic_id, text in _direct_topics(vault, head)
    ]


def show_topic(vault: Vault, topic_id: str) -> dict[str, Any]:
    """Read a topic and its authorized source bindings at the current Git HEAD."""
    validate_topic_id(topic_id)
    head = vault.git_head()
    text = _blob(vault, head, f"wiki/{topic_id}.md")
    if text is None:
        raise WikiError(ErrorCode.SOURCE_NOT_FOUND, f"Published topic '{topic_id}' was not found.")
    frontmatter, body = parse_frontmatter(text)
    relation = _relation(vault, head, topic_id)
    return {
        "topic_id": topic_id, "content": text, "body": body, "frontmatter": frontmatter,
        "sources": relation.get("sources", []), "verified_citations": relation.get("verified_citations", []),
        "git_head": head,
    }


def search_wiki(vault: Vault, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
    """Rank case-insensitive substring matches across published metadata and body text."""
    terms = list(dict.fromkeys(query.casefold().split()))
    if not terms or type(limit) is not int or limit < 1:
        raise WikiError(ErrorCode.INVALID_INPUT, "Search requires a query and a positive limit.")
    head = vault.git_head()
    indexed = _index_entries(vault, head)
    if indexed is None:
        documents = (
            (_topic_entry(topic_id, text, _relation(vault, head, topic_id)), text)
            for topic_id, text in _direct_topics(vault, head)
        )
    else:
        documents = ((entry, _blob(vault, head, f"wiki/{entry['topic_id']}.md")) for entry in indexed)

    hits = []
    for entry, text in documents:
        if text is None:
            continue
        _, body = parse_frontmatter(text)
        fields = [entry[field].casefold() for field in ("topic_id", "title", "summary")]
        tags = [tag.casefold() for tag in entry["tags"]]
        body_fold = body.casefold()
        weights = [
            3 * sum(term in field for field in fields) + 3 * any(term in tag for tag in tags) + (term in body_fold)
            for term in terms
        ]
        coverage = sum(weight > 0 for weight in weights)
        if not coverage:
            continue
        score = coverage * (13 * len(terms) + 1) + sum(weights)
        matches = [
            {"line": number, "preview": line.strip()[:240]}
            for number, line in enumerate(text.split("\n"), 1)
            if any(term in line.casefold() for term in terms)
        ][:3]
        hits.append({**entry, "score": score, "matches": matches})

    hits.sort(key=lambda hit: (-hit["score"], hit["topic_id"]))
    hits = hits[:limit]
    for hit in hits:
        relation = _relation(vault, head, hit["topic_id"])
        hit["evidence_paths"] = [source["evidence_path"] for source in relation.get("sources", [])]
    return hits


def vault_status(vault: Vault) -> dict[str, Any]:
    """Return a read-only overview of captured sources, published topics, and pending proposals."""
    from .proposals import list_proposals

    sources: list[dict[str, Any]] = []
    if vault.source_registry_dir.is_dir():
        for reg_file in sorted(vault.source_registry_dir.glob("*.json")):
            try:
                reg = json.loads(reg_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(reg, dict):
                continue
            sources.append(
                {
                    "source_id": reg.get("source_id"),
                    "kind": reg.get("kind"),
                    "title": reg.get("title"),
                    "current_version": reg.get("current_version"),
                    "status": reg.get("status"),
                }
            )

    topics = list_topics(vault)
    pending_proposals = list_proposals(vault, status="pending")
    from .feeds import list_subscriptions

    subscriptions = list_subscriptions(vault)
    return {
        "vault_path": str(vault.root),
        "git_head": vault.git_head(),
        "sources_count": len(sources),
        "sources": sources,
        "topics_count": len(topics),
        "topics": topics,
        "pending_proposals_count": len(pending_proposals),
        "pending_proposals": pending_proposals,
        "subscriptions_count": len(subscriptions),
        "subscriptions": [
            {
                "sub_id": s.get("sub_id"),
                "kind": s.get("kind"),
                "name": s.get("name"),
                "topic_id": s.get("topic_id"),
                "last_checked_at": s.get("last_checked_at"),
            }
            for s in subscriptions
        ],
    }
