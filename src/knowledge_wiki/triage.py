"""Bounded, privacy-aware source triage."""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

from . import CONTRACT_VERSION, __version__
from .chunking import (
    build_triage_window,
    compute_operator_budgets,
    estimate_tokens,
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
    read_vault_config,
    record_local_metric,
    sha256_file,
    utc_now_iso,
)

TRIAGE_SCHEMA_VERSION = 1
TRIAGE_PROMPT_VERSION = "triage-v1"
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
    for key in ("relevance", "novelty", "rigor_utility"):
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


def run_triage(vault: Vault, source_id: str, *, version: str | None = None, force: bool = False, matched_sub_ids: list[str] | None = None, client: Any = None, hardware_override: Any = None) -> dict[str, Any]:
    ctx = _context(vault, source_id, version)
    privacy = effective_source_privacy_by_id(vault, source_id)
    interests, sections = read_interests_config(vault)
    fingerprint = interests_fingerprint(interests, sections)
    visuals_path = ctx["evidence_path"].parent / "visuals.md"
    visuals_hash = sha256_file(visuals_path) if visuals_path.is_file() else ctx["metadata"].get("visuals_sha256")
    existing_path = ctx["out_dir"] / "triage.json"
    existing = {}
    if existing_path.is_file():
        try:
            existing = json.loads(existing_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
    if not force and isinstance(existing.get("scores"), dict) and "overall_score" in existing and isinstance(existing.get("decision"), str) and existing.get("evidence_sha256") == ctx["evidence_hash"] and existing.get("visuals_sha256") == visuals_hash:
        return {"ok": True, "reused": True, "source_id": source_id, "title": ctx["title"], "version": ctx["version"], "privacy_scope": privacy, "path": vault.relpath(existing_path), "overall_score": existing["overall_score"], "decision": existing["decision"], "scores": existing["scores"], "section_id": existing.get("section_id"), "matched_focus_questions": existing.get("matched_focus_questions", []), "one_liner": existing.get("one_liner", ""), "archive_reason": existing.get("archive_reason"), "interests_stale": existing.get("interests_fingerprint") != fingerprint, "window_tokens": 0, "triage": existing}
    visuals_headings = [line for line in visuals_path.read_text(encoding="utf-8").splitlines() if re.match(r"^#{1,6}\s+", line)] if visuals_path.is_file() else []
    preview_window = build_triage_window(ctx["evidence_text"], kind=ctx["kind"], metadata=ctx["metadata"], transcript_data=ctx["transcript_data"], visuals_headings=visuals_headings, max_input_tokens=2500)
    summary = " ".join(str(ctx["metadata"].get(k, "")) for k in ("summary", "description", "show_notes"))
    excluded = _match_exclude_keyword([ctx["title"], summary, preview_window], interests.get("exclude_keywords", []))
    if excluded:
        scores = {"relevance": 1, "novelty": 1, "rigor_utility": 1}
        report = {"schema_version": TRIAGE_SCHEMA_VERSION, "contract_version": CONTRACT_VERSION, "source_id": source_id, "source_version": ctx["version"], "evidence_sha256": ctx["evidence_hash"], "visuals_sha256": visuals_hash, "category": ctx["category"], "privacy_scope": privacy, "matched_sub_ids": list(matched_sub_ids or []), "interests_fingerprint": fingerprint, "evidence_cue": "Matched configured exclusion keyword.", "scores": scores, "overall_score": 1.0, "decision": "skip", "section_id": None, "matched_focus_questions": [], "one_liner": "Excluded by configured keyword.", "archive_reason": f"Matched exclude keyword: {excluded}"[:160], "provenance": {"folio_version": __version__, "prompt_version": TRIAGE_PROMPT_VERSION, "model_id": "deterministic_filter", "generated_at": utc_now_iso()}}
        path = _write(vault, ctx, report)
        record_local_metric(vault, {"task": "triage", "slot": "deterministic", "provider": "local", "model": "deterministic_filter", "duration_ms": 0, "chunks": 1, "validation_passed": True, "retries": 0, "is_local": True})
        return {"ok": True, "reused": False, "source_id": source_id, "title": ctx["title"], "version": ctx["version"], "privacy_scope": privacy, "path": path, "overall_score": 1.0, "decision": "skip", "scores": scores, "section_id": None, "matched_focus_questions": [], "one_liner": report["one_liner"], "archive_reason": report["archive_reason"], "interests_stale": False, "window_tokens": 0, "triage": report}
    route = None
    model_id = "unknown"
    passed, retries = False, 0
    started = time.monotonic()
    lease = None
    try:
        route, model, lease = _route_client(vault, "triage", privacy, source_id, client, hardware_override)
        model_id = getattr(model, "model", None) or route.model
        budgets = compute_operator_budgets(route.max_context_tokens)["triage"]
        window = preview_window if budgets["input"] >= 2500 else build_triage_window(ctx["evidence_text"], kind=ctx["kind"], metadata=ctx["metadata"], transcript_data=ctx["transcript_data"], visuals_headings=visuals_headings, max_input_tokens=budgets["input"])
        window_tokens = estimate_tokens(window)
        schema = {"type": "object", "required": ["evidence_cue", "relevance", "novelty", "rigor_utility", "section_id", "matched_focus_questions", "one_liner", "archive_reason"], "additionalProperties": False, "properties": {"evidence_cue": {"type": "string"}, "relevance": {"type": "integer", "minimum": 1, "maximum": 5}, "novelty": {"type": "integer", "minimum": 1, "maximum": 5}, "rigor_utility": {"type": "integer", "minimum": 1, "maximum": 5}, "section_id": {"type": ["string", "null"]}, "matched_focus_questions": {"type": "array", "items": {"type": "string"}}, "one_liner": {"type": "string"}, "archive_reason": {"type": ["string", "null"]}}}
        prompt = f"Score each dimension 1/3/5 anchored: 1 weak, 3 ordinary/useful, 5 exceptional. Reserve 5 strictly for top 10% breakthroughs with reproducible evidence or open code; score strong standard work as 4. Provide evidence_cue first, then scores and remaining fields. Write one_liner (at most 60 characters) and evidence_cue in {ctx['target_language']}."
        user = json.dumps({"topics": interests.get("topics", []), "focus_questions": interests.get("focus_questions", []), "sections": sections, "target_language": ctx["target_language"], "source_window": window}, ensure_ascii=False)
        errors: list[str] = []
        response: dict[str, Any] = {}
        for attempt in range(3):
            retries = attempt
            response = _chat_json(model, system_prompt=prompt + (" Fix these validation errors: " + "; ".join(errors) if errors else ""), user_prompt=user, json_schema=schema, privacy=privacy, max_tokens=budgets["output"], stage="triage", temperature=(0.0 if attempt == 0 else 0.1 if attempt == 1 else 0.0))
            errors = _valid_response(response)
            if not errors:
                break
        if errors:
            raise WikiError(ErrorCode.MODEL_FAILED, "Model returned invalid triage data.", stage="triage", repair_hints={"stage": "triage", "validation_errors": errors})
        scores = {key: response[key] for key in ("relevance", "novelty", "rigor_utility")}
        overall = compute_overall_score(**scores)
        decision = compute_triage_decision(overall, skim_threshold=float(interests["skim_score_threshold"]), deep_threshold=float(interests["deep_score_threshold"]))
        allowed = interests.get("focus_questions", [])
        raw_matched = response.get("matched_focus_questions")
        matched = list(dict.fromkeys(q for q in raw_matched if isinstance(q, str) and q in allowed)) if isinstance(raw_matched, list) and isinstance(allowed, list) else []
        search_text = f"{ctx['title']} {window}"
        section_id = _resolve_section_id(response.get("section_id"), sections, search_text)
        one_liner = " ".join(response["one_liner"].split())[:60]
        archive_reason = (str(response.get("archive_reason") or "").strip()[:160] or None) if decision == "skip" else None
        passed = True
        report = {"schema_version": TRIAGE_SCHEMA_VERSION, "contract_version": CONTRACT_VERSION, "source_id": source_id, "source_version": ctx["version"], "evidence_sha256": ctx["evidence_hash"], "visuals_sha256": visuals_hash, "category": ctx["category"], "privacy_scope": privacy, "matched_sub_ids": list(matched_sub_ids or []), "interests_fingerprint": fingerprint, "evidence_cue": response["evidence_cue"], "scores": scores, "overall_score": overall, "decision": decision, "section_id": section_id, "matched_focus_questions": matched, "one_liner": one_liner, "archive_reason": archive_reason, "provenance": {"folio_version": __version__, "prompt_version": TRIAGE_PROMPT_VERSION, "model_id": model_id, "generated_at": utc_now_iso()}}
        path = _write(vault, ctx, report)
        return {"ok": True, "reused": False, "source_id": source_id, "title": ctx["title"], "version": ctx["version"], "privacy_scope": privacy, "path": path, "overall_score": overall, "decision": decision, "scores": scores, "section_id": section_id, "matched_focus_questions": matched, "one_liner": one_liner, "archive_reason": archive_reason, "interests_stale": False, "window_tokens": window_tokens, "triage": report}
    finally:
        if lease is not None:
            lease.__exit__(None, None, None)
        if route is not None:
            record_local_metric(vault, {"task": "triage", "slot": route.slot, "provider": route.provider, "model": model_id, "duration_ms": round((time.monotonic() - started) * 1000), "chunks": 1, "validation_passed": passed, "retries": retries, "is_local": route.is_local})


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


def run_triage_batch(vault: Vault, source_ids: list[str], *, force: bool = False, client: Any = None, hardware_override: Any = None) -> dict[str, Any]:
    results = [run_triage(vault, source_id, force=force, client=client, hardware_override=hardware_override) for source_id in dict.fromkeys(source_ids)]
    rerank = rerank_triage_ties(vault, results, client=client, hardware_override=hardware_override)
    return {"ok": True, "count": len(results), "results": results, "rerank": rerank}
