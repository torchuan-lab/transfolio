"""Prepare a deterministic review of a published topic's current evidence."""

from __future__ import annotations

from typing import Any, Iterable

from . import CONTRACT_VERSION
from .errors import ErrorCode, WikiError
from .evidence import (
    _component,
    closest_quote_lines,
    extract_segment_metadata,
    locate_quote_in_text,
    parse_frontmatter,
)
from .proposals import (
    _identifier,
    _json_hash,
    _pending_for_topic,
    _registered_source,
    load_proposal,
    load_snapshot,
    published_baseline,
    read_sealed_files,
    stale_reasons,
)
from .vault import Vault, atomic_write_json, sha256_bytes, utc_now_iso


def _read_current_evidence(vault: Vault, source_id: str) -> tuple[dict[str, Any], str]:
    source = _registered_source(vault, source_id)
    path = vault.root / source["evidence_path"]
    try:
        if not path.is_file():
            raise FileNotFoundError(f"Evidence is missing or is not a regular file: {source['evidence_path']}")
        raw = path.read_bytes()
        if sha256_bytes(raw) != source["sha256"]:
            raise ValueError(f"Evidence SHA-256 does not match its registry: {source['evidence_path']}")
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, ValueError) as exc:
        raise WikiError(ErrorCode.SOURCE_UNAVAILABLE, f"Cannot use evidence for '{source_id}': {exc}",
                        {"source_id": source_id, "evidence_path": source["evidence_path"]}) from exc
    return source, text


def _source_report(
    vault: Vault, published: list[dict[str, Any]], additions: set[str], removals: set[str],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    previous = {source["source_id"]: source for source in published}
    diagnostics, available, texts = {}, [], {}
    for source_id in [*previous, *sorted(additions - previous.keys())]:
        old = previous.get(source_id)
        entry = {"source_id": source_id}
        if old is not None:
            entry.update(old_version=old["version"], old_source_sha256=old["sha256"])
        if source_id in removals:
            entry.update(status="removed", reason="Explicitly removed from the topic.")
        else:
            try:
                current, text = _read_current_evidence(vault, source_id)
            except WikiError as exc:
                if old is None:
                    if exc.error_code == ErrorCode.SOURCE_NOT_FOUND:
                        raise
                    raise WikiError(ErrorCode.SOURCE_UNAVAILABLE, exc.message,
                                    {"source_id": source_id, **exc.repair_hints}) from exc
                entry.update(status="unavailable", reason=exc.message, error_code=ErrorCode.SOURCE_UNAVAILABLE)
            else:
                if old is None:
                    status = "added"
                elif (old["version"], old["sha256"]) == (current["version"], current["sha256"]):
                    status = "unchanged"
                else:
                    status = "updated"
                entry.update(status=status, new_version=current["version"], new_source_sha256=current["sha256"],
                             evidence_path=current["evidence_path"], title=current["title"], kind=current["kind"])
                available.append(current)
                texts[source_id] = text
        diagnostics[source_id] = entry
    return diagnostics, available, texts


def _citation_diagnostic(
    citation: dict[str, Any], source_diagnostics: dict[str, Any], texts: dict[str, str],
) -> dict[str, Any]:
    source_id = citation["source_id"]
    old_lines = [citation["line_start"], citation["line_end"]]
    excerpt = citation["excerpt"]
    diagnostic = {
        "citation_id": citation["citation_id"],
        "old_evidence": {
            key: citation[key] for key in ("source_id", "version", "line_start", "line_end", "excerpt")
        },
    }
    source = source_diagnostics.get(source_id)
    if source is None or source["status"] in {"removed", "unavailable"}:
        removed = source is not None and source["status"] == "removed"
        return {
            **diagnostic, "status": "SOURCE_REMOVED" if removed else "SOURCE_UNAVAILABLE",
            "error_code": ErrorCode.SOURCE_UNAVAILABLE,
            "reason": source["reason"] if source is not None else "Citation source is missing from the published relation.",
        }
    text = texts[source_id]
    lines = text.split("\n")
    location = locate_quote_in_text(text, excerpt)
    if location is None:
        return {
            **diagnostic, "status": "QUOTE_MISSING", "error_code": ErrorCode.QUOTE_MISSING,
            "old_lines": old_lines, "closest_lines": closest_quote_lines(lines, excerpt),
            "new_version": source["new_version"], "new_source_sha256": source["new_source_sha256"],
        }
    start, end = location
    new_lines = [start, end]
    if source["status"] == "unchanged" and new_lines == old_lines:
        return {**diagnostic, "status": "VALID"}
    return {
        **diagnostic, "status": "ANCHOR_SHIFTED", "error_code": ErrorCode.ANCHOR_SHIFTED,
        "old_version": citation["version"], "new_version": source["new_version"], "old_lines": old_lines,
        "new_lines": new_lines, "new_source_sha256": source["new_source_sha256"],
        **extract_segment_metadata(lines[start - 1:end]),
    }


def _store_or_reuse(vault: Vault, snapshot: dict[str, Any]) -> dict[str, Any]:
    topic_id, fingerprint = snapshot["topic_id"], snapshot["dream_fingerprint"]
    # Serialize the scan and write so concurrent preparations share one snapshot.
    with vault.write_lock():
        pending = _pending_for_topic(vault, topic_id)
        reused_pending = None
        for item in pending:
            proposal, path = load_proposal(vault, item["proposal_id"], item["revision"])
            if (
                proposal.get("dream_fingerprint") == fingerprint and proposal.get("operation") == "dream"
                and not stale_reasons(vault, proposal, proposal["target_sources"])
            ):
                try:
                    read_sealed_files(vault, path, proposal)
                except WikiError:
                    continue
                reused_pending = item
                break

        runs = vault.checked_path(vault.runs_dir)
        reused = None
        for directory in sorted(runs.glob("run-*")):
            try:
                previous = load_snapshot(vault, directory.name)
            except WikiError:
                continue
            if previous.get("operation") == "dream" and previous.get("dream_fingerprint") == fingerprint:
                reused = previous
                break
        if reused is None:
            while True:
                run_id = _identifier("run")
                directory = runs / run_id
                try:
                    directory.mkdir()
                    break
                except FileExistsError:
                    continue
            path = directory / "snapshot.json"
            snapshot.update(run_id=run_id, created_at=utc_now_iso())
            snapshot["snapshot_sha256"] = _json_hash(snapshot)
            atomic_write_json(path, snapshot)
        else:
            snapshot = reused
            path = runs / snapshot["run_id"] / "snapshot.json"
        return {
            **snapshot, "snapshot_path": vault.relpath(path), "reused": reused is not None,
            "checked_sources": snapshot["sources"], "existing_pending_proposals": pending,
            "reused_pending_proposal": reused_pending,
        }


def prepare_dream(
    vault: Vault, topic_id: str, *, add_source_ids: Iterable[str] = (), remove_source_ids: Iterable[str] = (), promote_topic_local_only: bool = False,
) -> dict[str, Any]:
    """Diagnose source and citation drift against the published baseline."""
    baseline, page, relation = published_baseline(vault, topic_id, vault.git_head())
    additions = {_component(source_id) for source_id in add_source_ids}
    removals = {_component(source_id) for source_id in remove_source_ids}
    if additions & removals:
        raise WikiError(ErrorCode.INVALID_INPUT, "A source cannot be added and removed in the same run.",
                        {"source_ids": sorted(additions & removals)})

    diagnostics, available, texts = _source_report(vault, relation["sources"], additions, removals)
    from .privacy import assert_topic_ingest_allowed
    target_privacy, promoted = assert_topic_ingest_allowed(vault, topic_id, relation, [s["source_id"] for s in available], is_existing_published=True, existing_frontmatter=parse_frontmatter(page)[0], promote_topic_local_only=promote_topic_local_only)
    citations = [_citation_diagnostic(citation, diagnostics, texts) for citation in relation["verified_citations"]]
    statuses = {entry["status"] for entry in diagnostics.values()}
    if statuses <= {"unchanged"} and all(citation["status"] == "VALID" for citation in citations):
        dream_status = "no_changes"
    elif not available and any(citation["status"] in {"SOURCE_REMOVED", "SOURCE_UNAVAILABLE"} for citation in citations):
        dream_status = "needs_review"
    else:
        dream_status = "revision_needed"

    fingerprint_payload = {
        **baseline, "source_diagnostics": list(diagnostics.values()), "citation_diagnostics": citations,
    }
    title, _ = parse_frontmatter(page)
    snapshot = {
        **fingerprint_payload, "dream_fingerprint": _json_hash({
            **fingerprint_payload, "privacy_scope": target_privacy, "promoted_to_local_only": bool(promoted),
        }),
        "operation": "dream", "title": title["title"], "is_new_topic": False,
        "dream_status": dream_status, "sources": available, "drift_report": citations,
        "contract_version": CONTRACT_VERSION, "model_id": None, "amend_diff": None,
        "privacy_scope": target_privacy,
    }
    if promoted:
        snapshot["promoted_to_local_only"] = True
    return _store_or_reuse(vault, snapshot)
