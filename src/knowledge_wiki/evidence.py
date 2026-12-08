"""Parse candidate Markdown and verify its links and verbatim evidence."""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Iterator
from datetime import date
from difflib import SequenceMatcher
from heapq import nlargest
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .errors import ErrorCode, WikiError
from .vault import Vault, sha256_bytes

_TOPIC_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_REQUIRED_FIELDS = ("title", "summary", "tags")
PAGE_TYPES = ("synthesis", "concept", "entity", "comparison", "overview")
PAGE_STATUSES = ("active", "needs_review", "superseded", "archived")
WIKI_NAVIGATION_PATHS = frozenset({"wiki/_index.md", "wiki/_log.md"})
_OPTIONAL_FIELDS = ("type", "description", "status", "stale_after", "timestamp", "privacy_scope")
_LIST_ITEM = re.compile(r"""\s*("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^,'"]+?)\s*(,|$)""")
_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_CITATION_ID = re.compile(r"\[(S[0-9]+)\]")
_CITATION_ENTRY = re.compile(
    r'^[ \t]*-[ \t]+\[(S[0-9]+)\][ \t]+`([^`]+)`'
    r'(?:[ \t]+\(`([^`]+)`\))?:[ \t]*"(.*?)"'
    r'(?:[ \t]*\(lines [0-9]+(?:-[0-9]+)?\))?(?:[ \t]*\|.*)?[ \t]*$'
)
_LINK_DESTINATION = r'<[^<>\n]*>|(?:\\[^\n]|[^\s()\\]|\([^()\n]*\))*'
_LINK_TITLE = r'(?:"[^"\n]*"|\'[^\'\n]*\'|\([^()\n]*\))'
_LINK = re.compile(
    r'(?P<wiki>\[\[(?P<wiki_target>[^\]\n]*)\]\])'
    r'|\[(?:\\.|[^\[\]\n])*\]\([ \t]*(?:\n[ \t]*)?'
    rf'(?P<md_target>{_LINK_DESTINATION})'
    rf'(?:[ \t]+{_LINK_TITLE})?[ \t]*(?:\n[ \t]*)?\)'
    rf'|^ {{0,3}}\[(?!\^)[^\[\]\n]+\]:[ \t]*(?:\n[ \t]*)?'
    rf'(?P<reference>{_LINK_DESTINATION})(?:[ \t]+{_LINK_TITLE})?[ \t]*$',
    re.MULTILINE,
)
_NON_LINK = re.compile(r'<!--.*?(?:-->|\Z)|(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|\\[\[\]]', re.DOTALL)
_SEGMENT = re.compile(
    r"^\[(SEG-[0-9]{4,})\][ \t]+"
    r"\[([0-9]{2,}:[0-9]{2}:[0-9]{2})[ \t]+-[ \t]+([0-9]{2,}:[0-9]{2}:[0-9]{2})\]"
    r"(?:[ \t]+\[([^\]]+)\])?[ \t]+"
)


def validate_topic_id(topic_id: str) -> str:
    """Accept a lowercase kebab-case formal topic ID."""
    if len(topic_id) > 80 or not _TOPIC_ID.fullmatch(topic_id):
        raise WikiError(ErrorCode.SCOPE_VIOLATION, f"Invalid topic ID: {topic_id!r}")
    return topic_id


def _component(value: str) -> str:
    if not value or value in {".", ".."} or any(c in "/\\" or ord(c) < 32 for c in value):
        raise WikiError(ErrorCode.SCOPE_VIOLATION, f"Invalid path component: {value!r}")
    return value


def source_evidence_path(vault: Vault, source_id: str, version: str) -> Path:
    return vault.checked_path(vault.sources_dir / _component(source_id) / _component(version) / "evidence.md")


def _scalar(value: str) -> str:
    if value.startswith('"'):
        try:
            decoded = json.loads(value)
        except ValueError as exc:
            raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid quoted frontmatter value: {value}") from exc
        return decoded
    if value.startswith("'"):
        if not re.fullmatch(r"'(?:[^']|'')*'", value):
            raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid quoted frontmatter value: {value}")
        return value[1:-1].replace("''", "'")
    return value


def _inline_tags(value: str) -> list[str]:
    if not (value.startswith("[") and value.endswith("]")):
        raise WikiError(ErrorCode.INVALID_INPUT, "Frontmatter tags must be a list.", {"field": "tags"})
    items = []
    remaining = value[1:-1].strip()
    while remaining:
        match = _LIST_ITEM.match(remaining)
        if not match or not match.group(1).strip():
            raise WikiError(ErrorCode.INVALID_INPUT, "Invalid frontmatter tags list.", {"field": "tags"})
        items.append(_scalar(match.group(1).strip()))
        remaining = remaining[match.end():].strip()
    return items


def _optional_scalar(raw: str) -> str:
    match = re.fullmatch(r"""("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^"'].*?)\s+#.*""", raw)
    return _scalar(match[1] if match else raw)


def parse_frontmatter(markdown_text: str) -> tuple[dict[str, Any], str]:
    """Read the supported frontmatter fields and return the Markdown body."""
    lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    end = 0
    if lines[0] == "---":
        end = next((i for i, line in enumerate(lines[1:], 1) if line == "---"), 0)

    fields: dict[str, Any] = {}
    block_tags = False
    for line in lines[1:end]:
        item = re.fullmatch(r"[ \t]*-[ \t]+(.+)", line)
        if block_tags and item:
            fields["tags"].append(_scalar(item[1].strip()))
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        block_tags = False
        key, separator, raw_value = line.partition(":")
        if not separator or key not in (*_REQUIRED_FIELDS, *_OPTIONAL_FIELDS):
            continue
        if key in fields:
            raise WikiError(ErrorCode.INVALID_INPUT, f"Duplicate frontmatter field: {key}")
        value = raw_value.strip()
        if key == "tags":
            fields[key] = _inline_tags(value) if value else []
            block_tags = not value
        elif key in _OPTIONAL_FIELDS:
            fields[key] = _optional_scalar(value)
        else:
            fields[key] = _scalar(value)

    missing = [key for key in _REQUIRED_FIELDS if key not in fields or (key != "tags" and not fields[key].strip())]
    if missing:
        raise WikiError(
            ErrorCode.INVALID_INPUT, "Candidate frontmatter requires title, summary, and tags.",
            {"missing_fields": missing},
        )
    fields.setdefault("type", "synthesis")
    fields.setdefault("status", "active")
    fields.setdefault("description", fields["summary"])
    for key, allowed in (("type", PAGE_TYPES), ("status", PAGE_STATUSES)):
        if fields[key] not in allowed:
            raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid frontmatter {key}: {fields[key]!r}.",
                            {"field": key, "allowed_values": list(allowed)})
    if "privacy_scope" in fields and fields["privacy_scope"] not in ("public", "local_only"):
        raise WikiError(ErrorCode.INVALID_INPUT, "Frontmatter privacy_scope must be 'public' or 'local_only'.")
    if "stale_after" in fields:
        try:
            value = fields["stale_after"]
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                raise ValueError(value)
            date.fromisoformat(value)
        except ValueError as exc:
            raise WikiError(ErrorCode.INVALID_INPUT, "Frontmatter stale_after must be a valid YYYY-MM-DD date.",
                            {"field": "stale_after"}) from exc
    return fields, "\n".join(lines[end + 1:])


def _read_citations(body: str) -> dict[str, tuple[str, str | None, str]]:
    entries = {}
    referenced = set()
    in_sources = False
    found_section = False
    fence = None
    for line in body.split("\n"):
        marker = _FENCE.fullmatch(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            referenced.update(_CITATION_ID.findall(line))
            continue
        if marker:
            fence = marker[1]
            continue
        heading = _HEADING.fullmatch(line)
        if heading and len(heading[1]) <= 2:
            in_sources = heading[1] == "##" and heading[2] in {"Sources", "来源与引文"}
            found_section |= in_sources
        entry = _CITATION_ENTRY.fullmatch(line) if in_sources else None
        if entry:
            citation_id, source_id, version, excerpt = entry.groups()
            if citation_id in entries:
                raise WikiError(ErrorCode.INVALID_INPUT, f"Duplicate citation: [{citation_id}].")
            entries[citation_id] = (source_id, version, excerpt)
        elif in_sources and re.match(r"^[ \t]*-[ \t]+\[S[0-9]+\]", line):
            raise WikiError(ErrorCode.INVALID_INPUT, f"Malformed citation definition: {line}")
        else:
            referenced.update(_CITATION_ID.findall(line))

    undefined = sorted(referenced - entries.keys())
    if undefined:
        raise WikiError(ErrorCode.QUOTE_NOT_FOUND, "Undefined citation references.", {"undefined_citations": undefined})
    if not found_section or not entries:
        raise WikiError(
            ErrorCode.QUOTE_MISSING, "Candidate requires a Sources or 来源与引文 section with verbatim citations.",
        )
    return entries


def markdown_prose_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield Markdown outside fenced code, comments, and inline code with original line numbers."""
    lines = []
    fence = None
    for line in text.splitlines():
        marker = _FENCE.fullmatch(line)
        if fence:
            lines.append(" " * len(line))
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
        elif marker:
            fence = marker[1]
            lines.append(" " * len(line))
        else:
            lines.append(line)
    prose = _NON_LINK.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), "\n".join(lines))
    yield from enumerate(prose.split("\n"), 1)


def _local_path(raw: str, *, wikilink: bool) -> str | None:
    """Normalize a destination relative to wiki/, or return None for an invalid local path."""
    decoded = unquote(raw)
    if not decoded or decoded.startswith("/") or "\\" in decoded or any(ord(c) < 32 for c in decoded):
        return None
    if wikilink and decoded.startswith(("wiki/", "sources/")):
        target = decoded
    else:
        target = f"wiki/{decoded}"
    path = posixpath.normpath(target)
    if wikilink and not path.endswith(".md"):
        path += ".md"
    return path


def local_markdown_links(text: str, topic_id: str) -> Iterator[tuple[int, str, str | None]]:
    """Find local Markdown links and Wikilinks with their line and Vault-relative path."""
    original = "\n".join(text.splitlines())
    prose = "\n".join(line for _, line in markdown_prose_lines(text))
    number, offset = 1, 0
    for link in _LINK.finditer(prose):
        start, end = link.span()
        number += prose.count("\n", offset, start)
        offset = start
        if link["wiki"]:
            raw = link["wiki_target"].split("|", 1)[0].strip()
            target = raw.split("#", 1)[0].strip()
            path = f"wiki/{topic_id}.md" if raw.startswith("#") else _local_path(target, wikilink=True)
        else:
            raw = (link["md_target"] if link["reference"] is None else link["reference"])
            raw = raw.removeprefix("<").removesuffix(">")
            try:
                url = urlsplit(re.sub(r"\\([()])", r"\1", raw))
            except ValueError:
                path = None
            else:
                if url.scheme in {"https", "http", "mailto"} or (not url.scheme and url.netloc):
                    continue
                if url.scheme:
                    path = None
                elif raw.startswith("#"):
                    path = f"wiki/{topic_id}.md"
                else:
                    path = _local_path(url.path, wikilink=False)
        yield number, original[start:end], path


def linked_topic_id(path: str | None) -> str | None:
    if path and path.startswith("wiki/") and path.endswith(".md"):
        topic_id = path[5:-3]
        if len(topic_id) <= 80 and _TOPIC_ID.fullmatch(topic_id):
            return topic_id
    return None


def _check_links(vault: Vault, text: str, topic_id: str, allowed_evidence: set[str]) -> None:
    broken = []
    for _, link, path in local_markdown_links(text, topic_id):
        if path in allowed_evidence:
            continue
        if path == f"wiki/{topic_id}.md":
            continue
        if linked_topic_id(path) or path in WIKI_NAVIGATION_PATHS:
            try:
                if vault.checked_path(vault.root / path).is_file():
                    continue
            except WikiError:
                pass
        broken.append(link)
    if broken:
        raise WikiError(ErrorCode.BROKEN_LINK, "Candidate contains broken or unauthorized local links.",
                        {"broken_links": broken})


def _match_lines(text: str, excerpt: str) -> tuple[int, int] | None:
    start = text.find(excerpt)
    if start != -1:
        end = start + len(excerpt)
    else:
        # Preserve in-line spacing; a whitespace difference is allowed only at a line break.
        parts = re.split(r"(\s+)", excerpt)
        for i, space in enumerate(parts[1::2], 1):
            parts[2 * i - 1] = rf"(?:{re.escape(space)}|[^\S\n]*\n\s*)"
        parts[::2] = map(re.escape, parts[::2])
        match = re.search("".join(parts), text)
        if match is None:
            return None
        start, end = match.span()
    return text.count("\n", 0, start) + 1, text.count("\n", 0, end - 1) + 1


def locate_quote_in_text(text: str, excerpt: str) -> tuple[int, int] | None:
    """Locate a verbatim excerpt in normalized evidence using one-based physical lines."""
    if not excerpt:
        return None
    match = _match_lines(text, excerpt)
    if match is not None:
        return match
    # Segment markers are structural metadata; the speech still occupies the same physical lines.
    speech = "\n".join(_SEGMENT.sub("", line, count=1) for line in text.split("\n"))
    return _match_lines(speech, excerpt) if speech != text else None


def extract_segment_metadata(lines: list[str]) -> dict[str, Any]:
    """Extract transcript metadata from the physical lines covered by a quote."""
    segments = [match for line in lines if (match := _SEGMENT.match(line))]
    if not segments:
        return {}
    result = {
        "segment_ids": list(dict.fromkeys(segment[1] for segment in segments)),
        "timestamp_start": segments[0][2],
        "timestamp_end": segments[-1][3],
    }
    speakers = {segment[4] for segment in segments}
    if len(speakers) == 1 and None not in speakers:
        result["speaker"] = speakers.pop()
    return result


def closest_quote_lines(lines: list[str], excerpt: str) -> list[dict[str, Any]]:
    """Rank up to three nonempty physical lines for a missing excerpt."""
    ranked = nlargest(
        3, ((number, line) for number, line in enumerate(lines, 1) if line.strip()),
        key=lambda item: SequenceMatcher(None, excerpt, item[1], autojunk=False).ratio(),
    )
    return [{"line": number, "preview": line.strip()[:240]} for number, line in ranked]


def verify_candidate_markdown(
    vault: Vault, topic_id: str, markdown_text: str, sources: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return citations with verified evidence hashes and physical line locations."""
    validate_topic_id(topic_id)
    _, body = parse_frontmatter(markdown_text)
    entries = _read_citations(body)
    allowed = {source["source_id"]: source for source in sources}
    evidence = {}
    citations = []
    for citation_id, (source_id, explicit_version, raw_excerpt) in entries.items():
        if source_id not in allowed:
            raise WikiError(ErrorCode.SCOPE_VIOLATION, f"Citation [{citation_id}] uses an unauthorized source: {source_id}")
        source = allowed[source_id]
        version = source["version"]
        if explicit_version is not None and explicit_version != version:
            raise WikiError(
                ErrorCode.STALE_BASELINE, f"Citation [{citation_id}] uses a version outside its snapshot.",
                {"citation_id": citation_id, "source_id": source_id, "expected_version": version,
                 "stale_reasons": [f"citation [{citation_id}] binds {explicit_version} instead of {version}"]},
            )
        if source_id not in evidence:
            path = source_evidence_path(vault, source_id, version)
            try:
                raw = path.read_bytes()
                text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            except (OSError, UnicodeError) as exc:
                raise WikiError(ErrorCode.SOURCE_UNAVAILABLE, f"Cannot read evidence: {path}") from exc
            digest = sha256_bytes(raw)
            if digest != source["sha256"]:
                raise WikiError(ErrorCode.STALE_BASELINE, f"Bound source evidence changed: {source_id}",
                                {"stale_reasons": [f"evidence_sha256 changed: {source_id} ({version})"]})
            evidence[source_id] = (vault.relpath(path), text, text.split("\n"), digest)

        path, text, lines, digest = evidence[source_id]
        excerpt = raw_excerpt.strip()
        location = locate_quote_in_text(text, excerpt) if sum(not char.isspace() for char in excerpt) >= 8 else None
        if location is None:
            raise WikiError(
                ErrorCode.QUOTE_NOT_FOUND, f"Citation [{citation_id}] needs a verbatim excerpt with at least eight non-whitespace characters.",
                {"citation_id": citation_id, "source_id": source_id, "source_path": path, "excerpt": excerpt,
                 "closest_lines": closest_quote_lines(lines, excerpt)},
            )
        line_start, line_end = location
        citations.append({
            "citation_id": citation_id, "source_id": source_id, "version": version,
            "excerpt": excerpt, "line_start": line_start, "line_end": line_end,
            "source_sha256": digest, "evidence_path": path,
            **extract_segment_metadata(lines[line_start - 1:line_end]),
        })

    evidence_paths = (source_evidence_path(vault, source["source_id"], source["version"]) for source in sources)
    allowed_links = {vault.relpath(path) for path in evidence_paths if path.is_file()}
    _check_links(vault, markdown_text, topic_id, allowed_links)
    return citations
