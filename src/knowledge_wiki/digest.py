"""Deterministic validator for整理文稿 (library digests) and transcript segment coverage."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import CONTRACT_VERSION
from .asr import format_timestamp
from .feeds import is_short_clip_duration
from .errors import ErrorCode, WikiError
from .vault import Vault, atomic_write_json, sha256_file, utc_now_iso

_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
_WIKILINK_FULL_RE = re.compile(r"\[\[([^\]]+)\]\]")
_MDLINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_MDLINK_FULL_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_SEG_ID_RE = re.compile(r"\bSEG-(\d{1,6})\b")
_SEG_RANGE_RE = re.compile(r"\bSEG-(\d{1,6})\s*[-–~]\s*SEG-(\d{1,6})\b")
_BRACKET_SEG_RE = re.compile(r"\[\s*SEG-\d{1,6}(?:\s*[-–~]\s*SEG-\d{1,6})?\s*\]")
_TS_RANGE_RE = re.compile(r"(\d{2}:\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2}:\d{2})")
_TS_SINGLE_RE = re.compile(r"\b\d{1,2}:\d{2}:\d{2}\b")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(?:.*?\n)?---[ \t]*(?:\n|\Z)", re.DOTALL)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_COVERAGE_LABEL_RE = re.compile(r"\*{0,2}覆盖(?:段落|范围)?\s*[：:]\*{0,2}")
_MD_PUNCT_WS_RE = re.compile(r"[#*_>`|\-–—｜\[\]()\s]+")
_SEG_SUBBLOCK_START_RE = re.compile(
    r"^\s*(?:[-*+]\s+|>\s+|\d+[.)]\s+)?"
    r"(?:\*{0,2}覆盖(?:段落|范围)?\s*[：:]\*{0,2}\s*)?"
    r"(?:\*{0,2})?\[SEG-\d{1,6}(?:\s*[-–~]\s*SEG-\d{1,6})?\]"
)


def _strip_frontmatter(text: str) -> str:
    """Strip leading YAML frontmatter block if present."""
    return _FRONTMATTER_RE.sub("", text, count=1)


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

    cleaned = _WIKILINK_FULL_RE.sub(_replace_wikilink, text)
    cleaned = _MDLINK_FULL_RE.sub(r"\1", cleaned)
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


def _resolve_vault_link(vault: Vault, digest_path: Path, raw_target: str, *, is_wikilink: bool) -> Path | None:
    target = raw_target.strip()
    if not target or target.startswith(("http://", "https://", "mailto:", "#")):
        return None
    target_no_anchor = target.split("#", 1)[0].strip()
    if not target_no_anchor:
        return None

    candidates: list[Path] = []
    if is_wikilink:
        candidates.append(vault.root / target_no_anchor)
        if not target_no_anchor.endswith(".md"):
            candidates.append(vault.root / f"{target_no_anchor}.md")
    else:
        candidates.append((digest_path.parent / target_no_anchor).resolve())
        candidates.append((vault.root / target_no_anchor).resolve())

    for cand in candidates:
        try:
            resolved = cand.resolve()
            resolved.relative_to(vault.root.resolve())
        except ValueError:
            continue
        if resolved.exists():
            return resolved
    return candidates[0] if candidates else None


def _extract_covered_segments(digest_text: str, segments: list[dict[str, Any]]) -> set[int]:
    """Identify which source segment IDs are covered via explicit SEG tags or timestamp ranges."""
    covered: set[int] = set()
    valid_ids = {int(s["id"]) for s in segments}

    for start_str, end_str in _SEG_RANGE_RE.findall(digest_text):
        lo, hi = int(start_str), int(end_str)
        if lo <= hi:
            for seg_id in range(lo, hi + 1):
                if seg_id in valid_ids:
                    covered.add(seg_id)

    for seg_str in _SEG_ID_RE.findall(digest_text):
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
    digest_text: str,
    segments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Extract chronological transcript blocks from a digest for fidelity and density checks."""
    body = _strip_frontmatter(digest_text)
    seg_by_id = {int(s["id"]): s for s in segments}

    sections: list[tuple[str | None, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []

    for line in body.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            if current_heading is not None or current_lines:
                sections.append((current_heading, current_lines))
            current_heading = m.group(2).strip()
            current_lines = []
        else:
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
                    # Split only when sub-blocks genuinely partition the timestamp chapter.
                    if not section_seg_ids or len(sub_covered & section_seg_ids) >= int(len(section_seg_ids) * 0.8):
                        blocks.extend(subblocks)
                        continue

            blocks.append(_build_block(heading, section_seg_ids, body_text, seg_by_id))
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


def validate_digest(
    vault: Vault,
    source_id: str,
    digest_path: Path,
    *,
    version: str | None = None,
) -> dict[str, Any]:
    """Validate a library digest against its source evidence, local links, and segment coverage."""
    reg_path = vault.source_registry_dir / f"{source_id}.json"
    if not reg_path.is_file():
        raise WikiError(
            ErrorCode.SOURCE_NOT_FOUND,
            f"Source '{source_id}' is not registered in vault.",
            repair_hints={"source_id": source_id},
        )
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    resolved_version = version or reg.get("current_version")
    if not resolved_version:
        raise WikiError(
            ErrorCode.SOURCE_NOT_FOUND,
            f"Source '{source_id}' has no ready version.",
            repair_hints={"source_id": source_id, "status": reg.get("status")},
        )

    source_dir = vault.sources_dir / source_id / resolved_version
    evidence_path = source_dir / "evidence.md"
    if not evidence_path.is_file():
        raise WikiError(
            ErrorCode.SOURCE_UNAVAILABLE,
            f"Source evidence file missing: {evidence_path}",
            repair_hints={"source_id": source_id, "version": resolved_version},
        )

    abs_digest = digest_path if digest_path.is_absolute() else (vault.root / digest_path)
    abs_digest = abs_digest.resolve()
    digest_rel = vault.relpath(abs_digest)
    if not abs_digest.is_file():
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Digest file not found: {digest_rel}",
            repair_hints={"digest_path": digest_rel},
        )

    digest_text = abs_digest.read_text(encoding="utf-8")
    evidence_rel = vault.relpath(evidence_path)
    evidence_rel_no_ext = evidence_rel[:-3] if evidence_rel.endswith(".md") else evidence_rel

    links_checked = 0
    broken_links: list[str] = []
    links_to_evidence = False

    for target in _WIKILINK_RE.findall(digest_text):
        links_checked += 1
        resolved = _resolve_vault_link(vault, abs_digest, target, is_wikilink=True)
        if resolved is None:
            continue
        if not resolved.exists():
            broken_links.append(f"[[{target}]]")
        elif resolved.resolve() == evidence_path.resolve():
            links_to_evidence = True

    for target in _MDLINK_RE.findall(digest_text):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        links_checked += 1
        resolved = _resolve_vault_link(vault, abs_digest, target, is_wikilink=False)
        if resolved is None:
            continue
        if not resolved.exists():
            broken_links.append(target)
        elif resolved.resolve() == evidence_path.resolve():
            links_to_evidence = True

    if not links_to_evidence and (evidence_rel in digest_text or evidence_rel_no_ext in digest_text):
        # Accept explicit text reference only if formatted as a link; otherwise warn.
        pass

    warnings: list[str] = []
    errors: list[dict[str, Any]] = []

    if not links_to_evidence:
        errors.append(
            {
                "error_code": ErrorCode.BROKEN_LINK,
                "message": f"Digest does not contain a clickable link back to {evidence_rel}.",
                "repair_hints": {"expected_wikilink": f"[[{evidence_rel_no_ext}|原始证据]]"},
            }
        )
    if broken_links:
        errors.append(
            {
                "error_code": ErrorCode.BROKEN_LINK,
                "message": f"Digest contains {len(broken_links)} broken local link(s).",
                "repair_hints": {"broken_links": broken_links},
            }
        )

    coverage: dict[str, Any] | None = None
    missing_segments: list[dict[str, Any]] = []
    quality_metrics: dict[str, Any] | None = None
    transcript_path = source_dir / "transcript.json"
    if transcript_path.is_file():
        t_data = json.loads(transcript_path.read_text(encoding="utf-8"))
        non_empty_segments = [s for s in t_data.get("segments", []) if str(s.get("text", "")).strip()]
        covered_ids = _extract_covered_segments(digest_text, non_empty_segments)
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
                    "repair_hints": {"missing_segments": missing_segments[:20]},
                }
            )

        all_source_text = "".join(str(s.get("text", "")) for s in non_empty_segments)
        source_non_ws = re.sub(r"\s+", "", all_source_text)
        source_cjk_chars = sum(1 for ch in source_non_ws if _is_cjk(ch))
        source_cjk_ratio = (source_cjk_chars / len(source_non_ws)) if source_non_ws else 0.0
        source_is_cjk = source_cjk_ratio >= 0.20
        source_language = "zh" if source_is_cjk else (str(t_data.get("language") or "non-cjk"))

        blocks = _extract_chronological_blocks(digest_text, non_empty_segments)
        duration_seconds = round(
            max((float(s.get("end", 0.0)) for s in non_empty_segments), default=0.0),
            1,
        )
        duration_display = format_timestamp(duration_seconds)
        source_chars = sum(len(str(s.get("text", ""))) for s in non_empty_segments)
        digest_total_chars = len(digest_text.strip())
        digest_body_chars = sum(b["body_chars"] for b in blocks)
        body_cjk_chars = sum(b["cjk_chars"] for b in blocks)
        cjk_ratio = round(body_cjk_chars / digest_body_chars, 4) if digest_body_chars > 0 else 0.0
        retention_ratio = round(digest_body_chars / source_chars, 4) if source_chars > 0 else 1.0

        if source_is_cjk:
            min_global_ratio = 0.38
            warn_global_ratio = 0.50
            min_block_ratio = 0.30
            min_chars_for_global_check = 400
        else:
            min_global_ratio = 0.20
            warn_global_ratio = 0.26
            min_block_ratio = 0.15
            min_chars_for_global_check = 600

        # 1. Untranslated / verbatim non-CJK copy check.
        if (not source_is_cjk) and source_chars >= 400 and digest_body_chars > 0 and cjk_ratio < 0.25:
            errors.append(
                {
                    "error_code": ErrorCode.UNTRANSLATED_DIGEST,
                    "message": (
                        f"Chronological digest body has low Chinese character ratio ({cjk_ratio:.1%} < 25.0%) "
                        f"for non-CJK transcript ({source_language}) and appears untranslated or verbatim copied."
                    ),
                    "repair_hints": {
                        "cjk_ratio": cjk_ratio,
                        "min_cjk_ratio": 0.25,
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

        # 3. Coarse single-block spanning check for long transcripts.
        coarse_blocks: list[dict[str, Any]] = []
        if duration_seconds > 900.0 or source_chars >= 15000:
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
                        "message": (
                            f"{len(coarse_blocks)} chronological block(s) span > 10 minutes or > 12,000 source chars; "
                            "split into finer 3-5 minute sections instead of monolithic segment ranges."
                        ),
                        "repair_hints": {
                            "reason": "coarse_blocks",
                            "max_block_duration_seconds": 600,
                            "max_block_source_chars": 12000,
                            "coarse_blocks": coarse_blocks[:20],
                        },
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

        quality_metrics = {
            "source_language": source_language,
            "source_is_cjk": source_is_cjk,
            "duration_seconds": duration_seconds,
            "duration_display": duration_display,
            "is_short_clip": is_short_clip_duration(t_data.get("duration_seconds") or duration_seconds),
            "source_chars": source_chars,
            "digest_total_chars": digest_total_chars,
            "digest_body_chars": digest_body_chars,
            "retention_ratio": retention_ratio,
            "min_required_ratio": min_global_ratio,
            "cjk_ratio": cjk_ratio,
            "block_count": len(blocks),
            "max_block_duration_seconds": round(max((b["duration_seconds"] for b in blocks), default=0.0), 1),
            "max_block_source_chars": max((b["source_chars"] for b in blocks), default=0),
            "coarse_blocks": coarse_blocks[:20],
            "under_detailed_blocks": under_detailed_blocks[:20],
        }

    valid = len(errors) == 0
    report: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "validated_at": utc_now_iso(),
        "valid": valid,
        "source_id": source_id,
        "version": resolved_version,
        "evidence_path": evidence_rel,
        "evidence_sha256": sha256_file(evidence_path),
        "digest_path": digest_rel,
        "digest_sha256": sha256_file(abs_digest),
        "links_checked": links_checked,
        "links_to_evidence": links_to_evidence,
        "broken_links": broken_links,
        "coverage": coverage,
        "missing_segments": missing_segments,
        "quality_metrics": quality_metrics,
        "errors": errors,
        "warnings": warnings,
    }
    validation_path = abs_digest.parent / "validation.json"
    atomic_write_json(validation_path, report)
    report["validation_path"] = vault.relpath(validation_path)
    return report
