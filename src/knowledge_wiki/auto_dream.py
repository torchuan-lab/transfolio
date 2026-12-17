"""Two-stage Automatic Dreaming trigger engine (rule scanner + AI semantic router + executor)."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .briefing import build_briefing
from .errors import ErrorCode, WikiError
from .evidence import PAGE_TYPES, validate_topic_id
from .lint import lint_vault
from .model_client import ModelClient
from .proposals import _read_json
from .query import list_topics
from .runtime import (
    RUNTIME_BACKENDS,
    load_source_brief,
    resolve_runtime_client,
    run_dream_synthesis,
    run_topic_synthesis,
)
from .vault import (
    Vault,
    atomic_write_json,
    read_vault_config,
    save_vault_config,
    utc_now_iso,
)

DEFAULT_DREAM_CONFIG: dict[str, Any] = {
    "enabled": True,
    "max_topics_per_run": 3,
    "max_topics_per_day": 5,
    "lookback_days": 14,
    "use_ai_router": True,
    "include_new_topics": True,
    "min_cluster_size": 3,
    "cooldown_hours": 12,
}

_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "into", "about", "what", "when", "where",
        "why", "how", "are", "was", "were", "have", "has", "had", "not", "you", "your", "our", "their",
        "they", "them", "will", "would", "could", "should", "can", "just", "now", "new", "more", "most",
        "very", "only", "also", "than", "then", "over", "under", "after", "before", "between", "inside",
        "podcast", "episode", "video", "youtube", "paper", "article", "talk", "interview", "show", "part",
        "building", "build", "make", "making", "using", "used", "next", "first", "last", "best", "real",
        "ai", "llm", "tech", "software", "company", "companies", "startup", "startups", "future", "world",
        "lab", "labs", "era", "wave", "state", "guide", "deep", "dive", "year", "today",
        "聊聊", "关于", "我们", "如何", "为什么", "什么", "一个", "可以", "不是", "已经", "现在", "未来", "问题",
        "节目", "播客", "对话", "视频", "论文", "文章", "研究", "模型", "技术", "时代", "公司",
    }
)

_EN_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+-]{2,}")
_ZH_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

_AI_ROUTER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["topic_matches", "new_topic_candidates"],
    "additionalProperties": False,
    "properties": {
        "topic_matches": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "required": ["topic_id", "source_ids", "reason", "conflict_likelihood"],
                "additionalProperties": False,
                "properties": {
                    "topic_id": {"type": "string"},
                    "source_ids": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                    "conflict_likelihood": {"type": "string", "enum": ["low", "medium", "high"]},
                },
            },
        },
        "new_topic_candidates": {
            "type": "array",
            "maxItems": 4,
            "items": {
                "type": "object",
                "required": ["topic_id", "title", "page_type", "source_ids", "reason"],
                "additionalProperties": False,
                "properties": {
                    "topic_id": {"type": "string"},
                    "title": {"type": "string"},
                    "page_type": {"type": "string", "enum": ["synthesis", "concept", "entity", "comparison", "overview"]},
                    "source_ids": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                },
            },
        },
    },
}


def dream_state_path(vault: Vault) -> Path:
    return vault.checked_path(vault.state_dir / "dream-state.json")


def dream_queue_path(vault: Vault) -> Path:
    return vault.checked_path(vault.state_dir / "dream-queue.json")


def _read_state(vault: Vault) -> dict[str, Any]:
    path = dream_state_path(vault)
    if not path.is_file():
        return {"daily_counts": {}, "recent_runs": [], "topic_cooldowns": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "daily_counts": data.get("daily_counts") if isinstance(data.get("daily_counts"), dict) else {},
                "recent_runs": data.get("recent_runs") if isinstance(data.get("recent_runs"), list) else [],
                "topic_cooldowns": data.get("topic_cooldowns") if isinstance(data.get("topic_cooldowns"), dict) else {},
            }
    except (OSError, ValueError):
        pass
    return {"daily_counts": {}, "recent_runs": [], "topic_cooldowns": {}}


def read_dream_config(vault: Vault) -> dict[str, Any]:
    try:
        raw = read_vault_config(vault)
    except (WikiError, OSError, ValueError):
        raw = {}
    cfg = raw.get("dream") if isinstance(raw, dict) and isinstance(raw.get("dream"), dict) else {}
    return {**DEFAULT_DREAM_CONFIG, **cfg}


def configure_dream(
    vault: Vault,
    *,
    enabled: bool | None = None,
    max_topics_per_run: int | None = None,
    max_topics_per_day: int | None = None,
    lookback_days: int | None = None,
    use_ai_router: bool | None = None,
    include_new_topics: bool | None = None,
    min_cluster_size: int | None = None,
    cooldown_hours: int | None = None,
    backend: str | None = None,
    pi_model: str | None = None,
) -> dict[str, Any]:
    with vault.write_lock():
        raw = read_vault_config(vault)
        current = read_dream_config(vault)
        updates = {
            "enabled": enabled,
            "max_topics_per_run": max_topics_per_run,
            "max_topics_per_day": max_topics_per_day,
            "lookback_days": lookback_days,
            "use_ai_router": use_ai_router,
            "include_new_topics": include_new_topics,
            "min_cluster_size": min_cluster_size,
            "cooldown_hours": cooldown_hours,
        }
        for key, value in updates.items():
            if value is None:
                continue
            if key in {"enabled", "use_ai_router", "include_new_topics"}:
                if not isinstance(value, bool):
                    raise WikiError(ErrorCode.INVALID_INPUT, f"{key} must be a boolean.")
            else:
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise WikiError(ErrorCode.INVALID_INPUT, f"{key} must be a non-negative integer.")
            current[key] = value
        if current["min_cluster_size"] < 2:
            raise WikiError(ErrorCode.INVALID_INPUT, "min_cluster_size must be at least 2.")
        raw["dream"] = current
        rt = dict(raw.get("runtime")) if isinstance(raw.get("runtime"), dict) else {}
        if backend is not None:
            norm = backend.strip().lower()
            if norm not in RUNTIME_BACKENDS:
                raise WikiError(
                    ErrorCode.INVALID_INPUT,
                    f"Unsupported backend {backend!r}; choose one of: {', '.join(RUNTIME_BACKENDS)}.",
                )
            rt["backend"] = norm
        if pi_model is not None:
            rt["pi_model"] = pi_model.strip() or None
        if rt:
            raw["runtime"] = rt
        save_vault_config(vault, raw)
        return {**current, "runtime_backend": rt.get("backend", "auto"), "pi_model": rt.get("pi_model")}


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _extract_terms(text: str) -> set[str]:
    low = text.lower()
    terms: set[str] = set()
    for tok in _EN_TOKEN_RE.findall(low):
        if tok not in _STOPWORDS and not tok.isdigit():
            terms.add(tok)
    for run in _ZH_RUN_RE.findall(text):
        if len(run) <= 4 and run not in _STOPWORDS:
            terms.add(run)
        else:
            for size in (2, 3, 4):
                for idx in range(0, max(0, len(run) - size + 1)):
                    sub = run[idx : idx + size]
                    if sub not in _STOPWORDS:
                        terms.add(sub)
    return terms


def _slugify_topic(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    if not cleaned:
        return "emerging-topic"
    if not cleaned[0].isalnum():
        cleaned = "topic-" + cleaned
    return cleaned[:48].strip("-") or "emerging-topic"


def _topic_bound_sources(vault: Vault, topic_id: str) -> tuple[set[str], str]:
    rel_path = vault.topic_relations_dir / f"{topic_id}.json"
    if not rel_path.is_file():
        return set(), "public"
    try:
        rel = _read_json(rel_path)
    except WikiError:
        return set(), "public"
    sids = {
        str(entry["source_id"])
        for entry in rel.get("sources", [])
        if isinstance(entry, dict) and isinstance(entry.get("source_id"), str)
    }
    return sids, str(rel.get("privacy_scope") or "public")


def _recent_ready_sources(vault: Vault, *, lookback_days: int, now: datetime) -> list[dict[str, Any]]:
    if not vault.source_registry_dir.is_dir():
        return []
    cutoff = now - timedelta(days=lookback_days) if lookback_days > 0 else None
    results: list[dict[str, Any]] = []
    for reg_file in sorted(vault.source_registry_dir.glob("*.json")):
        sid = reg_file.stem
        brief = load_source_brief(vault, sid)
        if not brief:
            continue
        if cutoff is not None:
            ts = _parse_ts(brief.get("captured_at")) or _parse_ts(brief.get("published_at"))
            if ts is not None and ts < cutoff:
                continue
        results.append(brief)
    results.sort(key=lambda r: (r.get("has_digest", False), r.get("has_polished", False), r.get("captured_at", "")), reverse=True)
    return results


def _cooldown_active(state: dict[str, Any], key: str, *, now: datetime, cooldown_hours: int) -> bool:
    if cooldown_hours <= 0:
        return False
    ts = _parse_ts(state.get("topic_cooldowns", {}).get(key))
    if ts is None:
        return False
    return (now - ts) < timedelta(hours=cooldown_hours)


def _ai_route_candidates(
    vault: Vault,
    topics: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    *,
    topic_meta: dict[str, tuple[set[str], str]],
    backend: str | None = None,
    pi_model: str | None = None,
    client: ModelClient | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    if not sources:
        return [], [], {"status": "skipped", "reason": "no_recent_sources"}

    has_local_only = any(s.get("privacy_scope") == "local_only" for s in sources)
    privacy = "local_only" if has_local_only else "public"
    try:
        route, active_client = resolve_runtime_client(
            vault,
            "dream_route",
            privacy_scope=privacy,
            backend=backend,
            pi_model=pi_model,
            client_override=client,
            timeout_seconds=60.0,
        )
    except WikiError as exc:
        return [], [], {"status": "unavailable", "reason": exc.message, "error_code": exc.error_code}

    compact_topics = [
        {
            "topic_id": t["topic_id"],
            "title": t.get("title", ""),
            "summary": str(t.get("summary") or "")[:180],
            "tags": t.get("tags") or [],
            "bound_sources": sorted(topic_meta.get(t["topic_id"], (set(), "public"))[0]),
            "privacy_scope": topic_meta.get(t["topic_id"], (set(), "public"))[1],
        }
        for t in topics[:40]
    ]
    compact_sources = [
        {
            "source_id": s["source_id"],
            "title": s["title"][:120],
            "kind": s["kind"],
            "tags": s["tags"][:8],
            "one_liner": s["one_liner"][:180],
            "privacy_scope": s["privacy_scope"],
        }
        for s in sources[:30]
    ]

    messages = [
        {
            "role": "system",
            "content": (
                "You are TransFolio's Dreaming Semantic Router. Compare recent captured sources against existing published wiki topics.\n"
                "1. In `topic_matches`, match sources that add substantive new evidence, updates, or counterarguments to an EXISTING topic "
                "(only pick source_ids NOT already in that topic's `bound_sources`, and NEVER add a `local_only` source to a `public` topic).\n"
                "2. In `new_topic_candidates`, propose concise kebab-case new topics ONLY when >= 2 unlinked sources strongly cluster around a coherent theme "
                "not covered by any existing topic.\n"
                "3. Be selective: ignore weak or superficial overlap. Return ONLY valid JSON matching the schema."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {"existing_topics": compact_topics, "recent_sources": compact_sources},
                ensure_ascii=False,
            ),
        },
    ]

    try:
        parsed = active_client.chat(
            messages,
            json_schema=_AI_ROUTER_SCHEMA,
            temperature=0.0,
            max_tokens=1200,
            stage="dream_route",
            privacy_scope=privacy,
            max_repairs=1,
        )
    except WikiError as exc:
        return [], [], {"status": "failed", "reason": exc.message, "error_code": exc.error_code}

    valid_topic_ids = {t["topic_id"] for t in topics}
    source_by_id = {s["source_id"]: s for s in sources}
    matched_topics: list[dict[str, Any]] = []
    for row in parsed.get("topic_matches") or []:
        tid = str(row.get("topic_id") or "").strip()
        if tid not in valid_topic_ids:
            continue
        bound, topic_privacy = topic_meta.get(tid, (set(), "public"))
        sids = [
            sid
            for sid in (row.get("source_ids") or [])
            if sid in source_by_id
            and sid not in bound
            and not (source_by_id[sid]["privacy_scope"] == "local_only" and topic_privacy != "local_only")
        ]
        if not sids:
            continue
        matched_topics.append(
            {
                "topic_id": tid,
                "source_ids": sorted(dict.fromkeys(sids)),
                "reason": str(row.get("reason") or "AI semantic match"),
                "conflict_likelihood": str(row.get("conflict_likelihood") or "low"),
            }
        )

    new_candidates: list[dict[str, Any]] = []
    for row in parsed.get("new_topic_candidates") or []:
        raw_tid = _slugify_topic(str(row.get("topic_id") or ""))
        if raw_tid in valid_topic_ids:
            continue
        try:
            validate_topic_id(raw_tid)
        except WikiError:
            continue
        sids = [sid for sid in (row.get("source_ids") or []) if sid in source_by_id]
        if len(sids) < 2:
            continue
        if any(source_by_id[s]["privacy_scope"] == "local_only" for s in sids) and any(
            source_by_id[s]["privacy_scope"] == "public" for s in sids
        ):
            continue
        ptype = str(row.get("page_type") or "synthesis")
        if ptype not in PAGE_TYPES:
            ptype = "synthesis"
        new_candidates.append(
            {
                "topic_id": raw_tid,
                "title": str(row.get("title") or raw_tid.replace("-", " ").title()),
                "page_type": ptype,
                "source_ids": sorted(dict.fromkeys(sids)),
                "reason": str(row.get("reason") or "AI semantic cluster"),
            }
        )

    return matched_topics, new_candidates, {
        "status": "ok",
        "slot": route.slot,
        "provider": route.provider,
        "model": active_client.model,
    }


def scan_dream_candidates(
    vault: Vault,
    *,
    days: int | None = None,
    use_ai_router: bool | None = None,
    include_new_topics: bool | None = None,
    min_cluster_size: int | None = None,
    backend: str | None = None,
    pi_model: str | None = None,
    force: bool = False,
    client: ModelClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Scan Vault for Dreaming triggers (Stage 1 deterministic rules + optional Stage 2 AI router)."""
    cfg = read_dream_config(vault)
    lookback = cfg["lookback_days"] if days is None else days
    ai_enabled = cfg["use_ai_router"] if use_ai_router is None else use_ai_router
    new_topics_enabled = cfg["include_new_topics"] if include_new_topics is None else include_new_topics
    cluster_min = cfg["min_cluster_size"] if min_cluster_size is None else min_cluster_size
    cooldown_hours = 0 if force else int(cfg.get("cooldown_hours", 12))
    current_time = now or datetime.now(timezone.utc)
    state = _read_state(vault)

    topics = list_topics(vault)
    topic_by_id = {t["topic_id"]: t for t in topics}
    topic_meta = {t["topic_id"]: _topic_bound_sources(vault, t["topic_id"]) for t in topics}
    all_bound_sources = {sid for bound, _ in topic_meta.values() for sid in bound}
    recent_sources = _recent_ready_sources(vault, lookback_days=lookback, now=current_time)

    # Stage 1: Deterministic rule triggers (0 tokens).
    queue_by_topic: dict[str, dict[str, Any]] = {}

    def ensure_topic_item(tid: str) -> dict[str, Any]:
        if tid not in queue_by_topic:
            t = topic_by_id[tid]
            queue_by_topic[tid] = {
                "operation": "dream",
                "topic_id": tid,
                "title": t.get("title") or tid,
                "triggers": [],
                "add_source_ids": [],
                "reasons": [],
                "priority": 0,
            }
        return queue_by_topic[tid]

    lint_result = lint_vault(vault)
    for diag in lint_result.get("diagnostics", []):
        tid = diag.get("topic_id")
        if not tid or tid not in topic_by_id:
            continue
        code = diag.get("code")
        if code == "SOURCE_DRIFT":
            item = ensure_topic_item(tid)
            item["triggers"].append("SOURCE_DRIFT")
            item["reasons"].append(f"Bound source(s) drifted: {', '.join(diag.get('source_ids', []))}")
            item["priority"] += 100
        elif code == "STALE_PAGE":
            item = ensure_topic_item(tid)
            item["triggers"].append("STALE_DUE")
            item["reasons"].append(f"Past stale_after date ({diag.get('stale_after')})")
            item["priority"] += 80

    # Rule 3: ENTITY_TAG_MATCH against published topics.
    for topic in topics:
        tid = topic["topic_id"]
        bound, topic_privacy = topic_meta[tid]
        topic_tags = {t.lower().strip() for t in (topic.get("tags") or []) if isinstance(t, str) and t.strip()}
        topic_phrases = {
            phrase
            for phrase in (
                tid.replace("-", " ").lower(),
                str(topic.get("title") or "").lower().strip(),
                *topic_tags,
            )
            if len(phrase) >= 4 and phrase not in _STOPWORDS
        }
        topic_terms = _extract_terms(f"{tid.replace('-', ' ')} {topic.get('title', '')} {' '.join(topic_tags)}")

        for src in recent_sources:
            sid = src["source_id"]
            if sid in bound:
                continue
            if src["privacy_scope"] == "local_only" and topic_privacy != "local_only":
                continue
            src_text_low = f"{src['title']} {' '.join(src['tags'])} {src['one_liner']}".lower()
            src_terms = _extract_terms(src_text_low)
            src_tags = {t.lower().strip() for t in src["tags"]}
            phrase_hits = sorted(p for p in topic_phrases if p in src_text_low)
            tag_hits = sorted(topic_tags & src_tags)
            term_hits = sorted(topic_terms & src_terms)
            if tag_hits or phrase_hits or len(term_hits) >= 2:
                item = ensure_topic_item(tid)
                if "ENTITY_TAG_MATCH" not in item["triggers"]:
                    item["triggers"].append("ENTITY_TAG_MATCH")
                if sid not in item["add_source_ids"]:
                    item["add_source_ids"].append(sid)
                matched_preview = ", ".join((tag_hits or phrase_hits or term_hits)[:4])
                item["reasons"].append(f"Source `{sid}` matched topic keywords ({matched_preview})")
                item["priority"] += 40 + (15 if tag_hits or phrase_hits else 0)

    # Rule 4: EMERGING_CLUSTER across unlinked recent sources.
    new_topic_queue: dict[str, dict[str, Any]] = {}
    if new_topics_enabled:
        unlinked = [s for s in recent_sources if s["source_id"] not in all_bound_sources]
        tag_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for src in unlinked:
            bucket_keys = {t.lower().strip() for t in src["tags"] if len(t.strip()) >= 3 and t.lower().strip() not in _STOPWORDS}
            if not bucket_keys:
                bucket_keys = {t for t in _extract_terms(src["title"]) if len(t) >= 4}
            for key in bucket_keys:
                tag_buckets[key].append(src)
        ranked_buckets = sorted(
            ((k, v) for k, v in tag_buckets.items() if len(v) >= cluster_min),
            key=lambda pair: (-len(pair[1]), pair[0]),
        )
        claimed_sources: set[str] = set()
        for key, group in ranked_buckets:
            public_group = [s for s in group if s["privacy_scope"] == "public" and s["source_id"] not in claimed_sources]
            if len(public_group) < cluster_min:
                continue
            slug = _slugify_topic(key)
            if slug in topic_by_id or slug in new_topic_queue:
                continue
            try:
                validate_topic_id(slug)
            except WikiError:
                continue
            chosen = public_group[:6]
            sids = [s["source_id"] for s in chosen]
            claimed_sources.update(sids)
            new_topic_queue[slug] = {
                "operation": "synthesize",
                "topic_id": slug,
                "title": key.title() if key.isascii() else key,
                "page_type": "synthesis",
                "triggers": ["EMERGING_CLUSTER"],
                "add_source_ids": sids,
                "reasons": [f"{len(sids)} unlinked sources share topic signal `{key}`"],
                "priority": 30 + len(sids) * 5,
            }

    # Stage 2: Optional AI Semantic Router.
    ai_router_info: dict[str, Any] = {"status": "disabled"}
    if ai_enabled:
        ai_matches, ai_new, ai_router_info = _ai_route_candidates(
            vault,
            topics,
            recent_sources,
            topic_meta=topic_meta,
            backend=backend,
            pi_model=pi_model,
            client=client,
        )
        for row in ai_matches:
            tid = row["topic_id"]
            item = ensure_topic_item(tid)
            if "AI_SEMANTIC_MATCH" not in item["triggers"]:
                item["triggers"].append("AI_SEMANTIC_MATCH")
            for sid in row["source_ids"]:
                if sid not in item["add_source_ids"]:
                    item["add_source_ids"].append(sid)
            item["reasons"].append(f"AI router ({row['conflict_likelihood']} conflict): {row['reason']}")
            boost = {"high": 90, "medium": 60, "low": 35}.get(row["conflict_likelihood"], 35)
            item["priority"] += boost
        if new_topics_enabled:
            for row in ai_new:
                tid = row["topic_id"]
                if tid in new_topic_queue:
                    existing = new_topic_queue[tid]
                    if "AI_SEMANTIC_CLUSTER" not in existing["triggers"]:
                        existing["triggers"].append("AI_SEMANTIC_CLUSTER")
                    existing["reasons"].append(f"AI router: {row['reason']}")
                    existing["priority"] += 40
                else:
                    new_topic_queue[tid] = {
                        "operation": "synthesize",
                        "topic_id": tid,
                        "title": row["title"],
                        "page_type": row["page_type"],
                        "triggers": ["AI_SEMANTIC_CLUSTER"],
                        "add_source_ids": row["source_ids"],
                        "reasons": [f"AI router: {row['reason']}"],
                        "priority": 50 + len(row["source_ids"]) * 5,
                    }

    # Filter cooled-down items and sort by priority.
    candidates: list[dict[str, Any]] = []
    skipped_cooldown: list[dict[str, Any]] = []
    for item in [*queue_by_topic.values(), *new_topic_queue.values()]:
        item["triggers"] = list(dict.fromkeys(item["triggers"]))
        item["add_source_ids"] = sorted(dict.fromkeys(item["add_source_ids"]))
        item["reasons"] = list(dict.fromkeys(item["reasons"]))[:6]
        fp = f"{item['operation']}:{item['topic_id']}:{','.join(item['add_source_ids'])}"
        item["cooldown_key"] = fp
        if _cooldown_active(state, fp, now=current_time, cooldown_hours=cooldown_hours):
            skipped_cooldown.append({"topic_id": item["topic_id"], "operation": item["operation"], "reason": "cooldown"})
            continue
        candidates.append(item)

    candidates.sort(key=lambda row: (-row["priority"], row["operation"], row["topic_id"]))
    return {
        "scanned_at": utc_now_iso(),
        "lookback_days": lookback,
        "published_topics_count": len(topics),
        "recent_sources_count": len(recent_sources),
        "candidates_count": len(candidates),
        "candidates": candidates,
        "skipped_cooldown": skipped_cooldown,
        "ai_router": ai_router_info,
        "trigger_counts": dict(Counter(t for row in candidates for t in row["triggers"])),
    }


def run_auto_dream(
    vault: Vault,
    *,
    max_topics: int | None = None,
    days: int | None = None,
    use_ai_router: bool | None = None,
    include_new_topics: bool | None = None,
    backend: str | None = None,
    pi_model: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    auto_publish: bool = True,
    build_briefing_after: bool = False,
    client: ModelClient | None = None,
    router_client: ModelClient | None = None,
    progress_fn: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Scan Dreaming triggers and autonomously execute up to budget via TransFolio's Runtime."""
    cfg = read_dream_config(vault)
    current_time = now or datetime.now(timezone.utc)
    today_key = current_time.astimezone().date().isoformat()
    state = _read_state(vault)
    daily_used = int(state["daily_counts"].get(today_key, 0))
    daily_limit = int(cfg["max_topics_per_day"])
    run_cap = int(cfg["max_topics_per_run"]) if max_topics is None else max_topics
    remaining_today = max(0, daily_limit - daily_used) if not force else run_cap
    effective_limit = min(max(0, run_cap), remaining_today)

    scan = scan_dream_candidates(
        vault,
        days=days,
        use_ai_router=use_ai_router,
        include_new_topics=include_new_topics,
        backend=backend,
        pi_model=pi_model,
        force=force,
        client=router_client,
        now=current_time,
    )
    if not dry_run:
        atomic_write_json(dream_queue_path(vault), scan)

    selected = scan["candidates"][:effective_limit]
    deferred = scan["candidates"][effective_limit:]

    if dry_run or not selected:
        return {
            "dry_run": dry_run,
            "ran_at": utc_now_iso(),
            "scanned": {
                "candidates_count": scan["candidates_count"],
                "trigger_counts": scan["trigger_counts"],
                "ai_router": scan["ai_router"],
            },
            "budget": {
                "max_topics_per_run": run_cap,
                "daily_used": daily_used,
                "daily_limit": daily_limit,
                "effective_limit": effective_limit,
            },
            "planned": selected,
            "executed": [],
            "failed": [],
            "deferred": [{"topic_id": r["topic_id"], "operation": r["operation"]} for r in deferred],
            "briefing_refreshed": False,
        }

    executed: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for item in selected:
        tid = item["topic_id"]
        op = item["operation"]
        reason_text = "; ".join(item["reasons"])
        try:
            if op == "synthesize":
                res = run_topic_synthesis(
                    vault,
                    tid,
                    item["add_source_ids"],
                    title=item["title"],
                    page_type=item.get("page_type", "synthesis"),
                    focus=reason_text,
                    backend=backend,
                    pi_model=pi_model,
                    client=client,
                    auto_publish=auto_publish,
                    progress_fn=progress_fn,
                )
            else:
                res = run_dream_synthesis(
                    vault,
                    tid,
                    add_source_ids=item["add_source_ids"],
                    reason=reason_text,
                    backend=backend,
                    pi_model=pi_model,
                    client=client,
                    auto_publish=auto_publish,
                    progress_fn=progress_fn,
                )
            executed.append(
                {
                    "topic_id": tid,
                    "operation": op,
                    "triggers": item["triggers"],
                    "status": res.get("status"),
                    "auto_published": bool(res.get("auto_published")),
                    "published_commit": res.get("published_commit"),
                    "revert_command": res.get("revert_command"),
                    "review_md_path": res.get("review_md_path"),
                    "has_conflict": bool((res.get("runtime") or {}).get("has_conflict")),
                    "conflict_reason": (res.get("runtime") or {}).get("conflict_reason", ""),
                }
            )
            state["topic_cooldowns"][item["cooldown_key"]] = utc_now_iso()
            if res.get("status") != "no_changes":
                daily_used += 1
                state["daily_counts"][today_key] = daily_used
        except (WikiError, OSError, ValueError) as exc:
            failed.append(
                {
                    "topic_id": tid,
                    "operation": op,
                    "triggers": item["triggers"],
                    "error_code": exc.error_code if isinstance(exc, WikiError) else "DREAM_FAILED",
                    "message": exc.message if isinstance(exc, WikiError) else str(exc),
                }
            )

    state["recent_runs"] = (
        state["recent_runs"][-29:]
        + [
            {
                "ran_at": utc_now_iso(),
                "executed_count": len(executed),
                "failed_count": len(failed),
                "topics": [r["topic_id"] for r in executed],
            }
        ]
    )
    atomic_write_json(dream_state_path(vault), state)

    briefing_result = None
    if build_briefing_after and any(r.get("auto_published") for r in executed):
        briefing_result = build_briefing(vault, period="daily", include_captured=True, deterministic=True, force=True)

    return {
        "dry_run": False,
        "ran_at": utc_now_iso(),
        "scanned": {
            "candidates_count": scan["candidates_count"],
            "trigger_counts": scan["trigger_counts"],
            "ai_router": scan["ai_router"],
        },
        "budget": {
            "max_topics_per_run": run_cap,
            "daily_used": daily_used,
            "daily_limit": daily_limit,
            "effective_limit": effective_limit,
        },
        "executed": executed,
        "failed": failed,
        "deferred": [{"topic_id": r["topic_id"], "operation": r["operation"]} for r in deferred],
        "briefing_refreshed": briefing_result is not None,
        **({"briefing_path": briefing_result.get("index_path")} if briefing_result else {}),
    }
