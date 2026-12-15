"""Bounded, privacy-aware source triage."""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import CONTRACT_VERSION, __version__
from .chunking import (
    build_triage_window,
    compute_operator_budgets,
    estimate_tokens,
    wrap_untrusted_content,
)
from .errors import ErrorCode, WikiError
from .local_ops import (
    _chat_json,
    _context,
    _route_client,
    rebuild_library_index,
)
from .privacy import effective_source_privacy_by_id
from .sandbox import StagingSandbox
from .vault import (
    Vault,
    read_preferred_language,
    read_vault_config,
    record_local_metric,
    sha256_file,
    utc_now_iso,
)

TRIAGE_SCHEMA_VERSION = 1
TRIAGE_PROMPT_VERSION = "triage-v1"
_SCORE_KEYS = ("relevance", "novelty", "rigor_utility")
_ASSESSMENT_FIELDS = (
    "interests_fingerprint", "evidence_cue", "scores", "overall_score", "decision",
    "section_id", "matched_focus_questions", "one_liner", "archive_reason", "provenance",
)
_TRIAGE_SCHEMA = {
    "type": "object",
    "required": [
        "evidence_cue", *_SCORE_KEYS, "section_id",
        "matched_focus_questions", "one_liner", "archive_reason",
    ],
    "additionalProperties": False,
    "properties": {
        "evidence_cue": {"type": "string"},
        **{key: {"type": "integer", "minimum": 1, "maximum": 5} for key in _SCORE_KEYS},
        "section_id": {"type": ["string", "null"]},
        "matched_focus_questions": {"type": "array", "items": {"type": "string"}},
        "one_liner": {"type": "string"},
        "archive_reason": {"type": ["string", "null"]},
    },
}
DEFAULT_INTERESTS_CONFIG = {"topics": [], "focus_questions": [], "exclude_keywords": [], "skim_score_threshold": 3.0, "deep_score_threshold": 4.0}


def read_interests_config(vault: Vault) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    config = read_vault_config(vault)
    interests = config.get("interests")
    interests = interests if isinstance(interests, dict) else {}
    defaults = dict(DEFAULT_INTERESTS_CONFIG)
    defaults.update({k: v for k, v in interests.items() if k in defaults})
    briefing = config.get("briefing") if isinstance(config.get("briefing"), dict) else {}
    sections = briefing.get("sections", [])
    return defaults, [item for item in sections if isinstance(item, dict)] if isinstance(sections, list) else []


def interests_fingerprint(interests: dict[str, Any], sections: list[dict[str, Any]]) -> str:
    payload = json.dumps({"interests": interests, "sections": sections}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def compute_overall_score(relevance: int, novelty: int, rigor_utility: int) -> float:
    return round(0.4 * relevance + 0.3 * novelty + 0.3 * rigor_utility, 1)


def compute_triage_decision(overall_score: float, *, skim_threshold: float, deep_threshold: float) -> str:
    return "recommend_deep" if overall_score >= deep_threshold else "skim_only" if overall_score >= skim_threshold else "skip"


def _resolve_section_id(candidate: Any, sections: list[dict[str, Any]], search_text: str) -> str | None:
    ids = {str(s.get("id")): s for s in sections if s.get("id")}
    if isinstance(candidate, str) and candidate in ids:
        return candidate
    text = search_text.casefold()
    for section in sections:
        keywords = section.get("keywords", [])
        if isinstance(keywords, list) and any(str(word).casefold() in text for word in keywords if word):
            return str(section["id"])
    return None


def _match_exclude_keyword(texts: list[str], exclude_keywords: list[Any]) -> str | None:
    joined = " ".join(texts).casefold()
    return next((str(word) for word in exclude_keywords if isinstance(word, str) and word and word.casefold() in joined), None)


def _valid_response(data: dict[str, Any]) -> list[str]:
    errors = []
    for key in _SCORE_KEYS:
        val = data.get(key)
        if isinstance(val, bool) or not isinstance(val, int) or val not in range(1, 6):
            errors.append(f"{key} must be an integer from 1 to 5")
    if not isinstance(data.get("one_liner"), str) or not data["one_liner"].strip():
        errors.append("one_liner must be a non-empty string")
    if not isinstance(data.get("evidence_cue"), str) or not data["evidence_cue"].strip():
        errors.append("evidence_cue must be a non-empty string")
    return errors


def _write(vault: Vault, ctx: dict[str, Any], report: dict[str, Any]) -> str:
    with StagingSandbox(vault, ctx["out_dir"]) as box:
        box.write_json("triage.json", report)
        box.commit()
    rebuild_library_index(vault)
    return vault.relpath(ctx["out_dir"] / "triage.json")


def _triage_scores(
    vault: Vault,
    source_id: str,
    *,
    title: str,
    target_language: str,
    privacy: str,
    interests: dict[str, Any],
    sections: list[dict[str, Any]],
    excluded: str | None,
    build_window: Callable[[int], str],
    client: Any,
    hardware_override: Any,
) -> tuple[dict[str, Any], int]:
    report = {
        "interests_fingerprint": interests_fingerprint(interests, sections),
        "provenance": {
            "folio_version": __version__,
            "prompt_version": TRIAGE_PROMPT_VERSION,
            "generated_at": utc_now_iso(),
        },
    }
    if excluded:
        report.update({
            "evidence_cue": "Matched configured exclusion keyword.",
            "scores": dict.fromkeys(_SCORE_KEYS, 1),
            "overall_score": 1.0,
            "decision": "skip",
            "section_id": None,
            "matched_focus_questions": [],
            "one_liner": "Excluded by configured keyword.",
            "archive_reason": f"Matched exclude keyword: {excluded}"[:160],
        })
        report["provenance"]["model_id"] = "deterministic_filter"
        record_local_metric(vault, {
            "task": "triage", "slot": "deterministic", "provider": "local",
            "model": "deterministic_filter", "duration_ms": 0, "chunks": 1,
            "validation_passed": True, "retries": 0, "is_local": True,
        })
        return report, 0

    route = None
    model_id = "unknown"
    passed, retries = False, 0
    started = time.monotonic()
    lease = None
    try:
        route, model, lease = _route_client(vault, "triage", privacy, source_id, client, hardware_override)
        model_id = getattr(model, "model", None) or route.model
        budgets = compute_operator_budgets(route.max_context_tokens)["triage"]
        window = build_window(budgets["input"])
        prompt = (
            "Score each dimension 1/3/5 anchored: 1 weak, 3 ordinary/useful, 5 exceptional. "
            "Reserve 5 strictly for top 10% breakthroughs with reproducible evidence or open code; "
            "score strong standard work as 4. Provide evidence_cue first, then scores and remaining fields. "
            f"Write one_liner (at most 60 characters) and evidence_cue in {target_language}."
        )
        user = json.dumps({
            "topics": interests.get("topics", []),
            "focus_questions": interests.get("focus_questions", []),
            "sections": sections,
            "target_language": target_language,
            "source_window": window,
        }, ensure_ascii=False)
        errors: list[str] = []
        response: dict[str, Any] = {}
        for attempt in range(3):
            retries = attempt
            correction = " Fix these validation errors: " + "; ".join(errors) if errors else ""
            response = _chat_json(
                model, system_prompt=prompt + correction, user_prompt=user, json_schema=_TRIAGE_SCHEMA,
                privacy=privacy, max_tokens=budgets["output"], stage="triage",
                temperature=0.1 if attempt == 1 else 0.0,
            )
            errors = _valid_response(response)
            if not errors:
                break
        if errors:
            raise WikiError(
                ErrorCode.MODEL_FAILED, "Model returned invalid triage data.", stage="triage",
                repair_hints={"stage": "triage", "validation_errors": errors},
            )
        scores = {key: response[key] for key in _SCORE_KEYS}
        overall = compute_overall_score(**scores)
        decision = compute_triage_decision(
            overall, skim_threshold=float(interests["skim_score_threshold"]),
            deep_threshold=float(interests["deep_score_threshold"]),
        )
        allowed = interests.get("focus_questions", [])
        raw_matched = response.get("matched_focus_questions")
        matched = list(dict.fromkeys(q for q in raw_matched if isinstance(q, str) and q in allowed)) if isinstance(raw_matched, list) and isinstance(allowed, list) else []
        report.update({
            "evidence_cue": response["evidence_cue"],
            "scores": scores,
            "overall_score": overall,
            "decision": decision,
            "section_id": _resolve_section_id(response.get("section_id"), sections, f"{title} {window}"),
            "matched_focus_questions": matched,
            "one_liner": " ".join(response["one_liner"].split())[:60],
            "archive_reason": (str(response.get("archive_reason") or "").strip()[:160] or None) if decision == "skip" else None,
        })
        report["provenance"]["model_id"] = model_id
        passed = True
        return report, estimate_tokens(window)
    finally:
        if lease is not None:
            lease.__exit__(None, None, None)
        if route is not None:
            record_local_metric(vault, {
                "task": "triage", "slot": route.slot, "provider": route.provider, "model": model_id,
                "duration_ms": round((time.monotonic() - started) * 1000), "chunks": 1,
                "validation_passed": passed, "retries": retries, "is_local": route.is_local,
            })


def _visuals_hash(ctx: dict[str, Any]) -> str | None:
    visuals = ctx["evidence_path"].parent / "visuals.md"
    return sha256_file(visuals) if visuals.is_file() else ctx["metadata"].get("visuals_sha256")


def _read_triage(path: Path, evidence_hash: str, visuals_hash: str | None) -> dict[str, Any] | None:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(report, dict)
        and isinstance(report.get("scores"), dict)
        and "overall_score" in report
        and isinstance(report.get("decision"), str)
        and report.get("evidence_sha256") == evidence_hash
        and report.get("visuals_sha256") == visuals_hash
    ):
        return report
    return None


def _bind_triage(
    source_id: str, ctx: dict[str, Any], report: dict[str, Any], *,
    privacy: str, visuals_hash: str | None, matched_sub_ids: list[str],
) -> dict[str, Any]:
    return {
        "schema_version": TRIAGE_SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "source_id": source_id,
        "source_version": ctx["version"],
        "evidence_sha256": ctx["evidence_hash"],
        "visuals_sha256": visuals_hash,
        "category": ctx["category"],
        "privacy_scope": privacy,
        "matched_sub_ids": matched_sub_ids,
        **report,
    }


def _triage_result(
    vault: Vault, ctx: dict[str, Any], report: dict[str, Any], *,
    source_id: str, privacy: str, reused: bool, fingerprint: str, window_tokens: int = 0,
) -> dict[str, Any]:
    return {
        "ok": True, "reused": reused, "source_id": source_id, "title": ctx["title"],
        "version": ctx["version"], "privacy_scope": privacy,
        "path": vault.relpath(ctx["out_dir"] / "triage.json"),
        "overall_score": report["overall_score"], "decision": report["decision"], "scores": report["scores"],
        "section_id": report.get("section_id"), "matched_focus_questions": report.get("matched_focus_questions", []),
        "one_liner": report.get("one_liner", ""), "archive_reason": report.get("archive_reason"),
        "interests_stale": report.get("interests_fingerprint") != fingerprint,
        "window_tokens": window_tokens, "triage": report,
    }


def run_triage(vault: Vault, source_id: str, *, version: str | None = None, force: bool = False, matched_sub_ids: list[str] | None = None, client: Any = None, hardware_override: Any = None) -> dict[str, Any]:
    ctx = _context(vault, source_id, version)
    privacy = effective_source_privacy_by_id(vault, source_id)
    interests, sections = read_interests_config(vault)
    fingerprint = interests_fingerprint(interests, sections)
    visuals_path = ctx["evidence_path"].parent / "visuals.md"
    visuals_hash = _visuals_hash(ctx)
    existing_path = vault.checked_path(ctx["out_dir"] / "triage.json")
    existing = None if force else _read_triage(existing_path, ctx["evidence_hash"], visuals_hash)
    if existing:
        return _triage_result(vault, ctx, existing, source_id=source_id, privacy=privacy, reused=True, fingerprint=fingerprint)

    visuals_headings = [
        line for line in visuals_path.read_text(encoding="utf-8").splitlines()
        if re.match(r"^#{1,6}\s+", line)
    ] if visuals_path.is_file() else []

    def build_window(budget: int) -> str:
        return build_triage_window(
            ctx["evidence_text"], kind=ctx["kind"], metadata=ctx["metadata"],
            transcript_data=ctx["transcript_data"], visuals_headings=visuals_headings,
            max_input_tokens=budget,
        )

    preview_window = build_window(2500)
    summary = " ".join(str(ctx["metadata"].get(key, "")) for key in ("summary", "description", "show_notes"))
    excluded = _match_exclude_keyword([ctx["title"], summary, preview_window], interests.get("exclude_keywords", []))
    assessment, window_tokens = _triage_scores(
        vault, source_id, title=ctx["title"], target_language=ctx["target_language"], privacy=privacy,
        interests=interests, sections=sections, excluded=excluded,
        build_window=lambda budget: preview_window if budget >= 2500 else build_window(budget),
        client=client, hardware_override=hardware_override,
    )
    report = _bind_triage(source_id, ctx, assessment, privacy=privacy, visuals_hash=visuals_hash, matched_sub_ids=list(matched_sub_ids or []))
    _write(vault, ctx, report)
    return _triage_result(vault, ctx, report, source_id=source_id, privacy=privacy, reused=False, fingerprint=fingerprint, window_tokens=window_tokens)


def pre_triage_media(vault: Vault, item: dict[str, Any], *, client: Any = None) -> bool:
    """Return true only for an explicit low-relevance media assessment."""
    duration = item.get("duration_seconds")
    description = item.get("description")
    if not isinstance(duration, (int, float)) or not duration >= 900 or not isinstance(description, str):
        return False
    description = " ".join(description.split())
    if len(description) < 120:
        return False
    interests, sections = read_interests_config(vault)
    if not interests["topics"] and not interests["focus_questions"] and not sections:
        return False
    title = item["title"]
    window = wrap_untrusted_content(f"Title: {title}\n\n{description[:6000]}", label="SOURCE_TRIAGE_WINDOW")

    def build_window(budget: int) -> str:
        if estimate_tokens(window) > budget:
            raise WikiError(ErrorCode.INVALID_INPUT, "Media metadata exceeds the local triage budget.")
        return window

    try:
        report, _ = _triage_scores(
            vault, item["source_id"], title=title, target_language=read_preferred_language(vault)[0],
            privacy="local_only", interests=interests, sections=sections, excluded=None,
            build_window=build_window, client=client, hardware_override=None,
        )
        relevance = report["scores"]["relevance"]
        return type(relevance) is int and relevance == 1
    except (WikiError, OSError, TypeError, ValueError):
        return False


def run_arxiv_abstract_triage(
    vault: Vault, item: dict[str, Any], *, matched_sub_ids: list[str],
    client: Any = None, hardware_override: Any = None,
) -> dict[str, Any]:
    """Score an arXiv abstract before creating any source or library artifact."""
    source_id = item["source_id"]
    title = item["title"]
    abstract = " ".join((item.get("abstract") or "").split())
    if not abstract:
        raise WikiError(ErrorCode.INVALID_INPUT, "An arXiv abstract is required for preliminary triage.", stage="triage")
    interests, sections = read_interests_config(vault)
    authors = ", ".join(item.get("authors") or [])
    categories = ", ".join(item.get("categories") or [])
    window = wrap_untrusted_content(
        f"Title: {title}\nAuthors: {authors}\nCategories: {categories}\n\n## Abstract\n{abstract}",
        label="SOURCE_TRIAGE_WINDOW",
    )

    def build_window(budget: int) -> str:
        if estimate_tokens(window) > budget:
            raise WikiError(ErrorCode.INVALID_INPUT, "The complete arXiv abstract exceeds the local triage input budget.", stage="triage")
        return window

    excluded = _match_exclude_keyword([title, authors, categories, abstract], interests.get("exclude_keywords", []))
    assessment, _ = _triage_scores(
        vault, source_id, title=title, target_language=read_preferred_language(vault)[0],
        privacy="local_only", interests=interests, sections=sections, excluded=excluded,
        build_window=build_window, client=client, hardware_override=hardware_override,
    )
    return {
        **assessment,
        "source_id": source_id,
        "abstract_sha256": hashlib.sha256(abstract.encode()).hexdigest(),
        "privacy_scope": effective_source_privacy_by_id(vault, source_id),
        "matched_sub_ids": sorted(set(matched_sub_ids)),
    }


def persist_arxiv_abstract_triage(
    vault: Vault, source_id: str, version: str, report: dict[str, Any], *, matched_sub_ids: list[str],
) -> dict[str, Any]:
    """Bind an accepted abstract assessment to the exact captured evidence."""
    ctx = _context(vault, source_id, version)
    details = ctx["metadata"].get("details")
    abstract = details.get("abstract") if isinstance(details, dict) else None
    captured_abstract = " ".join(abstract.split()) if isinstance(abstract, str) else ""
    if (
        report.get("source_id") != source_id or ctx["kind"] != "paper"
        or report.get("decision") not in {"skim_only", "recommend_deep"}
        or not captured_abstract
        or report.get("abstract_sha256") != hashlib.sha256(captured_abstract.encode()).hexdigest()
    ):
        raise WikiError(ErrorCode.INVALID_INPUT, "Preliminary triage does not match the captured arXiv abstract.", stage="triage")

    privacy = effective_source_privacy_by_id(vault, source_id, version=version)
    visuals_hash = _visuals_hash(ctx)
    existing = _read_triage(vault.checked_path(ctx["out_dir"] / "triage.json"), ctx["evidence_hash"], visuals_hash)
    if existing:
        prior_ids = existing.get("matched_sub_ids") or []
        artifact = {**existing, "matched_sub_ids": sorted(set(prior_ids) | set(matched_sub_ids))}
    else:
        assessment = {key: report[key] for key in _ASSESSMENT_FIELDS}
        artifact = _bind_triage(
            source_id, ctx, assessment, privacy=privacy, visuals_hash=visuals_hash,
            matched_sub_ids=sorted(set(matched_sub_ids)),
        )
    if artifact != existing:
        _write(vault, ctx, artifact)
    interests, sections = read_interests_config(vault)
    return _triage_result(
        vault, ctx, artifact, source_id=source_id, privacy=privacy,
        reused=existing is not None, fingerprint=interests_fingerprint(interests, sections),
    )


def rerank_triage_ties(vault: Vault, triage_items: list[dict[str, Any]], *, top_k: int = 5, tie_threshold: float = 4.7, min_ties: int = 6, client: Any = None, hardware_override: Any = None) -> dict[str, Any]:
    ordered = sorted(triage_items, key=lambda x: (-x.get("overall_score", 0), -x.get("scores", {}).get("relevance", 0), -x.get("scores", {}).get("novelty", 0), -x.get("scores", {}).get("rigor_utility", 0), x.get("source_id", "")))
    tied = [x for x in ordered if x.get("overall_score", 0) >= tie_threshold]
    if len(tied) < min_ties:
        return {"applied": False, "fallback": False, "ranked_source_ids": [x["source_id"] for x in ordered]}
    privacy = "local_only" if any(x.get("privacy_scope") == "local_only" for x in tied) else "public"
    lease = None
    try:
        route, model, lease = _route_client(vault, "triage", privacy, "triage-batch", client, hardware_override)
        items = [{"source_id": x.get("source_id"), "title": str(x.get("title", ""))[:80], "one_liner": str(x.get("one_liner", ""))[:60]} for x in tied]
        while len(items) > 1 and estimate_tokens(json.dumps(items, ensure_ascii=False)) >= 800:
            items.pop()
        response = _chat_json(model, system_prompt="Return ranking_rationale first, then ranked_source_ids containing the same IDs.", user_prompt=json.dumps(items, ensure_ascii=False), json_schema={"type": "object", "required": ["ranking_rationale", "ranked_source_ids"], "properties": {"ranking_rationale": {"type": "string"}, "ranked_source_ids": {"type": "array", "items": {"type": "string"}}}, "additionalProperties": False}, privacy=privacy, max_tokens=300, stage="triage_rerank")
        ids = [x.get("source_id") for x in items]
        proposed = response.get("ranked_source_ids", [])
        id_set = set(ids)
        valid = list(dict.fromkeys(x for x in proposed if isinstance(x, str) and x in id_set)) if isinstance(proposed, list) else []
        reconciled = valid + [x for x in ids if x not in valid]
        rank = {value: i for i, value in enumerate(reconciled)}
        tied.sort(key=lambda x: rank.get(x["source_id"], len(rank) + ordered.index(x)))
        rest = [x for x in ordered if x not in tied]
        return {"applied": True, "fallback": False, "ranking_rationale": response.get("ranking_rationale", ""), "ranked_source_ids": [x["source_id"] for x in (tied + rest)][:max(top_k, len(ordered))]}
    except WikiError as exc:
        if exc.error_code == ErrorCode.PRIVACY_BLOCKED:
            raise
        return {"applied": True, "fallback": True, "ranked_source_ids": [x["source_id"] for x in ordered]}
    except Exception:
        return {"applied": True, "fallback": True, "ranked_source_ids": [x["source_id"] for x in ordered]}
    finally:
        if lease is not None:
            lease.__exit__(None, None, None)


def record_triage(
    vault: Vault,
    source_id: str,
    assessment: dict[str, Any],
    *,
    version: str | None = None,
    model_id: str = "host-agent",
    matched_sub_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Validate and persist a Host-Agent or curated triage verdict without a local LLM."""
    if not isinstance(assessment, dict):
        raise WikiError(ErrorCode.INVALID_INPUT, "Triage record payload must be a JSON object.", stage="triage")
    errors = _valid_response(assessment)
    if errors:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "Invalid triage record payload.",
            stage="triage",
            repair_hints={"stage": "triage", "validation_errors": errors},
        )
    ctx = _context(vault, source_id, version)
    privacy = effective_source_privacy_by_id(vault, source_id, version=ctx["version"])
    interests, sections = read_interests_config(vault)
    fingerprint = interests_fingerprint(interests, sections)
    visuals_hash = _visuals_hash(ctx)

    scores = {key: int(assessment[key]) for key in _SCORE_KEYS}
    overall = compute_overall_score(**scores)
    decision = compute_triage_decision(
        overall,
        skim_threshold=float(interests["skim_score_threshold"]),
        deep_threshold=float(interests["deep_score_threshold"]),
    )
    allowed = interests.get("focus_questions", [])
    raw_matched = assessment.get("matched_focus_questions")
    if isinstance(raw_matched, list):
        if isinstance(allowed, list) and allowed:
            matched = list(dict.fromkeys(q for q in raw_matched if isinstance(q, str) and q in allowed))
        else:
            matched = list(dict.fromkeys(q.strip() for q in raw_matched if isinstance(q, str) and q.strip()))
    else:
        matched = []
    report = {
        "interests_fingerprint": fingerprint,
        "evidence_cue": " ".join(str(assessment["evidence_cue"]).split()),
        "scores": scores,
        "overall_score": overall,
        "decision": decision,
        "section_id": _resolve_section_id(assessment.get("section_id"), sections, f"{ctx['title']} {assessment['one_liner']}"),
        "matched_focus_questions": matched,
        "one_liner": " ".join(str(assessment["one_liner"]).split())[:60],
        "archive_reason": (str(assessment.get("archive_reason") or "").strip()[:160] or None) if decision == "skip" else None,
        "provenance": {
            "folio_version": __version__,
            "prompt_version": TRIAGE_PROMPT_VERSION,
            "generated_at": utc_now_iso(),
            "model_id": (model_id or "host-agent").strip() or "host-agent",
            "source": "host_agent",
        },
    }
    artifact = _bind_triage(
        source_id,
        ctx,
        report,
        privacy=privacy,
        visuals_hash=visuals_hash,
        matched_sub_ids=list(matched_sub_ids or []),
    )
    _write(vault, ctx, artifact)
    return _triage_result(
        vault,
        ctx,
        artifact,
        source_id=source_id,
        privacy=privacy,
        reused=False,
        fingerprint=fingerprint,
    )


def run_triage_batch(vault: Vault, source_ids: list[str], *, force: bool = False, client: Any = None, hardware_override: Any = None) -> dict[str, Any]:
    results = [run_triage(vault, source_id, force=force, client=client, hardware_override=hardware_override) for source_id in dict.fromkeys(source_ids)]
    rerank = rerank_triage_ties(vault, results, client=client, hardware_override=hardware_override)
    return {"ok": True, "count": len(results), "results": results, "rerank": rerank}
