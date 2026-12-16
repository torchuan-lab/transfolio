"""Deterministic validation of portable library digests against captured evidence."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from . import CONTRACT_VERSION
from .asr import format_timestamp, parse_timestamp
from .errors import ErrorCode, WikiError
from .evidence import _component, _inline_tags, _scalar, source_evidence_path
from .feeds import is_short_clip_duration
from .vault import (
    Vault,
    atomic_write_json,
    extract_glossary_terms,
    normalize_language_tag,
    read_glossary,
    read_link_style,
    read_preferred_language,
    sha256_bytes,
    utc_now_iso,
)

DIGEST_DEPTHS = ("skim", "deep")
TRANSLATION_MODES = ("full", "bilingual")

_WIKILINK_RE = re.compile(r"(?<![!\\])\[\[([^\]|\n]+)(?:\|[^\]\n]+)?\]\]")
_WIKILINK_FULL_RE = re.compile(r"\[\[([^\]]+)\]\]")
_MDLINK_FULL_RE = re.compile(r'(?<![!\\])\[([^\]\n]+)\]\((<[^>\n]+>|[^)\s]+)(?:\s+"[^"]*")?\)')
_EXTERNAL_LINK_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//|#)", re.IGNORECASE)
_SEG_ID_RE = re.compile(r"\bSEG-(\d{1,6})\b")
_SEG_RANGE_RE = re.compile(r"\bSEG-(\d{1,6})\s*[-–~]\s*SEG-(\d{1,6})\b")
_BRACKET_SEG_RE = re.compile(r"\[\s*SEG-\d{1,6}(?:\s*[-–~]\s*SEG-\d{1,6})?\s*\]")
_TS_RANGE_RE = re.compile(r"(\d{2}:\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2}:\d{2})")
_TS_SINGLE_RE = re.compile(r"\b\d{1,2}:\d{2}:\d{2}\b")
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\n(.*?)^---[ \t]*(?:\n|\Z)", re.DOTALL | re.MULTILINE)
_FRONTMATTER_FIELD_RE = re.compile(r"^([a-z_][\w-]*):[ \t]*(.*)$")
_YAML_COMMENT_RE = re.compile(r'''"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[ \t]+\#.*$''')
_OKF_SCALARS = ("type", "title", "description", "resource", "timestamp", "generated", "verified", "status", "depth")
_TRANSLATION_SCALARS = (*_OKF_SCALARS[:-1], "translation_mode", "source_id", "source_version",
                        "source_language", "target_language")
_OKF_MARKERS = {"type", "resource", "sources", "depth", "generated", "verified"}
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", re.DOTALL)
_INLINE_OR_COMMENT_RE = re.compile(_INLINE_CODE_RE.pattern + r"|<!--.*?(?:-->|\Z)", re.DOTALL)
_NON_PROSE_RE = re.compile(
    r"\$\$.*?\$\$|\\\[.*?\\\]|\\\(.*?\\\)|\$(?!\s)[^\n$]+?(?<!\s)\$"
    r"|(?:https?://|www\.)\S+", re.DOTALL,
)
_LINE_ANCHOR = r"L(\d+)(?:[-–]L?(\d+))?"
_LINK_LINE_RE = re.compile(_LINE_ANCHOR, re.IGNORECASE)
_TEXT_LINE_RE = re.compile(r"(?<![\w/])evidence\.md(?:`)?\s*(?:#|:|：)\s*" + _LINE_ANCHOR + r"\b", re.IGNORECASE)
_SKIM_SECTIONS = {
    "summary": r"摘要|速览|概览|\bsummary\b|\boverview\b",
    "navigation": r"导航|目录|章节|\bnavigation\b|\bcontents\b|\boutline\b|\bchapters\b",
}
_OVERVIEW_HEADING_RE = re.compile(
    r"(?:(?:\d+[.、]|[一二三四五六七八九十]+、)\s*)?"
    r"(?:"
    r"节目介绍|单集介绍|视频介绍|播客介绍|节目信息|单集信息|视频信息|"
    r"人物介绍|嘉宾介绍|主讲人介绍|说话人介绍|出场人物|说话人与嘉宾|"
    r"摘要(?:与要点)?|内容摘要|核心摘要|速览|概览|"
    r"内容总结|全文总结|要点总结|主题总结|结构化总结|"
    r"核心\s*takeaways?|核心要点|核心结论|核心洞见|核心启发|核心收获|关键结论|关键要点|关键证据|"
    r"导航|目录|章节导航|内容导航|原始证据|证据来源|参考资料|延伸链接|"
    r"(?:show|episode|program|video)\s+(?:info|overview|introduction|metadata)|"
    r"speakers?|guests?|participants?|speaker\s+profiles?|hosts?\s*(?:&|and)\s*guests?|cast|"
    r"(?:executive\s+|content\s+|structured\s+)?summary|overview|synthesis|"
    r"(?:key\s+)?takeaways?|key\s+(?:insights?|points|evidence)|"
    r"navigation|(?:table of )?contents|source\s+evidence|references"
    r")"
    r"(?:\s*(?:[/｜|：:]\s*.*|[(（][^()（）]{1,40}[)）]))?",
    re.IGNORECASE,
)
_DEEP_SECTIONS = {
    "paper": {
        "5Cs": r"\b5\s*cs\b|\bfive cs\b",
        "method": r"方法|设计|\bmethods?\b|\bmethodology\b|\barchitecture\b",
        "results": r"结果|实验|\bresults?\b|\bevaluation\b|\bexperiments?\b",
        "limitations": r"局限|复现|失效|\blimitations?\b|\bcritique\b|\breimplementation\b",
    },
    "article": {
        "thesis": r"论点|主张|核心结论|\bthesis\b|\btakeaways?\b|\bcore claim\b",
        "argument": r"论证|脉络|\bargument\b|\breasoning\b",
        "details": r"细节|架构|代码|配置|机制|\bdetails\b|\bimplementation\b|\barchitecture\b|\bconfiguration\b",
        "applicability": r"边界|时效|适用|\bapplicability\b|\blimitations?\b|\bboundaries\b|\bscope\b",
    },
}
_CLICHE_RE = re.compile(
    r"值得注意的是|综上所述|总而言之|深刻揭示了|赋能|颠覆性突破|范式转移|全面而深入地探讨|"
    r"在这个背景下|这对未来具有深远意义|\b(?:delve(?:s|d)?|tapestry|game[ -]changer|"
    r"it is worth noting|in conclusion|paradigm shift|in today's fast-paced world)\b", re.IGNORECASE,
)
_COVERAGE_LABEL_RE = re.compile(r"\*{0,2}覆盖(?:段落|范围)?\s*[：:]\*{0,2}")
_MD_PUNCT_WS_RE = re.compile(r"[#*_>`|\-–—｜\[\]()\s]+")
_SEG_SUBBLOCK_START_RE = re.compile(
    r"^\s*(?:[-*+]\s+|>\s+|\d+[.)]\s+)?"
    r"(?:\*{0,2}覆盖(?:段落|范围)?\s*[：:]\*{0,2}\s*)?"
    r"(?:\*{0,2})?\[SEG-\d{1,6}(?:\s*[-–~]\s*SEG-\d{1,6})?\]"
)


def _yaml_value(value: str) -> str:
    # Preserve comment characters within quoted scalars and URI fragments.
    return _YAML_COMMENT_RE.sub(lambda m: "" if m[0].lstrip().startswith("#") else m[0], value).strip()


def _frontmatter_fields(frontmatter: str, artifact: str = "digest") -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}
    active = None
    for line in frontmatter.splitlines():
        match = _FRONTMATTER_FIELD_RE.fullmatch(line)
        if match:
            active = match[1]
            if active in fields:
                raise WikiError(ErrorCode.INVALID_INPUT, f"Duplicate {artifact} frontmatter field: {active}")
            fields[active] = [_yaml_value(match[2])]
        elif active and line.startswith((" ", "\t", "- ")) and line.strip() and not line.lstrip().startswith("#"):
            fields[active].append(_yaml_value(line))
    return fields


def _source_entries(lines: list[str]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for line in lines:
        if line.startswith("- "):
            entries.append({})
            line = line[2:]
        field = _FRONTMATTER_FIELD_RE.fullmatch(line.strip())
        if not entries or not field or field[1] in entries[-1]:
            raise WikiError(ErrorCode.INVALID_INPUT, "Expected a sources list with id, version, and path fields.")
        entries[-1][field[1]] = _scalar(field[2])
    return entries


def _strip_code_blocks(text: str, *, keep_line_numbers: bool = False) -> str:
    lines = []
    fence = ""
    for line in text.splitlines():
        marker = _FENCE_RE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        elif not line.startswith(("    ", "\t")) and "〔来自 Shownotes 补充〕" not in line:
            lines.append(line)
            continue
        if keep_line_numbers:
            lines.append("")
    return _INLINE_OR_COMMENT_RE.sub(
        lambda match: match[0] if match[1] else "\n" * (match[0].count("\n") if keep_line_numbers else 0),
        "\n".join(lines),
    )


def _is_cjk(ch: str) -> bool:
    """Return True if ch is a CJK Unified Ideograph."""
    return ("\u4e00" <= ch <= "\u9fff") or ("\u3400" <= ch <= "\u4dbf")


def _effective_text_stats(text: str) -> tuple[int, int]:
    """Count effective prose characters and CJK ideographs after stripping links, markers, and formatting."""

    def _replace_wikilink(match: re.Match[str]) -> str:
        inner = match.group(1)
        if "|" in inner:
            target, label = inner.split("|", 1)
        else:
            target, label = inner, inner
        target_clean = target.strip().split("#", 1)[0].strip()
        if target_clean.startswith("sources/"):
            return ""
        return label

    cleaned = _WIKILINK_FULL_RE.sub(_replace_wikilink, _INLINE_CODE_RE.sub(" ", text))
    cleaned = _MDLINK_FULL_RE.sub(r"\1", cleaned)
    cleaned = _NON_PROSE_RE.sub(" ", cleaned)
    cleaned = _BRACKET_SEG_RE.sub("", cleaned)
    cleaned = _SEG_RANGE_RE.sub("", cleaned)
    cleaned = _SEG_ID_RE.sub("", cleaned)
    cleaned = _TS_RANGE_RE.sub("", cleaned)
    cleaned = _TS_SINGLE_RE.sub("", cleaned)
    cleaned = _COVERAGE_LABEL_RE.sub("", cleaned)
    cleaned = _MD_PUNCT_WS_RE.sub("", cleaned)

    effective_chars = len(cleaned)
    cjk_chars = sum(1 for ch in cleaned if _is_cjk(ch))
    return effective_chars, cjk_chars


def _ts_to_seconds(ts: str) -> float:
    h, m, s = ts.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def _resolve_vault_link(
    vault: Vault, digest_path: Path, raw_target: str, *, is_wikilink: bool, legacy_markdown: bool = True,
) -> Path | None:
    target = unquote(raw_target.strip().split("#", 1)[0])
    if is_wikilink:
        candidates = [vault.root / target]
        if not target.endswith(".md"):
            candidates.append(vault.root / f"{target}.md")
    else:
        candidates = [digest_path.parent / target]
        if legacy_markdown:
            # Older digests sometimes used Vault-relative Markdown links.
            candidates.append(vault.root / target)

    for cand in candidates:
        try:
            resolved = cand.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved.is_relative_to(vault.root) and resolved.exists():
            return resolved
    return None


def _link_targets(body: str) -> list[tuple[str, bool]]:
    visible = _INLINE_CODE_RE.sub(" ", body)
    wikilinks = [(match[1], True) for match in _WIKILINK_RE.finditer(visible)]
    markdown = [(match[2].strip("<>"), False) for match in _MDLINK_FULL_RE.finditer(visible)]
    return wikilinks + markdown


def _check_frontmatter(
    fields: dict[str, list[str]], kind: str, source_id: str, version: str, expected_path: str,
    *, mode: str | None = None, artifact: str | None = None,
) -> dict[str, Any] | None:
    artifact = artifact or ("digest" if mode is None else "translation")
    scalars = _OKF_SCALARS if mode is None else _TRANSLATION_SCALARS
    expected = {"type": f"{kind}-{artifact}", "source_id": source_id, "source_version": version,
                "translation_mode": mode}
    missing = [field for field in (*scalars, "tags", "sources") if not fields.get(field)]
    invalid: list[str] = []
    for field in scalars:
        values = fields.get(field)
        if not values:
            continue
        try:
            value = _scalar(values[0])
            if (len(values) != 1 or not value.strip() or value.lower() in {"null", "~"}
                    or values[0].startswith(("[", "{"))):
                invalid.append(field)
            elif field in expected and value != expected[field]:
                invalid.append(field)
            elif field == "depth" and value not in DIGEST_DEPTHS:
                invalid.append(field)
            elif field in {"source_language", "target_language"} and not normalize_language_tag(value):
                invalid.append(field)
            elif field == "timestamp":
                datetime.fromisoformat(value)
        except (ValueError, WikiError):
            invalid.append(field)

    if tags := fields.get("tags"):
        try:
            if tags[0]:
                _inline_tags(tags[0])
                if len(tags) > 1:
                    invalid.append("tags")
            elif len(tags) == 1 or any(not tag.startswith("- ") or not _scalar(tag[2:]).strip() for tag in tags[1:]):
                invalid.append("tags")
        except WikiError:
            invalid.append("tags")

    if sources := fields.get("sources"):
        try:
            entries = _source_entries(sources[1:])
            if sources[0] or not entries or any(not all(entry.get(k) for k in ("id", "version", "path")) for entry in entries):
                invalid.append("sources")
            elif not any(e["id"] == source_id and e["version"] == version and e["path"] == expected_path for e in entries):
                invalid.append("sources")
        except WikiError:
            invalid.append("sources")

    if missing or invalid:
        return {
            "error_code": ErrorCode.INVALID_INPUT,
            "message": f"{artifact.capitalize()} has incomplete or invalid OKF frontmatter.",
            "repair_hints": {"missing_fields": missing, "invalid_fields": invalid,
                             "source": {"id": source_id, "version": version, "path": expected_path}},
        }
    return None


def _nonempty_headings(body: str) -> list[str]:
    """Recognize heading hierarchies, including sections whose prose is under subheadings."""
    headings: list[str] = []
    parents: list[tuple[int, str]] = []
    for line in body.splitlines():
        if match := _HEADING_RE.fullmatch(line):
            level = len(match[1])
            while parents and parents[-1][0] >= level:
                parents.pop()
            parents.append((level, match[2]))
        elif _effective_text_stats(line)[0]:
            headings.extend(title for _, title in parents)
    return headings


def _check_sections(body: str, required: dict[str, str]) -> dict[str, Any] | None:
    headings = _nonempty_headings(body)
    missing = [name for name, pattern in required.items()
               if not any(re.search(pattern, heading, re.IGNORECASE) for heading in headings)]
    if missing:
        return {"error_code": ErrorCode.INVALID_INPUT, "message": "Digest needs populated sections.",
                "repair_hints": {"missing_sections": missing}}
    return None


def _extract_covered_segments(digest_text: str, segments: list[dict[str, Any]]) -> set[int]:
    """Identify which source segment IDs are covered via explicit SEG tags or timestamp ranges."""
    covered: set[int] = set()
    valid_ids = {int(s["id"]) for s in segments}

    for start_str, end_str in _SEG_RANGE_RE.findall(digest_text):
        lo, hi = int(start_str), int(end_str)
        covered.update(seg_id for seg_id in valid_ids if lo <= seg_id <= hi)

    for seg_str in _SEG_ID_RE.findall(_SEG_RANGE_RE.sub(" ", digest_text)):
        seg_id = int(seg_str)
        if seg_id in valid_ids:
            covered.add(seg_id)

    # Also recognize HH:MM:SS - HH:MM:SS windows (matching owner editorial convention).
    windows = [(_ts_to_seconds(a), _ts_to_seconds(b)) for a, b in _TS_RANGE_RE.findall(digest_text)]
    if windows:
        for seg in segments:
            seg_start = float(seg.get("start", 0.0))
            seg_end = float(seg.get("end", seg_start))
            seg_mid = (seg_start + seg_end) / 2.0
            for win_start, win_end in windows:
                if win_start - 1.0 <= seg_mid <= win_end + 1.0:
                    covered.add(int(seg["id"]))
                    break
    return covered


def _build_block(
    label: str,
    seg_ids: set[int],
    prose: str,
    seg_by_id: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """Compute span, source length, effective body length, and retention metrics for one block."""
    sorted_ids = sorted(i for i in seg_ids if i in seg_by_id)
    if sorted_ids:
        start_sec = min(float(seg_by_id[i].get("start", 0.0)) for i in sorted_ids)
        end_sec = max(float(seg_by_id[i].get("end", seg_by_id[i].get("start", 0.0))) for i in sorted_ids)
        duration_seconds = max(0.0, end_sec - start_sec)
        source_chars = sum(len(str(seg_by_id[i].get("text", ""))) for i in sorted_ids)
    else:
        start_sec = 0.0
        end_sec = 0.0
        duration_seconds = 0.0
        source_chars = 0

    body_chars, cjk_chars = _effective_text_stats(prose)
    retention_ratio = round(body_chars / source_chars, 4) if source_chars > 0 else 1.0
    resolved_label = label.strip()
    if not resolved_label and sorted_ids:
        resolved_label = (
            f"SEG-{sorted_ids[0]:04d}"
            if len(sorted_ids) == 1
            else f"SEG-{sorted_ids[0]:04d} - SEG-{sorted_ids[-1]:04d}"
        )
    return {
        "label": resolved_label or "unknown",
        "segment_ids": sorted_ids,
        "start_sec": round(start_sec, 1),
        "end_sec": round(end_sec, 1),
        "duration_seconds": round(duration_seconds, 1),
        "source_chars": source_chars,
        "body_chars": body_chars,
        "cjk_chars": cjk_chars,
        "prose": prose,
        "retention_ratio": retention_ratio,
    }


def _split_seg_subblocks(
    lines: list[str],
    segments: list[dict[str, Any]],
    seg_by_id: dict[int, dict[str, Any]],
    *,
    strict_starts: bool,
) -> list[dict[str, Any]]:
    """Split body lines into chronological blocks delimited by SEG markers."""
    chunks: list[list[str]] = []
    current: list[str] | None = None

    for line in lines:
        if strict_starts:
            starts_new = bool(_SEG_SUBBLOCK_START_RE.match(line))
        else:
            starts_new = bool(
                _SEG_SUBBLOCK_START_RE.match(line)
                or _SEG_RANGE_RE.search(line)
                or (current is None and _SEG_ID_RE.search(line))
            )
        if starts_new:
            if current is not None:
                chunks.append(current)
            current = [line]
        elif current is not None:
            current.append(line)

    if current is not None:
        chunks.append(current)

    result: list[dict[str, Any]] = []
    for chunk_lines in chunks:
        chunk_text = "\n".join(chunk_lines)
        seg_ids = _extract_covered_segments(chunk_text, segments)
        result.append(_build_block("", seg_ids, chunk_text, seg_by_id))
    return result


def _extract_chronological_blocks(
    body: str,
    segments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Extract chronological transcript blocks from a digest for fidelity and density checks."""
    seg_by_id = {int(s["id"]): s for s in segments}

    sections: list[tuple[str | None, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []
    overview_level: int | None = None

    for line in body.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            if current_heading is not None or current_lines:
                sections.append((current_heading, current_lines))
            current_heading = m.group(2).strip()
            current_lines = []
            level = len(m[1])
            if overview_level is not None and level <= overview_level:
                overview_level = None
            if overview_level is None and _OVERVIEW_HEADING_RE.fullmatch(current_heading):
                overview_level = level
            if overview_level is not None:
                current_heading = None
        elif overview_level is None:
            current_lines.append(line)
    if current_heading is not None or current_lines:
        sections.append((current_heading, current_lines))

    blocks: list[dict[str, Any]] = []
    for heading, body_lines in sections:
        body_text = "\n".join(body_lines)
        if heading is not None and _TS_RANGE_RE.search(heading):
            ts_windows = [(_ts_to_seconds(a), _ts_to_seconds(b)) for a, b in _TS_RANGE_RE.findall(heading)]
            heading_span = max(b for _, b in ts_windows) - min(a for a, _ in ts_windows)
            section_seg_ids = _extract_covered_segments(f"{heading}\n{body_text}", segments)
            if section_seg_ids:
                sec_start = min(float(seg_by_id[i].get("start", 0.0)) for i in section_seg_ids)
                sec_end = max(float(seg_by_id[i].get("end", seg_by_id[i].get("start", 0.0))) for i in section_seg_ids)
                section_span = max(heading_span, sec_end - sec_start)
                section_source_chars = sum(len(str(seg_by_id[i].get("text", ""))) for i in section_seg_ids)
            else:
                section_span = heading_span
                section_source_chars = 0

            if section_span > 600.0 or section_source_chars > 12000:
                subblocks = _split_seg_subblocks(body_lines, segments, seg_by_id, strict_starts=True)
                if len(subblocks) >= 2:
                    sub_covered: set[int] = set()
                    for sb in subblocks:
                        sub_covered.update(sb["segment_ids"])
                    # Split only when sub-blocks partition the complete timestamp chapter.
                    if sub_covered == section_seg_ids and sum(len(sb["segment_ids"]) for sb in subblocks) == len(sub_covered):
                        blocks.extend(subblocks)
                        continue

            block = _build_block(heading, section_seg_ids, body_text, seg_by_id)
            if heading_span > block["duration_seconds"]:
                block["duration_seconds"] = heading_span
                block["start_sec"] = min(a for a, _ in ts_windows)
                block["end_sec"] = max(b for _, b in ts_windows)
            blocks.append(block)
        else:
            heading_has_seg = bool(heading and (_SEG_RANGE_RE.search(heading) or _SEG_ID_RE.search(heading)))
            body_has_seg = bool(_SEG_RANGE_RE.search(body_text) or _SEG_ID_RE.search(body_text))
            if not heading_has_seg and not body_has_seg:
                continue
            if heading_has_seg and not body_has_seg:
                seg_ids = _extract_covered_segments(heading or "", segments)
                blocks.append(_build_block(heading or "", seg_ids, body_text, seg_by_id))
            elif heading_has_seg and body_has_seg:
                subblocks = _split_seg_subblocks(body_lines, segments, seg_by_id, strict_starts=True)
                if len(subblocks) >= 2:
                    blocks.extend(subblocks)
                else:
                    seg_ids = _extract_covered_segments(f"{heading}\n{body_text}", segments)
                    blocks.append(_build_block(heading or "", seg_ids, body_text, seg_by_id))
            else:
                subblocks = _split_seg_subblocks(body_lines, segments, seg_by_id, strict_starts=False)
                blocks.extend(subblocks)

    return blocks


def _glossary_terms(glossary: dict[str, Any]) -> set[str]:
    return set(extract_glossary_terms(glossary))


def _language_prose(text: str, glossary: dict[str, Any]) -> str:
    text = _INLINE_CODE_RE.sub(" ", text)
    text = _MDLINK_FULL_RE.sub(r"\1", text)
    text = _WIKILINK_FULL_RE.sub(" ", text)
    text = _SEG_ID_RE.sub(" ", _NON_PROSE_RE.sub(" ", text))
    if terms := _glossary_terms(glossary):
        terms_pattern = "|".join(re.escape(term) for term in sorted(terms, key=lambda t: (-len(t), t)))
        text = re.sub(r"(?<![a-z0-9_])(?:" + terms_pattern + r")(?![a-z0-9_])", " ", text, flags=re.IGNORECASE)
    return text


def _language_ratio(text: str, target_language: str, glossary: dict[str, Any]) -> tuple[float, float] | None:
    """Measure the target writing system in prose. Same-script languages are indistinguishable here."""
    language, *subtags = target_language.split("-")
    scripts = {
        "ar": "ARABIC", "bg": "CYRILLIC", "el": "GREEK", "fa": "ARABIC", "he": "HEBREW",
        "hi": "DEVANAGARI", "ja": "HIRAGANA|KATAKANA", "ko": "HANGUL", "ru": "CYRILLIC",
        "th": "THAI", "uk": "CYRILLIC", "ur": "ARABIC", "zh": "CJK",
    }
    explicit = {"Latn": "LATIN", "Cyrl": "CYRILLIC", "Arab": "ARABIC", "Hang": "HANGUL",
                "Hans": "CJK", "Hant": "CJK", "Grek": "GREEK", "Deva": "DEVANAGARI"}
    script = next((explicit[s] for s in subtags if s in explicit), scripts.get(language))
    if script is None:
        if language not in {"af", "ca", "cs", "da", "de", "en", "es", "fi", "fr", "hr", "hu", "id", "it",
                            "ms", "nl", "no", "pl", "pt", "ro", "sk", "sv", "tr", "vi"}:
            return None
        script = "LATIN"

    names = [unicodedata.name(char, "") for char in _language_prose(text, glossary) if char.isalpha()]
    minimum = {"CJK": 0.25, "HIRAGANA|KATAKANA": 0.08, "HANGUL": 0.25}.get(script, 0.60)
    names_for_script = tuple(script.split("|"))
    matching = sum(name.startswith(names_for_script) for name in names)
    return (matching / len(names) if names else 1.0), minimum


def _infer_source_language(
    evidence_text: str,
    metadata: dict[str, Any],
    transcript_data: dict[str, Any] | None,
) -> str:
    """Infer source language from captured metadata, transcript data, or evidence script."""
    for candidate in (
        metadata.get("language"),
        metadata.get("source_language"),
        (transcript_data or {}).get("language"),
    ):
        if isinstance(candidate, str) and candidate.strip() and candidate.strip().lower() not in {"unknown", "auto"}:
            normalized = normalize_language_tag(candidate)
            if normalized:
                return normalized
    body = _FRONTMATTER_RE.sub("", evidence_text, count=1)
    non_ws = [char for char in body if not char.isspace()]
    cjk = sum("\u3400" <= char <= "\u9fff" for char in non_ws)
    return "zh-CN" if non_ws and cjk / len(non_ws) >= 0.2 else "en"


def _validate_transcript(
    body: str,
    digest_total_chars: int,
    t_data: dict[str, Any],
    *,
    depth: str,
    target_language: str | None,
    glossary: dict[str, Any],
    errors: list[dict[str, Any]],
    warnings: list[str],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any]]:
    """Verify chronological coverage and fidelity against transcript segments."""
    missing_segments: list[dict[str, Any]] = []
    non_empty_segments = [s for s in t_data.get("segments", []) if str(s.get("text", "")).strip()]
    all_source_text = "".join(str(s.get("text", "")) for s in non_empty_segments)
    source_non_ws = re.sub(r"\s+", "", all_source_text)
    source_cjk_chars = sum(1 for ch in source_non_ws if _is_cjk(ch))
    source_is_cjk = bool(source_non_ws) and source_cjk_chars / len(source_non_ws) >= 0.20
    inferred_source_language = "zh" if source_is_cjk else "non-cjk"
    source_language = str(t_data.get("language") or inferred_source_language)
    if source_is_cjk and target_language is None:
        source_language = "zh"
    duration_seconds = round(max((float(s.get("end", 0.0)) for s in non_empty_segments), default=0.0), 1)
    source_chars = len(all_source_text)
    metrics = {
        "depth": depth,
        "source_language": source_language,
        "source_is_cjk": source_is_cjk,
        "duration_seconds": duration_seconds,
        "duration_display": format_timestamp(duration_seconds),
        "is_short_clip": is_short_clip_duration(t_data.get("duration_seconds") or duration_seconds),
        "source_chars": source_chars,
        "digest_total_chars": digest_total_chars,
    }
    if depth == "skim":
        digest_body_chars = _effective_text_stats(body)[0]
        metrics.update(digest_body_chars=digest_body_chars,
                       retention_ratio=round(digest_body_chars / source_chars, 4) if source_chars else 1.0)
        return None, missing_segments, metrics

    blocks = [block for block in _extract_chronological_blocks(body, non_empty_segments) if block["segment_ids"]]
    covered_ids = {seg_id for block in blocks if block["body_chars"] for seg_id in block["segment_ids"]}
    for seg in non_empty_segments:
        if int(seg["id"]) not in covered_ids:
            missing_segments.append(
                {
                    "id": int(seg["id"]),
                    "start": format_timestamp(float(seg.get("start", 0.0))),
                    "end": format_timestamp(float(seg.get("end", 0.0))),
                }
            )
    total = len(non_empty_segments)
    covered_count = total - len(missing_segments)
    ratio = (covered_count / total) if total > 0 else 1.0
    coverage = {
        "total_segments": total,
        "covered_segments": covered_count,
        "coverage_ratio": round(ratio, 4),
    }
    if missing_segments:
        errors.append(
            {
                "error_code": ErrorCode.MISSING_SEGMENT,
                "message": f"{len(missing_segments)} of {total} non-empty transcript segment(s) are not mapped in digest.",
                "repair_hints": {
                    "missing_segments": missing_segments[:20],
                    "expected_format": (
                        'Use timestamp headings like "## 00:00:00 - 00:05:00 | Topic" '
                        'or explicit "[SEG-0001]" markers in body blocks.'
                    ),
                },
            }
        )

    digest_body_chars = sum(b["body_chars"] for b in blocks)
    body_cjk_chars = sum(b["cjk_chars"] for b in blocks)
    cjk_ratio = round(body_cjk_chars / digest_body_chars, 4) if digest_body_chars > 0 else 0.0
    retention_ratio = round(digest_body_chars / source_chars, 4) if source_chars > 0 else 1.0
    metrics.update(digest_body_chars=digest_body_chars, retention_ratio=retention_ratio, cjk_ratio=cjk_ratio)

    if source_is_cjk:
        min_global_ratio = 0.25
        warn_global_ratio = 0.35
        min_block_ratio = 0.18
        min_chars_for_global_check = 400
    else:
        min_global_ratio = 0.12
        warn_global_ratio = 0.22
        min_block_ratio = 0.10
        min_chars_for_global_check = 600

    # Legacy manuscripts had an implicit Chinese target for non-Chinese sources.
    if target_language:
        language = _language_ratio("\n".join(block["prose"] for block in blocks), target_language, glossary)
    else:
        language = (cjk_ratio, 0.25) if not source_is_cjk else None
    if language is not None:
        target_ratio, minimum_target_ratio = language
        metrics.update(target_language=target_language or "zh", target_language_ratio=round(target_ratio, 4))
    if language is not None and (target_language or source_chars >= 400) and digest_body_chars > 0 and target_ratio < minimum_target_ratio:
        errors.append(
            {
                "error_code": ErrorCode.UNTRANSLATED_DIGEST,
                "message": (
                    f"Chronological digest prose is below the target writing system floor for {target_language or 'zh'} "
                    f"({target_ratio:.1%} < {minimum_target_ratio:.1%})."
                ),
                "repair_hints": {
                    "cjk_ratio": cjk_ratio,
                    "min_cjk_ratio": 0.25,
                    "target_language": target_language or "zh",
                    "target_language_ratio": round(target_ratio, 4),
                    "min_target_language_ratio": minimum_target_ratio,
                    "digest_body_chars": digest_body_chars,
                    "source_chars": source_chars,
                },
            }
        )

    # 2. Global over-compression check.
    if source_chars >= min_chars_for_global_check and retention_ratio < min_global_ratio:
        min_expected_body_chars = int(source_chars * min_global_ratio)
        errors.append(
            {
                "error_code": ErrorCode.OVER_COMPRESSED,
                "message": (
                    f"Chronological digest body ({digest_body_chars} chars) is over-compressed vs transcript "
                    f"({source_chars} chars, retention {retention_ratio:.1%} < {min_global_ratio:.0%}; "
                    f"expected at least {min_expected_body_chars} effective body chars)."
                ),
                "repair_hints": {
                    "reason": "global_over_compressed",
                    "digest_body_chars": digest_body_chars,
                    "source_chars": source_chars,
                    "retention_ratio": retention_ratio,
                    "min_required_ratio": min_global_ratio,
                    "min_expected_body_chars": min_expected_body_chars,
                },
            }
        )
    elif source_chars >= min_chars_for_global_check and retention_ratio < warn_global_ratio:
        warnings.append(
            f"Chronological digest body ({digest_body_chars} chars vs {source_chars} source chars, "
            f"retention {retention_ratio:.1%}) is compact; verify no arguments, examples, or numbers were omitted."
        )

    # 3. Coarse single-block spanning check.
    coarse_blocks: list[dict[str, Any]] = []
    for blk in blocks:
        if blk["duration_seconds"] > 600.0 or blk["source_chars"] > 12000:
            coarse_blocks.append(
                {
                    "label": blk["label"],
                    "start": format_timestamp(blk["start_sec"]),
                    "end": format_timestamp(blk["end_sec"]),
                    "duration_seconds": blk["duration_seconds"],
                    "source_chars": blk["source_chars"],
                    "body_chars": blk["body_chars"],
                }
            )
    if coarse_blocks:
        errors.append(
            {
                "error_code": ErrorCode.OVER_COMPRESSED,
                "message": (f"{len(coarse_blocks)} chronological block(s) span > 10 minutes or > 12,000 source chars; "
                            "split into finer 3-5 minute sections."),
                "repair_hints": {"reason": "coarse_blocks", "max_block_duration_seconds": 600,
                                 "max_block_source_chars": 12000, "coarse_blocks": coarse_blocks[:20]},
            }
        )

    # 4. Local per-block density check.
    under_detailed_blocks: list[dict[str, Any]] = []
    for blk in blocks:
        if blk["source_chars"] >= 1000 and blk["retention_ratio"] < min_block_ratio:
            under_detailed_blocks.append(
                {
                    "label": blk["label"],
                    "start": format_timestamp(blk["start_sec"]),
                    "end": format_timestamp(blk["end_sec"]),
                    "source_chars": blk["source_chars"],
                    "body_chars": blk["body_chars"],
                    "min_expected_body_chars": int(blk["source_chars"] * min_block_ratio),
                    "retention_ratio": blk["retention_ratio"],
                }
            )
    if under_detailed_blocks:
        errors.append(
            {
                "error_code": ErrorCode.OVER_COMPRESSED,
                "message": (
                    f"{len(under_detailed_blocks)} chronological block(s) fall below the local density floor "
                    f"({min_block_ratio:.0%}); expand these under-detailed sections."
                ),
                "repair_hints": {
                    "reason": "under_detailed_blocks",
                    "min_block_ratio": min_block_ratio,
                    "under_detailed_blocks": under_detailed_blocks[:20],
                },
            }
        )

    metrics.update(
        min_required_ratio=min_global_ratio,
        block_count=len(blocks),
        max_block_duration_seconds=round(max((b["duration_seconds"] for b in blocks), default=0.0), 1),
        max_block_source_chars=max((b["source_chars"] for b in blocks), default=0),
        coarse_blocks=coarse_blocks[:20],
        under_detailed_blocks=under_detailed_blocks[:20],
    )
    return coverage, missing_segments, metrics


def _validate_line_anchors(
    body: str,
    linked_fragments: list[str],
    evidence_lines: int,
    errors: list[dict[str, Any]],
) -> int:
    anchors = _TEXT_LINE_RE.findall(body)
    for fragment in linked_fragments:
        if match := _LINK_LINE_RE.fullmatch(fragment):
            anchors.append(match.groups(default=""))
    invalid = [(a, b) for a, b in anchors if not 1 <= int(a) <= int(b or a) <= evidence_lines]
    if not anchors or invalid:
        errors.append({
            "error_code": ErrorCode.INVALID_INPUT,
            "message": "Include verifiable physical line anchors to evidence.md.",
            "repair_hints": {"expected_anchor": "evidence.md#L12-L18", "evidence_lines": evidence_lines,
                             "invalid_anchors": [f"L{a}-L{b}" if b else f"L{a}" for a, b in invalid]},
        })
    return len(anchors) - len(invalid)


def _validate_document(
    body: str, evidence_text: str, kind: str, depth: str, modern: bool,
    linked_fragments: list[str], errors: list[dict[str, Any]],
) -> dict[str, Any]:
    source_body = _FRONTMATTER_RE.sub("", evidence_text, count=1)
    source_chars = _effective_text_stats(_strip_code_blocks(source_body))[0]
    manuscript = "\n".join(line for line in body.splitlines() if not _HEADING_RE.match(line))
    digest_chars = _effective_text_stats(manuscript)[0]
    metrics = {
        "depth": depth, "source_chars": source_chars, "digest_body_chars": digest_chars,
        "retention_ratio": round(digest_chars / source_chars, 4) if source_chars else 1.0,
    }
    if modern and depth == "deep" and kind in _DEEP_SECTIONS:
        if issue := _check_sections(body, _DEEP_SECTIONS[kind]):
            errors.append(issue)
        floor = min((source_chars + 1) // 2, 400, max(70, (source_chars + 9) // 10))
        metrics["min_expected_body_chars"] = floor
        if digest_chars < floor:
            errors.append({
                "error_code": ErrorCode.OVER_COMPRESSED,
                "message": f"Effective {kind} digest prose is too short ({digest_chars} < {floor} characters).",
                "repair_hints": {"reason": "document_density", "min_expected_body_chars": floor,
                                 "digest_body_chars": digest_chars, "source_chars": source_chars},
            })
        metrics["line_anchor_count"] = _validate_line_anchors(
            body, linked_fragments, len(evidence_text.splitlines()), errors,
        )
    return metrics


def _digest_kind(source_dir: Path, registry: dict[str, Any], transcript_path: Path) -> str:
    metadata_path = source_dir / "metadata.json"
    if metadata_path.is_file():
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if metadata.get("kind") in ("paper", "article", "transcript"):
            return metadata["kind"]
    return registry.get("kind") or ("transcript" if transcript_path.is_file() else "article")


def _ready_evidence(vault: Vault, source_id: str, version: str | None) -> tuple[dict[str, Any], str, Path]:
    reg_path = vault.checked_path(vault.source_registry_dir / f"{_component(source_id)}.json")
    if not reg_path.is_file():
        raise WikiError(ErrorCode.SOURCE_NOT_FOUND, f"Source '{source_id}' is not registered in vault.",
                        repair_hints={"source_id": source_id})
    registry = json.loads(reg_path.read_text(encoding="utf-8"))
    resolved_version = version or registry.get("current_version")
    if not resolved_version:
        raise WikiError(ErrorCode.SOURCE_NOT_FOUND, f"Source '{source_id}' has no ready version.",
                        repair_hints={"source_id": source_id, "status": registry.get("status")})
    evidence_path = source_evidence_path(vault, source_id, resolved_version)
    if not evidence_path.is_file():
        raise WikiError(ErrorCode.SOURCE_UNAVAILABLE, f"Source evidence file missing: {evidence_path}",
                        repair_hints={"source_id": source_id, "version": resolved_version})
    return registry, resolved_version, evidence_path


def validate_digest(
    vault: Vault,
    source_id: str,
    digest_path: Path,
    *,
    version: str | None = None,
    depth: str | None = None,
    validation_filename: str | None = None,
    canonical_digest_relpath: str | None = None,
    write_report: bool = True,
) -> dict[str, Any]:
    """Validate a reading manuscript and write its report next to it under library/."""
    if depth is not None and depth not in DIGEST_DEPTHS:
        raise WikiError(ErrorCode.INVALID_INPUT, "Digest depth must be skim or deep.",
                        repair_hints={"allowed_depths": list(DIGEST_DEPTHS)})

    registry, resolved_version, evidence_path = _ready_evidence(vault, source_id, version)
    source_dir = evidence_path.parent
    evidence_rel = vault.relpath(evidence_path)

    abs_digest = digest_path if digest_path.is_absolute() else vault.root / digest_path
    abs_digest = vault.checked_path(abs_digest)
    digest_rel = vault.relpath(abs_digest)
    validation_filename = validation_filename or ("skim_validation.json" if abs_digest.name == "skim.md" else "validation.json")
    validation_path = vault.checked_path(abs_digest.parent / validation_filename)
    if not abs_digest.is_relative_to(vault.library_dir) or abs_digest == validation_path:
        raise WikiError(ErrorCode.SCOPE_VIOLATION, "Digest files must be under library/ and separate from validation.json.",
                        repair_hints={"digest_path": digest_rel})
    if not abs_digest.is_file():
        raise WikiError(ErrorCode.INVALID_INPUT, f"Digest file not found: {digest_rel}",
                        repair_hints={"digest_path": digest_rel})

    digest_bytes = abs_digest.read_bytes()
    evidence_bytes = evidence_path.read_bytes()
    digest_text = digest_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    evidence_text = evidence_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    frontmatter = _FRONTMATTER_RE.match(digest_text)
    body = _strip_code_blocks(digest_text[frontmatter.end():] if frontmatter else digest_text)
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []
    fields = _frontmatter_fields(frontmatter[1]) if frontmatter else {}
    try:
        declared_depth = _scalar(fields["depth"][0]) if "depth" in fields else None
    except WikiError:
        declared_depth = None
    resolved_depth = depth or (declared_depth if declared_depth in DIGEST_DEPTHS else "deep")
    modern = bool(_OKF_MARKERS.intersection(fields)) or depth is not None
    if frontmatter is None and digest_text.startswith("---\n"):
        first_paragraph = digest_text.partition("\n\n")[0]
        modern = modern or any(match[1] in _OKF_MARKERS for line in first_paragraph.splitlines()[1:]
                               if (match := _FRONTMATTER_FIELD_RE.fullmatch(line)))
    transcript_path = vault.checked_path(source_dir / "transcript.json")
    kind = _digest_kind(source_dir, registry, transcript_path)
    expected_path = Path(os.path.relpath(evidence_path, abs_digest.parent)).as_posix()
    markdown_path = quote(expected_path, safe="/")
    links_checked = 0
    broken_links: list[str] = []
    evidence_links: list[str] = []
    for target, is_wikilink in _link_targets(body):
        target = target.strip()
        if _EXTERNAL_LINK_RE.match(target):
            continue
        links_checked += 1
        resolved = _resolve_vault_link(vault, abs_digest, target, is_wikilink=is_wikilink)
        if resolved is None:
            broken_links.append(f"[[{target.partition('#')[0]}]]" if is_wikilink else target)
        elif resolved == evidence_path:
            evidence_links.append(target.partition("#")[2])

    if not evidence_links:
        wikilink = f"[[{evidence_rel.removesuffix('.md')}|原始证据]]"
        expected_link = wikilink if read_link_style(vault) == "obsidian_wikilink" else f"[原始证据]({markdown_path})"
        errors.append({
            "error_code": ErrorCode.BROKEN_LINK,
            "message": f"Digest does not contain a clickable link back to {evidence_rel}.",
            "repair_hints": {"expected_link": expected_link, "expected_wikilink": wikilink},
        })
    if broken_links:
        errors.append({
            "error_code": ErrorCode.BROKEN_LINK, "message": f"Digest contains {len(broken_links)} broken local link(s).",
            "repair_hints": {"broken_links": broken_links},
        })

    if modern:
        if issue := _check_frontmatter(fields, kind, source_id, resolved_version, expected_path):
            errors.append(issue)
    if resolved_depth == "skim":
        if issue := _check_sections(body, _SKIM_SECTIONS):
            errors.append(issue)
    clean_prose = _NON_PROSE_RE.sub(" ", _INLINE_CODE_RE.sub(" ", body))
    clean_prose = re.sub(r'(?m)^\s*>[^\n]*|“[^”\n]*”|"[^"\n]*"', " ", clean_prose)
    cliches = _CLICHE_RE.findall(clean_prose)
    if len(cliches) >= 3 and len(cliches) * 300 >= len(clean_prose):
        warnings.append(f"UNSLOP_WARNING: {len(cliches)} stock phrases in the digest; replace them with concrete details.")

    coverage = None
    missing_segments: list[dict[str, Any]] = []
    if kind == "transcript" and transcript_path.is_file():
        t_data = json.loads(transcript_path.read_text(encoding="utf-8"))
        coverage, missing_segments, metrics = _validate_transcript(
            body, len(digest_text.strip()), t_data, depth=resolved_depth,
            target_language=read_preferred_language(vault)[0] if modern else None,
            glossary=read_glossary(vault) if modern else {}, errors=errors, warnings=warnings,
        )
    else:
        if kind == "transcript" and modern and resolved_depth == "deep":
            errors.append({"error_code": ErrorCode.SOURCE_UNAVAILABLE, "message": "Transcript segment data is missing.",
                           "repair_hints": {"expected_path": vault.relpath(transcript_path)}})
        metrics = _validate_document(body, evidence_text, kind, resolved_depth, modern, evidence_links, errors)
    metrics["coverage_ratio"] = coverage["coverage_ratio"] if coverage else None

    report: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "validated_at": utc_now_iso(),
        "valid": not errors,
        "source_id": source_id,
        "version": resolved_version,
        "evidence_path": evidence_rel,
        "evidence_sha256": sha256_bytes(evidence_bytes),
        "digest_path": canonical_digest_relpath or digest_rel,
        "digest_sha256": sha256_bytes(digest_bytes),
        "links_checked": links_checked,
        "links_to_evidence": bool(evidence_links),
        "broken_links": broken_links,
        "coverage": coverage,
        "missing_segments": missing_segments,
        "quality_metrics": metrics,
        "errors": errors,
        "warnings": warnings,
    }
    # The headless runner's private staging Vault has neither Git nor a lock and cannot confer local ownership.
    if (write_report and kind == "transcript" and abs_digest.name == "digest.md"
            and (vault.lock_path.exists() or (vault.root / ".git").exists())):
        with vault.write_lock():
            if abs_digest.read_bytes() != digest_bytes or evidence_path.read_bytes() != evidence_bytes:
                raise WikiError(ErrorCode.STALE_BASELINE, "Digest or evidence changed during validation.")
            _carry_generation_receipt(validation_path, vault.relpath(validation_path), report, "digest")
            atomic_write_json(validation_path, report)
    elif write_report:
        atomic_write_json(validation_path, report)
    report["validation_path"] = vault.relpath(validation_path)
    return report


def _carry_generation_receipt(path: Path, relative_path: str, report: dict[str, Any], artifact: str) -> None:
    # Only a generator persists validation_path. An independent validator can preserve that ownership.
    try:
        previous = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError, UnicodeDecodeError):
        return
    identity = ("source_id", "version", "evidence_path", "evidence_sha256", f"{artifact}_path", f"{artifact}_sha256")
    if (not isinstance(previous, dict) or previous.get("validation_path") != relative_path
            or any(previous.get(key) != report[key] for key in identity)):
        return
    if artifact == "polish" and (
        previous.get("mode") != report["mode"] or not isinstance(previous.get("quality_metrics"), dict)
        or previous["quality_metrics"].get("target_language") != report["quality_metrics"].get("target_language")
    ):
        return
    report["validation_path"] = relative_path
    if "generation_method" in previous:
        report["generation_method"] = previous["generation_method"]


_ORIGINAL_LABEL_RE = re.compile(
    r"^ {0,3}(?:#{1,6}\s+)?\*{0,2}(?:original(?: (?:text|source))?|source(?: text)?|原文)"
    r"\*{0,2}[ \t]*(?:[:：]\*{0,2}[ \t]*(.*))?$", re.IGNORECASE,
)
_TRANSLATED_LABEL_RE = re.compile(
    r"^ {0,3}(?:#{1,6}\s+)?\*{0,2}(?:translation|translated text|译文)"
    r"\*{0,2}[ \t]*(?:[:：]\*{0,2}[ \t]*(.*))?$", re.IGNORECASE,
)
_BLOCKQUOTE_RE = re.compile(r"^ {0,3}>")
_MEDIA_TIME = r"\d{2,}:[0-5]\d:[0-5]\d(?:[.,]\d{1,3})?"
_MEDIA_ANCHOR_RE = re.compile(
    r"^ {0,3}(?:#{1,6}\s+)?(?:[*-]\s+)?(?P<opening>[`\[])?"
    rf"(?P<start>{_MEDIA_TIME})(?:[ \t]*(?:-->|[-–—])[ \t]*(?P<end>{_MEDIA_TIME}))?",
)
_POLISH_SEG_ID_RE = re.compile(r"^\[SEG-(\d+)\] ")
_POLISH_WINDOW_RE = re.compile(
    rf"^\[SEG-(\d+)[–-]SEG-(\d+)\] \(({_MEDIA_TIME}) - ({_MEDIA_TIME})\)$", re.MULTILINE
)
_POLISH_PASSAGE_RE = re.compile(
    rf"(?<!\S)(?:\[SEG-(\d+)\][ \t]+)?(\[{_MEDIA_TIME}-{_MEDIA_TIME}\])"
)


def _translation_field(fields: dict[str, list[str]], name: str) -> str:
    try:
        values = fields.get(name, [])
        return _scalar(values[0]) if len(values) == 1 else ""
    except WikiError:
        return ""


def _translation_links(
    vault: Vault, manuscript: Path, evidence: Path, body: str, errors: list[dict[str, Any]],
) -> tuple[int, set[tuple[str, bool]], list[str]]:
    checked = 0
    evidence_targets: set[tuple[str, bool]] = set()
    broken = []
    for target, is_wikilink in _link_targets(body):
        target = target.strip()
        if _EXTERNAL_LINK_RE.match(target):
            continue
        checked += 1
        relative = not Path(unquote(target.partition("#")[0])).is_absolute()
        resolved = _resolve_vault_link(vault, manuscript, target, is_wikilink=is_wikilink, legacy_markdown=False)
        if resolved is None or not relative:
            broken.append(target)
        elif resolved == evidence:
            evidence_targets.add((target, is_wikilink))
    if not any("#" not in target for target, _ in evidence_targets):
        expected = quote(Path(os.path.relpath(evidence, manuscript.parent)).as_posix(), safe="/")
        wikilink = f"[[{vault.relpath(evidence).removesuffix('.md')}|原始证据]]"
        errors.append({
            "error_code": ErrorCode.BROKEN_LINK,
            "message": "Translation needs a clickable, fragment-free link to the pinned evidence.",
            "repair_hints": {"expected_link": f"[原始证据]({expected})", "expected_wikilink": wikilink},
        })
    if broken:
        errors.append({"error_code": ErrorCode.BROKEN_LINK, "message": "Translation contains broken local links.",
                       "repair_hints": {"broken_links": broken}})
    return checked, evidence_targets, broken


def _bilingual_target_body(
    body: str, evidence_targets: set[tuple[str, bool]], *,
    polish: bool = False, allow_symbol_cues: bool = False,
) -> tuple[str, int, int]:
    lines = []
    pending: list[str] = []
    paired = 0
    unpaired = 0
    previous_target = False
    in_original = False
    has_original = False
    fence_char: str | None = None
    fence_len = 0
    for line in body.splitlines():
        if fence_char is not None:
            closing = re.match(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", line)
            if closing:
                fence_char = None
                fence_len = 0
                if pending and not previous_target:
                    unpaired += 1
                    lines.extend(pending)
                    pending.clear()
                lines.append(line)
                continue
            if line.strip():
                previous_target = True
                if pending:
                    if any(text.strip(" >\t") for text in pending):
                        paired += 1
                    else:
                        unpaired += 1
                        lines.extend(pending)
                    pending.clear()
            lines.append(line)
            continue
        if not in_original and not _BLOCKQUOTE_RE.match(line) and not _ORIGINAL_LABEL_RE.fullmatch(line):
            fence = re.match(r"^ {0,3}(`{3,})[^`]*$", line) or re.match(r"^ {0,3}(~{3,}).*$", line)
            if fence:
                fence_char = fence[1][0]
                fence_len = len(fence[1])
                lines.append(line)
                continue
        translated = _TRANSLATED_LABEL_RE.fullmatch(line)
        polish_target_start = bool(
            polish and (_SEG_SUBBLOCK_START_RE.match(line) or _MEDIA_ANCHOR_RE.match(line))
        )
        boundary = (not translated and (_HEADING_RE.match(line) or _SEG_SUBBLOCK_START_RE.match(line)
                                        or _MEDIA_ANCHOR_RE.match(line)
                                        or _translation_line_anchors(line, evidence_targets)))
        if original := _ORIGINAL_LABEL_RE.fullmatch(line):
            in_original = True
            has_original = bool(original[1])
            pending.append(original[1] or "")
        elif _BLOCKQUOTE_RE.match(line):
            pending.append(line)
        elif in_original and not translated and not boundary and (line.strip() or not has_original):
            has_original = has_original or bool(line.strip())
            pending.append(line)
        else:
            in_original = False
            line = (translated[1] or "") if translated else line
            if not line.strip():
                if not pending:
                    lines.append(line)
                continue
            target_prose = _translation_prose(line, evidence_targets)
            has_target = bool(
                _effective_text_stats(target_prose)[0]
                or (allow_symbol_cues and polish_target_start and target_prose.strip())
            )
            if pending:
                if any(text.strip(" >\t") for text in pending) and (
                    previous_target or (not boundary and has_target) or (polish_target_start and has_target)
                ):
                    paired += 1
                else:
                    unpaired += 1
                    lines.extend(pending)
                pending.clear()
            lines.append(line)
            previous_target = has_target
    if pending:
        if previous_target and any(text.strip(" >\t") for text in pending):
            paired += 1
        else:
            unpaired += 1
            lines.extend(pending)
    return "\n".join(lines), paired, unpaired


def _translation_prose(line: str, evidence_targets: set[tuple[str, bool]]) -> str:
    if _HEADING_RE.match(line):
        return ""
    timestamp_line = line
    if segment := _SEG_SUBBLOCK_START_RE.match(line):
        timestamp_line = line[segment.end():].lstrip(" \t*:：")
    if locator := _MEDIA_ANCHOR_RE.match(timestamp_line):
        closing = {"`": "`", "[": "]"}.get(locator["opening"], "")
        line = timestamp_line[locator.end():].removeprefix(closing).lstrip(" \t:：")
    line = _INLINE_CODE_RE.sub(" ", line)
    line = _MDLINK_FULL_RE.sub(
        lambda m: "" if (m[2].strip("<>").strip(), False) in evidence_targets else m[0], line,
    )
    line = _WIKILINK_RE.sub(lambda m: "" if (m[1].strip(), True) in evidence_targets else m[0], line)
    return _TEXT_LINE_RE.sub("", line)


def _translation_blocks(body, locate, evidence_targets):
    """Pair each locator with its translated text until the next locator."""
    anchors = []
    lines = []
    for line in body.splitlines():
        found = locate(line)
        if found:
            if anchors or lines:
                yield anchors, "\n".join(lines)
            anchors = found
            lines = []
        lines.append(_translation_prose(line, evidence_targets))
    if anchors or lines:
        yield anchors, "\n".join(lines)


def _polish_recorded_times(segment: dict[str, Any]) -> tuple[str, str]:
    return format_timestamp(float(segment["start"])), format_timestamp(float(segment["end"]))


def _polish_segment_prefix(
    segment: dict[str, Any], times: tuple[str, str], *, evidence: bool = False,
) -> str:
    start, end = times
    separator = " - " if evidence else "-"
    speaker = f" [{segment['speaker']}]" if segment.get("speaker") else ""
    return f"[SEG-{int(segment['id']):04d}] [{start}{separator}{end}]{speaker}"


def _polish_evidence_times(
    evidence: str, segments: list[dict[str, Any]],
) -> dict[int, tuple[str, str]]:
    """Use the pinned display times, allowing only transcript.json's millisecond quantization."""
    source_lines = [line for line in evidence.splitlines() if _POLISH_SEG_ID_RE.match(line)]
    times = {}
    if len(source_lines) == len(segments):
        for line, seg in zip(source_lines, segments, strict=True):
            match = re.match(rf"^\[SEG-\d+\] \[({_MEDIA_TIME}) - ({_MEDIA_TIME})\] ", line)
            if not match:
                break
            pair = match[1], match[2]
            original = " ".join(seg["text"].split())
            if line != f"{_polish_segment_prefix(seg, pair, evidence=True)} {original}":
                break
            # Evidence was rendered before start/end were rounded to milliseconds.
            if any(
                stamp not in {format_timestamp(float(seg[key]) + offset) for offset in (-0.0005, 0, 0.0005)}
                for key, stamp in zip(("start", "end"), pair, strict=True)
            ):
                break
            times[int(seg["id"])] = pair
    if len(times) != len(segments) or len(source_lines) != len(segments):
        raise WikiError(ErrorCode.STALE_BASELINE, "Transcript segments no longer match the pinned evidence.")
    return times


def _record_polish_prose(
    seen: dict[str, tuple[int, str]], segment: dict[str, Any], prose: str,
) -> int | None:
    # Short acknowledgements can legitimately share a translation.
    if sum(ch.isalnum() for ch in prose) < 80:
        return None
    body = " ".join(prose.split())
    original = " ".join(segment["text"].split())
    previous = seen.setdefault(body, (int(segment["id"]), original))
    return previous[0] if previous[1] != original else None


def _polish_transcript_blocks(
    body: str, evidence: str, segments: list[dict[str, Any]], mode: str,
    evidence_targets: set[tuple[str, bool]], errors: list[dict[str, Any]],
) -> list[tuple[list[int], str]]:
    """Bind each target and optional original quote to the same pinned segment."""
    by_id = {int(seg["id"]): seg for seg in segments}
    try:
        times = _polish_evidence_times(evidence, segments)
    except WikiError as exc:
        errors.append({"error_code": exc.error_code, "message": exc.message})
        return []
    if _POLISH_WINDOW_RE.search(body):
        body = _expand_polish_windows(body, segments, times, mode, errors)
    blocks: list[tuple[list[int], str]] = []
    seen: dict[str, tuple[int, str]] = {}
    quotes: list[str] = []
    for line in body.splitlines():
        line = line.strip()
        if not line or not _translation_prose(line, evidence_targets).strip():
            continue
        if mode == "bilingual" and line.startswith(">"):
            quotes.append(line[1:].strip())
            continue
        match = _POLISH_SEG_ID_RE.match(line)
        seg_id = int(match[1]) if match else None
        seg = by_id.get(seg_id) if seg_id is not None else None
        prefix = _polish_segment_prefix(seg, times[seg_id]) if seg is not None else ""
        if seg is None or not line.startswith(prefix + " "):
            errors.append({"error_code": ErrorCode.INVALID_INPUT,
                           "message": "Expected the exact SEG, time range and speaker from the pinned segment.",
                           "repair_hints": {"segment_id": seg_id}})
            quotes.clear()
            continue
        original = " ".join(seg["text"].split())
        if mode == "bilingual" and quotes != [f"{prefix} {original}"]:
            errors.append({"error_code": ErrorCode.INVALID_INPUT, "message": "Bilingual original differs from its pinned segment.",
                           "repair_hints": {"segment_id": seg_id}})
        quotes.clear()
        prose = line[len(prefix):].strip()
        if not any(ch.isalnum() for ch in original):
            if prose != original:
                errors.append({"error_code": ErrorCode.INVALID_INPUT,
                               "message": "Expected the exact original text for a non-speech segment.",
                               "repair_hints": {"segment_id": seg_id}})
                prose = ""
        elif not any(ch.isalnum() for ch in prose):
            prose = ""
        if (other := _record_polish_prose(seen, seg, prose)) is not None:
            errors.append({"error_code": ErrorCode.INVALID_INPUT,
                           "message": "Different source segments have identical long polished prose.",
                           "repair_hints": {"segment_ids": [other, seg_id]}})
        blocks.append(([seg_id], prose))
    if quotes or [ids[0] for ids, _ in blocks] != list(by_id):
        errors.append({"error_code": ErrorCode.INVALID_INPUT,
                       "message": "Expected one polished passage per source segment, in source order."})
    return blocks


def _expand_polish_windows(
    body: str, segments: list[dict[str, Any]], times: dict[int, tuple[str, str]],
    mode: str, errors: list[dict[str, Any]],
) -> str:
    """Read older multi-SEG windows as individual, timestamp-bound passages."""
    headers = list(_POLISH_WINDOW_RE.finditer(body))
    lines = [body[:headers[0].start()]]
    positions = {int(seg["id"]): i for i, seg in enumerate(segments)}
    for index, header in enumerate(headers):
        start = positions.get(int(header[1]))
        end = positions.get(int(header[2]))
        if (start is None or end is None or start > end
                or header[3] not in {times[int(header[1])][0], _polish_recorded_times(segments[start])[0]}
                or header[4] not in {times[int(header[2])][1], _polish_recorded_times(segments[end])[1]}):
            errors.append({"error_code": ErrorCode.INVALID_INPUT, "message": "Invalid polish window range."})
            continue
        window_end = headers[index + 1].start() if index + 1 < len(headers) else len(body)
        content = body[header.end():window_end].strip()
        quotes = []
        while content.startswith(">"):
            quote, _, content = content.partition("\n")
            quotes.append(quote.strip())
            content = content.lstrip()
        window = segments[start:end + 1]
        originals: dict[int, str] = {}
        if mode == "bilingual":
            offset = 0
            for seg in window:
                sid = int(seg["id"])
                source = seg["text"].strip()
                original = " ".join(source.split())
                for pair in dict.fromkeys((times[sid], _polish_recorded_times(seg))):
                    prefix = _polish_segment_prefix(seg, pair)
                    one_line = [f"> {prefix} {original}"]
                    old_lines = [f"> {line.rstrip()}" for line in f"{prefix} {source}".splitlines() if line.strip()]
                    matched = next((part for part in (one_line, old_lines)
                                    if quotes[offset:offset + len(part)] == part), None)
                    if matched is not None:
                        originals[sid] = f"> {_polish_segment_prefix(seg, times[sid])} {original}"
                        offset += len(matched)
                        break
                else:
                    break
            if len(originals) != len(window) or offset != len(quotes):
                errors.append({"error_code": ErrorCode.INVALID_INPUT, "message": "Unexpected polish window originals."})
        elif quotes:
            errors.append({"error_code": ErrorCode.INVALID_INPUT, "message": "Unexpected polish window originals."})
        markers = list(_POLISH_PASSAGE_RE.finditer(content))
        if not markers or markers[0].start() or len(markers) > len(window):
            errors.append({"error_code": ErrorCode.INVALID_INPUT, "message": "Expected timestamped polish passages."})
            continue
        ids_by_time: dict[str, list[int]] = {}
        for seg in window:
            sid = int(seg["id"])
            for pair in {times[sid], _polish_recorded_times(seg)}:
                ids_by_time.setdefault(f"[{pair[0]}-{pair[1]}]", []).append(sid)
        for i, marker in enumerate(markers):
            ids = ids_by_time.get(marker[2], [])
            if marker[1] is not None:
                ids = [sid for sid in ids if sid == int(marker[1])]
            if len(ids) != 1:
                errors.append({"error_code": ErrorCode.INVALID_INPUT, "message": "Polish timestamp has no unique source segment."})
                continue
            seg_id = ids[0]
            stop = markers[i + 1].start() if i + 1 < len(markers) else len(content)
            passage = " ".join(content[marker.end(2):stop].split())
            if seg_id in originals:
                lines.append(originals[seg_id])
            first, last = times[seg_id]
            lines.append(f"[SEG-{seg_id:04d}] [{first}-{last}] {passage}")
    return "\n".join(lines)


def _translation_line_anchors(
    line: str, evidence_targets: set[tuple[str, bool]],
) -> list[tuple[int, int]]:
    anchors = _TEXT_LINE_RE.findall(line)
    for target, style in _link_targets(line):
        if (target.strip(), style) in evidence_targets:
            if match := _LINK_LINE_RE.fullmatch(target.strip().partition("#")[2]):
                anchors.append(match.groups(default=""))
    return [(int(start), int(end or start)) for start, end in anchors]


def _translation_source_lines(evidence_text: str) -> dict[int, str]:
    if frontmatter := _FRONTMATTER_RE.match(evidence_text):
        offset = evidence_text.count("\n", 0, frontmatter.end())
        evidence_text = evidence_text[frontmatter.end():]
    else:
        offset = 0
    evidence_body = _strip_code_blocks(evidence_text, keep_line_numbers=True)
    evidence_body = _NON_PROSE_RE.sub(lambda m: "\n" * m[0].count("\n"), evidence_body)
    return {number: line for number, line in enumerate(evidence_body.splitlines(), offset + 1)
            if not _HEADING_RE.match(line) and _effective_text_stats(line)[0]}


def _check_translation_document(
    blocks: list[tuple[list[tuple[int, int]], str]], evidence_text: str, errors: list[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    source_lines = _translation_source_lines(evidence_text)
    evidence_size = len(evidence_text.splitlines())
    anchored_lines: set[int] = set()
    invalid = []
    count = 0
    for locators, prose in blocks:
        filled = bool(_effective_text_stats(prose)[0])
        for start, end in locators:
            if not 1 <= start <= end <= evidence_size:
                invalid.append(f"L{start}-L{end}")
            elif filled:
                count += 1
                anchored_lines.update(range(start, end + 1))
    missing = sorted(source_lines.keys() - anchored_lines)
    if not count or invalid or missing:
        errors.append({
            "error_code": ErrorCode.INVALID_INPUT,
            "message": "Align translated prose with the physical evidence lines, including the final passages.",
            "repair_hints": {"expected_anchor": "evidence.md#L12-L18", "evidence_lines": evidence_size,
                             "invalid_anchors": invalid[:20], "uncovered_source_lines": missing[:20]},
        })
    return "\n".join(source_lines.values()), {"line_anchor_count": count, "uncovered_source_line_count": len(missing)}


def _translation_transcript_anchors(
    line: str, segments: list[dict[str, Any]],
) -> list[int]:
    if _SEG_ID_RE.search(line):
        return sorted(_extract_covered_segments(line, segments))
    if match := _MEDIA_ANCHOR_RE.match(line):
        start, end = match.group("start", "end")
        if end is None:
            exact = "." in start or "," in start
            return [int(seg["id"]) for seg in segments
                    if (float(seg["start"]) if exact else round(float(seg["start"]))) == parse_timestamp(start)]
        lower, upper = parse_timestamp(start), parse_timestamp(end)
        start_is_precise = "." in start or "," in start
        end_is_precise = "." in end or "," in end
        return [int(seg["id"]) for seg in segments if
                lower <= (float(seg["start"]) if start_is_precise else round(float(seg["start"])))
                and (float(seg["end"]) if end_is_precise else round(float(seg["end"]))) <= upper]
    return []


def _check_translation_transcript(
    blocks: list[tuple[list[int], str]], segments: list[dict[str, Any]], errors: list[dict[str, Any]],
    *, allow_symbol_cues: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    covered = {
        seg_id for ids, prose in blocks
        if _effective_text_stats(prose)[0] or (allow_symbol_cues and prose and not any(ch.isalnum() for ch in prose))
        for seg_id in ids
    }
    missing = [{"id": int(seg["id"]), "start": format_timestamp(float(seg["start"])),
                "end": format_timestamp(float(seg["end"]))} for seg in segments if int(seg["id"]) not in covered]
    total = len(segments)
    if missing:
        errors.append({"error_code": ErrorCode.MISSING_SEGMENT,
                       "message": f"{len(missing)} of {total} non-empty transcript segments lack translated prose.",
                       "repair_hints": {"missing_segments": missing[:20]}})
    return {"total_segments": total, "covered_segments": total - len(missing),
            "coverage_ratio": round((total - len(missing)) / total, 4) if total else 1.0}, missing


def _translation_quality(
    prose: str, source: str, target: str | None, glossary: dict[str, Any], errors: list[dict[str, Any]],
    *, allow_same_language: bool = False,
) -> dict[str, Any]:
    source_chars = _effective_text_stats(source)[0]
    body_chars = _effective_text_stats(prose)[0]
    floor = max(1, (source_chars + 4) // 5)
    metrics = {"source_chars": source_chars, "translation_body_chars": body_chars,
               "retention_ratio": round(body_chars / source_chars, 4) if source_chars else None,
               "min_expected_body_chars": floor}
    if body_chars < floor:
        errors.append({"error_code": ErrorCode.OVER_COMPRESSED,
                       "message": f"Effective translated prose is too short ({body_chars} < {floor} characters).",
                       "repair_hints": {"reason": "document_density", **metrics}})
    language = _language_ratio(prose, target, glossary) if target else None
    if language is not None:
        ratio, minimum = language
        metrics.update(target_language=target, target_language_ratio=round(ratio, 4), min_target_language_ratio=minimum)
    # The writing-system ratio cannot distinguish two languages that use the same script.
    source_letters = "".join(char for char in _language_prose(source, glossary).casefold() if char.isalpha())
    prose_letters = ["".join(char for char in line if char.isalpha())
                     for line in _language_prose(prose, glossary).casefold().splitlines()]
    copied = sum(len(line) for line in prose_letters if len(line) >= 16 and line in source_letters)
    if not body_chars or (language is not None and ratio < minimum) or (not allow_same_language and copied * 2 > sum(map(len, prose_letters))):
        errors.append({"error_code": ErrorCode.UNTRANSLATED_DIGEST,
                       "message": "Write translated prose in the declared target language.",
                       "repair_hints": {"target_language": target,
                                        "target_language_ratio": metrics.get("target_language_ratio"),
                                        "min_target_language_ratio": metrics.get("min_target_language_ratio")}})
    return metrics


def _validate_translation_artifact(
    vault: Vault, source_id: str, translation_path: Path, *,
    version: str | None = None, mode: str | None = None,
    canonical_relpath: str | None = None, write_report: bool = True,
    artifact_kind: str = "translation",
) -> dict[str, Any]:
    """Validate a managed translation or polish artifact and its pinned evidence."""
    if mode is not None and mode not in TRANSLATION_MODES:
        raise WikiError(ErrorCode.INVALID_INPUT, "Translation mode must be full or bilingual.",
                        repair_hints={"allowed_modes": list(TRANSLATION_MODES)})
    registry, version, evidence_path = _ready_evidence(vault, source_id, version)
    if artifact_kind not in {"translation", "polish"}:
        raise WikiError(ErrorCode.INVALID_INPUT, "Unsupported manuscript artifact kind.")
    filename = "translation.md" if artifact_kind == "translation" else "polished.md"
    report_filename = "translation_validation.json" if artifact_kind == "translation" else "polish_validation.json"
    library_version = vault.checked_path(vault.library_dir / source_id / version)
    manuscript = vault.checked_path(vault.root / translation_path)
    report_path = vault.checked_path(library_version / report_filename)
    expected_manuscript = library_version / filename
    expected_relpath = vault.relpath(expected_manuscript)
    if canonical_relpath is not None and canonical_relpath != expected_relpath:
        raise WikiError(
            ErrorCode.SCOPE_VIOLATION,
            "Canonical manuscript path must match the managed artifact path.",
            repair_hints={"expected_path": expected_relpath},
        )
    staged_manuscript = manuscript.parent == library_version and manuscript.name.startswith(".staging-")
    if (not manuscript.is_relative_to(library_version)
            or (manuscript != expected_manuscript and not staged_manuscript)):
        raise WikiError(ErrorCode.SCOPE_VIOLATION, f"Put {filename} in the pinned source's library directory.",
                        repair_hints={"expected_path": vault.relpath(expected_manuscript)})
    if not report_path.is_relative_to(library_version) or report_path.name != report_filename:
        raise WikiError(ErrorCode.SCOPE_VIOLATION, "Validation reports must use the managed artifact report path.")
    if not manuscript.is_file():
        raise WikiError(ErrorCode.INVALID_INPUT, f"Translation file not found: {vault.relpath(manuscript)}.")

    manuscript_bytes = manuscript.read_bytes()
    evidence_bytes = evidence_path.read_bytes()
    text = manuscript_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    evidence_text = evidence_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    frontmatter = _FRONTMATTER_RE.match(text)
    body = _strip_code_blocks(text[frontmatter.end():] if frontmatter else text)
    fields: dict[str, list[str]] = {}
    errors: list[dict[str, Any]] = []
    if frontmatter:
        try:
            fields = _frontmatter_fields(frontmatter[1], artifact_kind)
        except WikiError as exc:
            errors.append({"error_code": exc.error_code, "message": exc.message, "repair_hints": exc.repair_hints})
    declared = _translation_field(fields, "translation_mode")
    mode = mode or (declared if declared in TRANSLATION_MODES else "full")
    expected_path = Path(os.path.relpath(evidence_path, manuscript.parent)).as_posix()
    transcript_path = vault.checked_path(evidence_path.parent / "transcript.json")
    kind = _digest_kind(evidence_path.parent, registry, transcript_path)
    if issue := _check_frontmatter(
        fields,
        kind,
        source_id,
        version,
        expected_path,
        mode=mode,
        artifact="polish" if artifact_kind == "polish" else None,
    ):
        errors.append(issue)
    checked, evidence_targets, broken = _translation_links(vault, manuscript, evidence_path, body, errors)
    transcript_polish = kind == "transcript" and artifact_kind == "polish"
    target_body = body
    pair_count = 0
    if mode == "bilingual":
        target_body, pair_count, unpaired = _bilingual_target_body(
            body, evidence_targets, polish=artifact_kind == "polish", allow_symbol_cues=transcript_polish,
        )
        if not pair_count or unpaired:
            errors.append({"error_code": ErrorCode.INVALID_INPUT,
                           "message": "Pair each bilingual original block with adjacent translated prose.",
                           "repair_hints": {"paired_original_blocks": pair_count, "unpaired_original_blocks": unpaired}})
    coverage = None
    missing_segments = []
    metrics = {}
    if kind == "transcript":
        data = json.loads(transcript_path.read_text(encoding="utf-8")) if transcript_path.is_file() else {}
        segments = [seg for seg in data.get("segments", []) if str(seg.get("text", "")).strip()]
        if not transcript_path.is_file():
            errors.append({"error_code": ErrorCode.SOURCE_UNAVAILABLE, "message": "Transcript segment data is missing.",
                           "repair_hints": {"expected_path": vault.relpath(transcript_path)}})
        if artifact_kind == "polish":
            blocks = _polish_transcript_blocks(body, evidence_text, segments, mode, evidence_targets, errors)
        else:
            blocks = list(_translation_blocks(target_body, lambda line: _translation_transcript_anchors(line, segments),
                                              evidence_targets))
        source = "\n".join(str(seg["text"]) for seg in segments)
        coverage, missing_segments = _check_translation_transcript(
            blocks, segments, errors, allow_symbol_cues=transcript_polish,
        )
    else:
        blocks = list(_translation_blocks(target_body, lambda line: _translation_line_anchors(line, evidence_targets),
                                          evidence_targets))
        source, metrics = _check_translation_document(blocks, evidence_text, errors)

    prose = "\n".join(prose for _, prose in blocks)
    target = normalize_language_tag(_translation_field(fields, "target_language"))
    if artifact_kind == "polish":
        metadata_path = evidence_path.parent / "metadata.json"
        transcript_data_path = evidence_path.parent / "transcript.json"
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        try:
            transcript_data = json.loads(transcript_data_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            transcript_data = None
        if not isinstance(transcript_data, dict):
            transcript_data = None
        source_language = _infer_source_language(evidence_text, metadata, transcript_data)
        same_language = bool(source_language and target and source_language.split("-")[0].lower() == target.split("-")[0].lower())
        metrics.update(_translation_quality(prose, source, target, read_glossary(vault), errors,
                                            allow_same_language=same_language))
        metrics["target_language"] = target
        retention = metrics.get("retention_ratio")
        floor = 0.4 if same_language else 0.2
        if not isinstance(retention, (int, float)):
            errors.append({"error_code": ErrorCode.INVALID_INPUT,
                           "message": "Polish source has no effective prose to validate.",
                           "repair_hints": {"reason": "empty_source"}})
        elif retention < floor:
            errors.append({"error_code": ErrorCode.OVER_COMPRESSED,
                           "message": f"Polish retention ratio is below {floor:.0%}.",
                           "repair_hints": {"retention_ratio": retention, "minimum": floor}})
    else:
        metrics.update(_translation_quality(prose, source, target, read_glossary(vault), errors))
    metrics.update(coverage_ratio=coverage["coverage_ratio"] if coverage else None)
    if mode == "bilingual":
        metrics["bilingual_pair_count"] = pair_count
    report: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "validated_at": utc_now_iso(),
        "valid": not errors,
        "source_id": source_id,
        "version": version,
        "mode": mode,
        "evidence_path": vault.relpath(evidence_path),
        "evidence_sha256": sha256_bytes(evidence_bytes),
        f"{artifact_kind}_path": expected_relpath,
        f"{artifact_kind}_sha256": sha256_bytes(manuscript_bytes),
        "links_checked": checked,
        "links_to_evidence": any("#" not in target for target, _ in evidence_targets),
        "broken_links": broken,
        "coverage": coverage,
        "missing_segments": missing_segments,
        "quality_metrics": metrics,
        "errors": errors,
        "warnings": [],
    }
    if write_report and artifact_kind == "polish" and kind == "transcript":
        with vault.write_lock():
            if manuscript.read_bytes() != manuscript_bytes or evidence_path.read_bytes() != evidence_bytes:
                raise WikiError(ErrorCode.STALE_BASELINE, "Polish or evidence changed during validation.")
            _carry_generation_receipt(report_path, vault.relpath(report_path), report, "polish")
            atomic_write_json(report_path, report)
    elif write_report:
        atomic_write_json(report_path, report)
    report["validation_path"] = vault.relpath(report_path)
    return report


def validate_translation(
    vault: Vault,
    source_id: str,
    translation_path: Path,
    *,
    version: str | None = None,
    mode: str | None = None,
    canonical_translation_relpath: str | None = None,
    write_report: bool = True,
) -> dict[str, Any]:
    """Validate a translation manuscript against its pinned source evidence."""
    return _validate_translation_artifact(
        vault,
        source_id,
        translation_path,
        version=version,
        mode=mode,
        canonical_relpath=canonical_translation_relpath,
        write_report=write_report,
    )


def validate_polish(vault: Vault, source_id: str, polish_path: Path, *, version: str | None = None,
                    mode: str | None = None, write_report: bool = True) -> dict[str, Any]:
    """Validate a managed polish artifact and write its dedicated report."""
    return _validate_translation_artifact(
        vault,
        source_id,
        polish_path,
        version=version,
        mode=mode,
        write_report=write_report,
        artifact_kind="polish",
    )
