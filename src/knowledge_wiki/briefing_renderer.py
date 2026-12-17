"""Deterministic Markdown and publication gates for briefing snapshots."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from .capture import safe_alternate_url
from .digest import _CLICHE_RE
from .errors import ErrorCode, WikiError
from .evidence import locate_quote_in_text
from .sandbox import BRIEFING_MARKER
from .vault import Vault, sha256_file

_CATEGORY_TITLES = {
    "papers": ("Papers", "论文"),
    "podcast": ("Podcasts", "播客"),
    "youtube_channel": ("YouTube videos", "YouTube 视频"),
    "bilibili_channel": ("Bilibili videos", "B 站视频"),
    "articles": ("Articles and clippings", "文章与剪藏"),
    "earnings_ir": ("Earnings and IR", "财报与 IR"),
}
_LABELS = {
    "daily": ("Daily briefing", "日报"),
    "weekly": ("Weekly briefing", "周报"),
    "archive": ("Briefing archive", "简报归档"),
    "featured": ("Highlights", "精选"),
    "empty": ("No items are ready for this issue.", "本期暂无可荐读的条目。"),
    "private": ("Local only", "仅本机"),
    "summary": (
        "{found} items found, {curated} included.",
        "本期发现 {found} 条，收录 {curated} 条。",
    ),
    "cover": ("Cover", "封面"),
    "score": ("Score", "评分"),
    "time": ("Time", "时间"),
    "chapter": ("Chapter", "章节"),
    "quote": ("From the source", "来源原话"),
    "evidence": ("Evidence", "原文"),
    "skim": ("Skim", "速览"),
    "digest": ("Digest", "深读"),
    "polished": ("Polished", "精炼稿"),
    "reading": ("Continue reading", "继续阅读"),
    "alternate": ("Alternate source", "其他平台"),
    "original": ("Original source", "来源链接"),
    "feed_health": ("Subscription health", "自主信息采集汇总"),
    "feed_failures": ("{count} consecutive checks failed", "连续 {count} 次检查失败"),
    "feed_stale": ("no successful check in over 48 hours", "超过 48 小时未成功检查"),
    "overview": ("Weekly overview", "本周脉络"),
    "focus": ("Focus questions", "长期关注问题"),
    "memory": ("Memory review", "知识库整理提醒"),
    "stale": ("Review due", "待复查"),
    "drift": ("New source", "有新来源"),
    "pending": ("Pending review", "待审阅"),
    "auto_published": ("Auto-published", "自动更新"),
    "needs_review_badge": ("needs review", "待复核"),
    "review_diff": ("changes", "变更记录"),
    "skipped": ("Items not included", "暂未纳入"),
}
_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_EDITORIAL_RE = re.compile(
    r"0\s*云端\s*token|确定性统计|\bPR\s*\d+\b|打假|捞回命令|\bas an ai\b",
    re.IGNORECASE,
)
_MARKUP_RE = re.compile(r"([\\`*_{}\[\]<>|~])")
_LINK_RE = re.compile(r"(?<!\\)\]\((?:<([^<>\r\n]+)>|([^\s()]+))\)")


def clean_editorial(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _EDITORIAL_RE.sub("", _CLICHE_RE.sub("", value))
    cleaned = " ".join(cleaned.split()).strip(" ，,。:：")
    return (
        cleaned
        if len(cleaned) <= limit
        else cleaned[: limit - 1].rstrip() + "…"
    )


def _text(value: str) -> str:
    return _MARKUP_RE.sub(r"\\\1", " ".join(value.split()))


def markdown_link(label: str, relative: str) -> str:
    return f"[{_text(label)}](<{quote(relative, safe='/')}>)"


def _issue_link(label: str, artifact: str, issue: str) -> str:
    return markdown_link(label, os.path.relpath(artifact, Path(issue).parent))


def _public_link(label: str, raw: object) -> str | None:
    if url := safe_alternate_url(raw):
        return f"[{_text(label)}](<{quote(url, safe='/:?&=%')}>)"
    return None


def validate_item_paths(item: object) -> None:
    if isinstance(item, dict):
        source_id, version = item.get("source_id"), item.get("version")
        if all(
            isinstance(value, str) and _COMPONENT.fullmatch(value)
            for value in (source_id, version)
        ):
            source = f"sources/{source_id}/{version}"
            if (
                item.get("evidence_path") == f"{source}/evidence.md"
                and item.get("cover_path")
                in (
                    None,
                    f"{source}/visuals/cover.jpg",
                )
                and item.get("skim_path")
                in (None, f"library/{source_id}/{version}/skim.md")
                and item.get("digest_path")
                in (None, f"library/{source_id}/{version}/digest.md")
                and item.get("polished_path")
                in (None, f"library/{source_id}/{version}/polished.md")
            ):
                return
    raise WikiError(
        ErrorCode.SCOPE_VIOLATION,
        "Briefing item paths do not match their source version.",
    )


def _verified_quote(vault: Vault, item: dict[str, Any]) -> str | None:
    featured = item.get("featured_quote")
    if (
        not isinstance(featured, dict)
        or featured.get("verified_in_evidence") is not True
    ):
        return None
    text = featured.get("verbatim_text")
    if not isinstance(text, str) or not text.strip():
        return None
    validate_item_paths(item)
    evidence = vault.checked_path(vault.root / item["evidence_path"])
    if not evidence.is_file() or sha256_file(evidence) != item.get(
        "evidence_sha256"
    ):
        return None
    try:
        location = locate_quote_in_text(
            evidence.read_text(encoding="utf-8"), text
        )
    except WikiError as exc:
        if exc.error_code not in (
            ErrorCode.QUOTE_NOT_FOUND,
            ErrorCode.QUOTE_MISSING,
        ):
            raise
        return None
    return text if location else None


def _quote_lines(text: str, label: str) -> list[str]:
    return [
        f"> [!quote] {label}",
        *["> " + _MARKUP_RE.sub(r"\\\1", line) for line in text.splitlines()],
    ]


def _item_lines(
    vault: Vault, item: dict[str, Any], issue: str, labels: dict[str, str]
) -> list[str]:
    validate_item_paths(item)
    title = _text(item["title"])
    if item["privacy_scope"] == "local_only":
        title += f" · {labels['private']}"
    output = ["", f"### {title}", ""]
    cover = item.get("cover_path")
    if cover and vault.checked_path(vault.root / cover).is_file():
        output.extend([f"!{_issue_link(labels['cover'], cover, issue)}", ""])
    output.extend(
        [
            _text(item["summary"]),
            "",
            f"{labels['score']} {item['overall_score']:.1f}",
        ]
    )
    chapters = item.get("chapters", [])
    if chapters:
        output.extend(
            ["", f"| {labels['time']} | {labels['chapter']} |", "| --- | --- |"]
        )
        output.extend(
            f"| {_text(chapter['time_range'])} | {_text(chapter['topic'])} |"
            for chapter in chapters
        )
    output.extend(f"- {_text(point)}" for point in item.get("points", []))
    featured = _verified_quote(vault, item)
    if featured:
        output.extend(["", *_quote_lines(featured, labels["quote"])])
    paths = [_issue_link(labels["evidence"], item["evidence_path"], issue)]
    if item.get("polished_path"):
        paths.insert(0, _issue_link(labels["polished"], item["polished_path"], issue))
    if item.get("digest_path"):
        paths.insert(0, _issue_link(labels["digest"], item["digest_path"], issue))
    if item.get("skim_path"):
        paths.insert(0, _issue_link(labels["skim"], item["skim_path"], issue))
    if item["privacy_scope"] == "public":
        if original := _public_link(labels["original"], item.get("original_url")):
            paths.append(original)
    alternates = item.get("alternate_urls")
    if item["privacy_scope"] == "public" and isinstance(alternates, list):
        for raw in alternates:
            if url := safe_alternate_url(raw):
                host = urlsplit(url).hostname
                paths.append(_public_link(f"{labels['alternate']} · {host}", url))
    output.extend(["", labels["reading"] + " · " + " · ".join(paths)])
    return output


def render_briefing(vault: Vault, ir: dict[str, Any]) -> str:
    period, key = ir["period"], ir["key"]
    issue = ir["rendered_files"][0]
    lang = int(ir.get("language") == "zh")
    labels = {key: pair[lang] for key, pair in _LABELS.items()}
    stats = ir["stats"]
    lines = [
        BRIEFING_MARKER,
        "",
        f"# {key} {labels['daily' if period == 'daily' else 'weekly']}",
        "",
        "> "
        + labels["summary"].format(
            found=stats["sources_discovered"], curated=stats["sources_curated"]
        ),
        "",
        _issue_link(labels["archive"], "briefings/_index.md", issue),
        "",
        f"## {labels['featured']} (Top {3 if period == 'daily' else 5})",
        "",
    ]
    for item in ir["top_picks"]:
        validate_item_paths(item)
        private = (
            f" ({labels['private']})"
            if item["privacy_scope"] == "local_only"
            else ""
        )
        link = _issue_link(
            item["title"], item.get("skim_path") or item["evidence_path"], issue
        )
        lines.append(
            f"- {link}{private} · {_text(item['one_liner'])} · {item['overall_score']:.1f}"
        )
    if not ir["top_picks"]:
        lines.append(labels["empty"])
    synthesis = ir.get("cross_source_synthesis")
    if synthesis:
        lines.extend(["", f"## {labels['overview']}", ""])
        for section in synthesis["sections"]:
            if section.get("title"):
                lines.extend([f"### {_text(section['title'])}", ""])
            lines.extend(
                f"- {_text(text)}"
                for key in ("resonances", "viewpoints", "eval_caveats")
                for text in section[key]
            )
            refs = [
                ir["items"][ref]
                for ref in section.get("source_refs", [])
                if ref in ir["items"]
            ]
            if refs:
                lines.extend(
                    [
                        "",
                        " · ".join(
                            _issue_link(
                                item["title"], item["evidence_path"], issue
                            )
                            for item in refs
                        ),
                        "",
                    ]
                )
        if synthesis["focus_question_updates"]:
            lines.extend(["", f"### {labels['focus']}", ""])
            lines.extend(
                f"- {_text(row['question'])} · {_text(row['update'])}"
                for row in synthesis["focus_question_updates"]
            )
    for category, edition in ir["editions"].items():
        lines.extend(["", f"## {_CATEGORY_TITLES[category][lang]}"])
        for ref in edition["recommended_refs"]:
            lines.extend(_item_lines(vault, ir["items"][ref], issue, labels))
    memory = ir["memory_hygiene"]
    if any(memory.values()):
        lines.extend(["", f"## {labels['memory']}", ""])
        for row in memory["stale_topics"]:
            lines.append(
                f"- {labels['stale']} · {_issue_link(row['topic_id'], row['path'], issue)}"
            )
        for row in memory["dream_candidates"]:
            lines.append(
                f"- {labels['drift']} · {_issue_link(row['topic_id'], row['path'], issue)}"
            )
        for row in memory["pending_proposals"]:
            lines.append(
                f"- {labels['pending']} · {_issue_link(row['topic_id'], row['path'], issue)}"
            )
        for row in memory.get("auto_published_updates") or []:
            parts = [
                labels["auto_published"],
                _issue_link(row.get("title") or row["topic_id"], row["path"], issue),
            ]
            if row.get("needs_review"):
                parts.append(labels["needs_review_badge"])
            if row.get("review_path"):
                parts.append(_issue_link(labels["review_diff"], row["review_path"], issue))
            commit = str(row.get("commit") or "")[:8]
            if commit:
                parts.append(f"`{commit}`")
            lines.append("- " + " · ".join(parts))
    health = ir.get("feed_health", {})
    if health.get("subscriptions") or health.get("engines"):
        lines.extend(["", f"## {labels['feed_health']}", ""])
        for row in health.get("subscriptions", []):
            details = []
            if row["consecutive_failures"]:
                details.append(labels["feed_failures"].format(count=row["consecutive_failures"]))
            if row["stale"]:
                details.append(labels["feed_stale"])
            lines.append(f"- {_text(row['sub_id'])} · {' · '.join(details)}")
        engine_labels = {
            "offline": ("offline", "离线"), "unconfigured": ("unconfigured", "未配置"),
            "auth_required": ("authentication required", "需要鉴权"),
            "model_not_ready": ("model unavailable", "模型未就绪"),
            "loopback_required": ("loopback endpoint required", "需要本机回环端点"),
            "failed": ("processing deferred", "处理待恢复"),
        }
        for slot, status in health.get("engines", {}).items():
            lines.append(f"- {_text(slot)} · {engine_labels.get(status, ('unavailable', '未就绪'))[lang]}")
    if ir.get("include_skipped_summary", True) and ir["skipped_items"]:
        lines.extend(["", f"> [!info]- {labels['skipped']}", ">"])
        for item in ir["skipped_items"]:
            title = _text(item["title"])
            if item["privacy_scope"] == "public":
                title = _public_link(item["title"], item.get("url")) or title
            lines.append(f"> - {title} · {_text(item['reason'])}")
    return "\n".join(lines) + "\n"


def _rendered_quote_blocks(markdown: str) -> list[list[str]]:
    blocks: list[list[str]] = []
    for line in markdown.splitlines():
        if line.startswith("> [!quote] "):
            blocks.append([line])
        elif blocks and blocks[-1] and line.startswith("> "):
            blocks[-1].append(line)
        elif blocks and blocks[-1]:
            blocks.append([])
    return [block for block in blocks if block]


def validate_briefing(
    vault: Vault,
    ir: dict[str, Any],
    files: dict[str, str],
) -> dict[str, Any]:
    for item in [*ir["items"].values(), *ir["skipped_items"]]:
        for key, maximum in (("one_liner", 60), ("summary", 200)):
            if len(item.get(key, "")) > maximum:
                raise WikiError(
                    ErrorCode.INVALID_INPUT,
                    f"Briefing {key} exceeds {maximum} characters.",
                )
    issue = ir["rendered_files"][0]
    quote_label = _LABELS["quote"][int(ir.get("language") == "zh")]
    expected_quotes = [
        _quote_lines(featured, quote_label)
        for edition in ir["editions"].values()
        for ref in edition["recommended_refs"]
        if (featured := _verified_quote(vault, ir["items"][ref])) is not None
    ]
    if _rendered_quote_blocks(files[issue]) != expected_quotes:
        raise WikiError(
            ErrorCode.QUOTE_NOT_FOUND, "Briefing contains an unverified quote."
        )
    for relative, markdown in files.items():
        if not relative.endswith(".md"):
            continue
        for angle, plain in _LINK_RE.findall(markdown):
            destination = (angle or plain).split("#", 1)[0]
            if not destination:
                continue
            if urlsplit(destination).scheme in {"https", "http"}:
                if safe_alternate_url(destination) is None:
                    raise WikiError(ErrorCode.BROKEN_LINK, "Briefing contains an unsafe source link.")
                continue
            target = vault.checked_path(
                vault.root
                / os.path.normpath(Path(relative).parent / unquote(destination))
            )
            if vault.relpath(target) not in files and not target.is_file():
                raise WikiError(
                    ErrorCode.BROKEN_LINK,
                    f"Briefing link target is missing: {destination}",
                )
    quote_content = "\n".join(
        row for row in files[issue].splitlines() if not row.startswith("> ")
    )
    if _CLICHE_RE.search(quote_content) or _EDITORIAL_RE.search(quote_content):
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "Briefing contains disallowed editorial prose.",
        )
    return {"passed": True, "broken_links": 0, "editorial_violations": 0}
