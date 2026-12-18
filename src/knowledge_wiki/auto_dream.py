"""Two-stage Automatic Dreaming trigger engine (rule scanner + AI semantic router + executor)."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable

from .briefing import build_briefing
from .errors import ErrorCode, WikiError
from .evidence import PAGE_TYPES, parse_frontmatter, validate_topic_id
from .lint import lint_vault
from .model_client import ModelClient
from .privacy import (
    current_model_scope,
    effective_topic_privacy,
    model_context_privacy,
    topic_links_are_local_only,
)
from .proposals import _read_json
from .query import _blob, _relation, list_topics
from .runtime import (
    RUNTIME_BACKENDS,
    chat_with_model_context,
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
    try:
        data = _read_json(path)
    except WikiError as exc:
        if not isinstance(exc.__cause__, FileNotFoundError):
            raise
        data = {}
    daily = data.get("daily_counts", {})
    recent = data.get("recent_runs", [])
    cooldowns = data.get("topic_cooldowns", {})
    if not isinstance(daily, dict) or any(type(count) is not int or count < 0 for count in daily.values()):
        field = "daily_counts"
    elif not isinstance(recent, list) or any(not isinstance(run, dict) for run in recent):
        field = "recent_runs"
    elif not isinstance(cooldowns, dict) or any(
        len(key.split(":", 2)) != 3 or _parse_ts(ts) is None for key, ts in cooldowns.items()
    ):
        field = "topic_cooldowns"
    else:
        return {"daily_counts": daily, "recent_runs": recent, "topic_cooldowns": cooldowns}
    raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid Dreaming state field: {field}.", {"state_path": str(path), "field": field})


def _dream_config(raw: dict[str, Any], **updates: Any) -> dict[str, Any]:
    cfg = raw.get("dream", {})
    if not isinstance(cfg, dict):
        raise WikiError(ErrorCode.INVALID_INPUT, "dream must be an object.")
    current = {**DEFAULT_DREAM_CONFIG, **cfg, **{key: value for key, value in updates.items() if value is not None}}
    for key, default in DEFAULT_DREAM_CONFIG.items():
        value = current[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise WikiError(ErrorCode.INVALID_INPUT, f"{key} must be a boolean.")
        elif type(value) is not int or value < 0:
            raise WikiError(ErrorCode.INVALID_INPUT, f"{key} must be a non-negative integer.")
    if current["min_cluster_size"] < 2:
        raise WikiError(ErrorCode.INVALID_INPUT, "min_cluster_size must be at least 2.")
    return current


def read_dream_config(vault: Vault) -> dict[str, Any]:
    try:
        raw = read_vault_config(vault)
    except ValueError as exc:
        raise WikiError(ErrorCode.VAULT_NOT_INITIALIZED, "Cannot parse vault config.", {"config_path": str(vault.config_path)}) from exc
    return _dream_config(raw)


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
        current = _dream_config(
            raw,
            enabled=enabled,
            max_topics_per_run=max_topics_per_run,
            max_topics_per_day=max_topics_per_day,
            lookback_days=lookback_days,
            use_ai_router=use_ai_router,
            include_new_topics=include_new_topics,
            min_cluster_size=min_cluster_size,
            cooldown_hours=cooldown_hours,
        )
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
    except (ValueError, OverflowError):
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


def _topic_bound_sources(vault: Vault, head: str, topic_id: str) -> tuple[set[str], str]:
    published = _relation(vault, head, topic_id)
    rel_path = vault.checked_path(vault.topic_relations_dir / f"{topic_id}.json")
    try:
        working = _read_json(rel_path)
    except WikiError as exc:
        if not isinstance(exc.__cause__, FileNotFoundError):
            raise
        working = {}
    sids = {
        entry["source_id"]
        for rel in (published, working) for entry in rel.get("sources", [])
        if isinstance(entry, dict) and isinstance(entry.get("source_id"), str)
    }
    page = _blob(vault, head, f"wiki/{topic_id}.md")
    frontmatter = parse_frontmatter(page)[0] if page else {"privacy_scope": "local_only"}
    local_only = (
        not published
        or effective_topic_privacy(vault, published, frontmatter=frontmatter) == "local_only"
        or effective_topic_privacy(vault, working) == "local_only"
        or topic_links_are_local_only(vault, topic_id, head, "", frontmatter=frontmatter)
    )
    return sids, "local_only" if local_only else "public"


def _recent_ready_sources(vault: Vault, *, lookback_days: int, now: datetime) -> list[dict[str, Any]]:
    if not vault.source_registry_dir.is_dir():
        return []
    cutoff = now - timedelta(days=lookback_days) if lookback_days > 0 else None
    results: list[dict[str, Any]] = []
    for reg_file in sorted(vault.source_registry_dir.glob("*.json")):
        sid = reg_file.stem
        brief = load_source_brief(vault, sid, public_model_context=True)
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
    before_route: Callable[[], None] | None = None,
    new_topics_enabled: bool = True,
    head: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    if not sources:
        return [], [], {"status": "skipped", "reason": "no_recent_sources"}

    sources = sources[:30]
    all_bound_sources = {sid for bound, _ in topic_meta.values() for sid in bound}
    unlinked_scopes = Counter(s["privacy_scope"] for s in sources if s["source_id"] not in all_bound_sources)

    def can_match(topic: dict[str, Any], source: dict[str, Any]) -> bool:
        bound, scope = topic_meta[topic["topic_id"]]
        return source["source_id"] not in bound and (scope == "local_only" or source["privacy_scope"] == "public")

    topics = [t for t in topics[:40] if any(can_match(t, s) for s in sources)]
    sources = [
        s for s in sources
        if any(can_match(t, s) for t in topics)
        or (new_topics_enabled and s["source_id"] not in all_bound_sources and unlinked_scopes[s["privacy_scope"]] >= 2)
    ]
    if not sources:
        return [], [], {"status": "skipped", "reason": "no_eligible_inputs"}

    source_ids = {s["source_id"] for s in sources}
    compact_topics = [
        {
            "topic_id": t["topic_id"],
            "title": t.get("title", ""),
            "summary": str(t.get("summary") or "")[:180],
            "tags": t.get("tags") or [],
            "bound_sources": sorted(topic_meta[t["topic_id"]][0] & source_ids),
            "privacy_scope": topic_meta[t["topic_id"]][1],
        }
        for t in topics
    ]
    compact_sources = [
        {
            "source_id": s["source_id"],
            "title": s["title"][:120],
            "tags": s["tags"][:8],
            "one_liner": s["one_liner"][:180],
            "privacy_scope": s["privacy_scope"],
        }
        for s in sources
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

    has_local_only = any(item["privacy_scope"] == "local_only" for item in (*compact_topics, *compact_sources))
    commit = head or vault.git_head()
    has_local_only |= any(
        topic_links_are_local_only(vault, item["topic_id"], commit, "", frontmatter=item) for item in compact_topics
    )
    privacy = "local_only" if has_local_only else model_context_privacy(messages, vault=vault, head=commit)
    try:
        route, active_client = resolve_runtime_client(
            vault, "dream_route", privacy_scope=privacy, backend=backend, pi_model=pi_model,
            client_override=client, timeout_seconds=60.0,
        )
    except WikiError as exc:
        info = {"status": "unavailable", "reason": exc.error_code, "error_code": exc.error_code}
        if actions := (exc.repair_hints or {}).get("suggested_actions"):
            info["suggested_actions"] = actions
        return [], [], info

    if before_route is not None:
        before_route()
    else:
        read_dream_config(vault)
        _read_state(vault)
    try:
        parsed = chat_with_model_context(
            active_client, messages,
            json_schema=_AI_ROUTER_SCHEMA,
            temperature=0.0,
            max_tokens=1200,
            stage="dream_route",
            privacy_scope=privacy,
            current_scope=lambda: current_model_scope(
                vault, ((s["source_id"], s.get("version")) for s in sources),
                ((t["topic_id"], commit) for t in topics),
            ),
            vault=vault, head=commit,
            execution_guard=before_route,
            max_repairs=1,
        )
    except WikiError as exc:
        if exc.stage == "dream_admission":
            raise
        info = {"status": "failed", "reason": exc.error_code, "error_code": exc.error_code}
        if actions := (exc.repair_hints or {}).get("suggested_actions"):
            info["suggested_actions"] = actions
        return [], [], info

    valid_topic_ids = {t["topic_id"] for t in compact_topics}
    source_by_id = {s["source_id"]: s for s in compact_sources}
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
        sids = {sid for sid in (row.get("source_ids") or []) if sid in source_by_id and sid not in all_bound_sources}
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
                "source_ids": sorted(sids),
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
    use_ai_router: bool = False,
    include_new_topics: bool | None = None,
    min_cluster_size: int | None = None,
    backend: str | None = None,
    pi_model: str | None = None,
    force: bool = False,
    client: ModelClient | None = None,
    now: datetime | None = None,
    before_route: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Scan Vault for Dreaming triggers (Stage 1 deterministic rules + optional Stage 2 AI router)."""
    cfg = read_dream_config(vault)
    lookback = cfg["lookback_days"] if days is None else days
    new_topics_enabled = cfg["include_new_topics"] if include_new_topics is None else include_new_topics
    cluster_min = cfg["min_cluster_size"] if min_cluster_size is None else min_cluster_size
    cooldown_hours = 0 if force else int(cfg.get("cooldown_hours", 12))
    current_time = now or datetime.now(timezone.utc)
    state = _read_state(vault)
    cooldowns = [
        key.split(":", 2) for key in state["topic_cooldowns"]
        if _cooldown_active(state, key, now=current_time, cooldown_hours=cooldown_hours)
    ]
    cooled_topics = {topic_id for _, topic_id, _ in cooldowns}

    head = vault.git_head()
    topics = list_topics(vault)
    if vault.git_head() != head:
        raise WikiError(ErrorCode.STALE_BASELINE, "Published topics changed during Dreaming scan. Retry the scan.")
    topic_by_id = {t["topic_id"]: t for t in topics}
    topic_meta = {tid: _topic_bound_sources(vault, head, tid) for tid in topic_by_id}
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
    router_topics = [t for t in topics[:40] if t["topic_id"] not in cooled_topics]
    route_now = use_ai_router
    if route_now and before_route is not None:
        # A cooled emerging cluster can still be unlinked while its proposal awaits review.
        grouped_sources = all_bound_sources | {
            sid for op, _, ids in cooldowns if op == "synthesize" for sid in ids.split(",")
        }
        unlinked_scopes = Counter(
            s["privacy_scope"] for s in recent_sources[:30] if s["source_id"] not in grouped_sources
        )
        can_match = any(
            s["source_id"] not in bound and (privacy == "local_only" or s["privacy_scope"] == "public")
            for bound, privacy in (topic_meta[t["topic_id"]] for t in router_topics)
            for s in recent_sources[:30]
        )
        route_now = can_match or (new_topics_enabled and any(n >= 2 for n in unlinked_scopes.values()))
        if not route_now:
            ai_router_info = {"status": "skipped", "reason": "no_eligible_inputs"}
    if route_now:
        ai_matches, ai_new, ai_router_info = _ai_route_candidates(
            vault,
            router_topics,
            recent_sources,
            topic_meta=topic_meta,
            new_topics_enabled=new_topics_enabled,
            head=head,
            backend=backend,
            pi_model=pi_model,
            client=client,
            before_route=before_route,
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
                if tid in topic_by_id:
                    continue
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
        if item["topic_id"] in cooled_topics:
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
    topic_id: str | None = None,
    days: int | None = None,
    use_ai_router: bool | None = None,
    include_new_topics: bool | None = None,
    backend: str | None = None,
    pi_model: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    auto_publish: bool = False,
    build_briefing_after: bool = False,
    client: ModelClient | None = None,
    router_client: ModelClient | None = None,
    progress_fn: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Scan Dreaming triggers and autonomously execute up to budget via TransFolio's Runtime."""
    from .feed_sync import acquire_sync_lock

    def admission() -> tuple[dict[str, Any], dict[str, Any], datetime]:
        cfg = read_dream_config(vault)
        current_time = now or datetime.now(timezone.utc)
        today = current_time.astimezone().date().isoformat()
        used = _read_state(vault)["daily_counts"].get(today, 0)
        daily = int(cfg["max_topics_per_day"])
        run_cap = int(cfg["max_topics_per_run"])
        if max_topics is not None:
            run_cap = min(run_cap, max_topics)
        if topic_id is not None:
            run_cap = min(run_cap, 1)
        remaining = run_cap if force else max(0, daily - used)
        return cfg, {
            "max_topics_per_run": run_cap,
            "daily_used": used,
            "daily_limit": daily,
            "effective_limit": min(max(0, run_cap), max(0, remaining)),
        }, current_time

    def blocked(cfg: dict[str, Any], budget: dict[str, Any], attempted: int = 0) -> str | None:
        if not cfg["enabled"]:
            return "dream_disabled"
        if budget["effective_limit"] <= 0 or attempted >= budget["max_topics_per_run"]:
            return "budget_exhausted"
        return None

    def check_execution(item: dict[str, Any] | None = None, attempted: int = 0) -> None:
        cfg, budget, current_time = admission()
        reason = blocked(cfg, budget, attempted)
        if reason is None and item is not None and not force:
            state = _read_state(vault)
            hours = int(cfg["cooldown_hours"])
            reason = next((
                "cooldown" for key in state["topic_cooldowns"]
                if key.split(":", 2)[1:2] == [item["topic_id"]]
                and _cooldown_active(state, key, now=current_time, cooldown_hours=hours)
            ), None)
        if reason:
            raise WikiError(ErrorCode.RESOURCE_GUARD_BLOCKED, reason, stage="dream_admission")

    with ExitStack() as lease:
        cfg, budget, current_time = admission()
        skipped_reason = None if dry_run else blocked(cfg, budget)
        if not dry_run and skipped_reason is None:
            lock = vault.checked_path(vault.state_dir / "dream.lock")
            if lease.enter_context(acquire_sync_lock(lock)):
                cfg, budget, current_time = admission()
                skipped_reason = blocked(cfg, budget)
            else:
                skipped_reason = "dream_in_progress"

        result: dict[str, Any] = {
            "dry_run": dry_run,
            "ran_at": utc_now_iso(),
            "scanned": {
                "candidates_count": 0,
                "trigger_counts": {},
                "ai_router": {"status": "disabled"},
            },
            "budget": budget,
            "executed": [],
            "failed": [],
            "deferred": [],
            "briefing_refreshed": False,
        }

        def skipped(reason: str) -> dict[str, Any]:
            if progress_fn:
                progress_fn(f"Dreaming skipped ({reason}).")
            return {**result, "planned": [], "skipped_reason": reason}

        if skipped_reason:
            return skipped(skipped_reason)

        ai_enabled = use_ai_router
        if ai_enabled is None:
            ai_enabled = not dry_run and bool(cfg["use_ai_router"])
        try:
            scan = scan_dream_candidates(
                vault,
                days=days,
                use_ai_router=ai_enabled,
                include_new_topics=include_new_topics,
                backend=backend,
                pi_model=pi_model,
                force=force,
                client=router_client,
                now=current_time,
                before_route=None if dry_run else check_execution,
            )
            result["scanned"] = {
                key: scan[key] for key in ("candidates_count", "trigger_counts", "ai_router")
            }
            candidates = scan["candidates"]
            if topic_id is not None:
                candidates = [item for item in candidates if item["topic_id"] == topic_id]
            if not dry_run:
                cfg, budget, _ = admission()
                result["budget"] = budget
                if reason := blocked(cfg, budget):
                    return skipped(reason)
            selected = candidates[:budget["effective_limit"]]
            result["deferred"] = [
                {"topic_id": item["topic_id"], "operation": item["operation"]}
                for item in candidates[budget["effective_limit"]:]
            ]
            if dry_run:
                return {**result, "planned": selected}
            if not selected:
                if any(topic_id is None or item["topic_id"] == topic_id for item in scan["skipped_cooldown"]):
                    return skipped("cooldown")
                reason = "candidate_unavailable" if topic_id is not None else "no_candidates"
                return skipped(reason)
            with vault.write_lock():
                check_execution()
                atomic_write_json(dream_queue_path(vault), scan)
        except WikiError as exc:
            if exc.stage != "dream_admission":
                raise
            return skipped(exc.message)

        executed: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for attempted, item in enumerate(selected):
            tid = item["topic_id"]
            op = item["operation"]

            guard = partial(check_execution, item, attempted)
            try:
                guard()
                if op == "synthesize":
                    res = run_topic_synthesis(
                        vault,
                        tid,
                        item["add_source_ids"],
                        title=item["title"],
                        page_type=item.get("page_type", "synthesis"),
                        backend=backend,
                        pi_model=pi_model,
                        client=client,
                        auto_publish=auto_publish,
                        progress_fn=progress_fn,
                        execution_guard=guard,
                    )
                else:
                    res = run_dream_synthesis(
                        vault,
                        tid,
                        add_source_ids=item["add_source_ids"],
                        force_revision=True,
                        backend=backend,
                        pi_model=pi_model,
                        client=client,
                        auto_publish=auto_publish,
                        progress_fn=progress_fn,
                        execution_guard=guard,
                    )
                executed.append(
                    {
                        "topic_id": tid,
                        "operation": op,
                        "triggers": item["triggers"],
                        "status": res.get("status"),
                        "auto_published": bool(res.get("auto_published")),
                        "published_commit": res.get("published_commit"),
                        "needs_review": bool(res.get("needs_review")),
                        "revert_command": res.get("revert_command"),
                        "review_md_path": res.get("review_md_path"),
                        "has_conflict": bool((res.get("runtime") or {}).get("has_conflict")),
                        "conflict_reason": (res.get("runtime") or {}).get("conflict_reason", ""),
                    }
                )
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
            else:
                with vault.write_lock():
                    state = _read_state(vault)
                    completed_at = now or datetime.now(timezone.utc)
                    today_key = completed_at.astimezone().date().isoformat()
                    state["topic_cooldowns"][item["cooldown_key"]] = utc_now_iso()
                    if res.get("status") != "no_changes":
                        used = state["daily_counts"].get(today_key, 0) + 1
                        state["daily_counts"][today_key] = used
                        budget["daily_used"] = used
                    atomic_write_json(dream_state_path(vault), state)

        with vault.write_lock():
            state = _read_state(vault)
            state["recent_runs"] = state["recent_runs"][-29:] + [
                {
                    "ran_at": utc_now_iso(),
                    "executed_count": len(executed),
                    "failed_count": len(failed),
                    "topics": [r["topic_id"] for r in executed],
                }
            ]
            atomic_write_json(dream_state_path(vault), state)

        briefing_result = None
        if build_briefing_after and any(r.get("auto_published") for r in executed):
            briefing_result = build_briefing(vault, period="daily", include_captured=True, deterministic=True, force=True)

        return {
            **result,
            "executed": executed,
            "failed": failed,
            "briefing_refreshed": briefing_result is not None,
            **({"briefing_path": briefing_result.get("index_path")} if briefing_result else {}),
        }
