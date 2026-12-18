"""Prepare ingest snapshots and manage immutable proposal revisions."""

from __future__ import annotations

import difflib
import json
import re
import secrets
import shlex
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import CONTRACT_VERSION
from .errors import ErrorCode, WikiError
from .evidence import (
    _component,
    parse_frontmatter,
    source_evidence_path,
    validate_topic_id,
    verify_candidate_markdown,
)
from .vault import (
    Vault,
    atomic_write_json,
    atomic_write_text,
    check_formal_tree_clean,
    read_git_blob,
    run_git,
    sha256_bytes,
    sha256_file,
    utc_now_iso,
)

_SEAL_FIELDS = (
    "proposal_id", "revision", "topic_id", "base_commit", "target_page_sha256",
    "topic_relation_sha256", "candidate_sha256", "summary_sha256", "target_sources",
)
_BASELINE_FIELDS = ("topic_id", "base_commit", "target_page_sha256", "topic_relation_sha256")
_DREAM_FIELDS = ("dream_fingerprint", "dream_status", "source_diagnostics", "drift_report")
_REVERT_FIELDS = (
    "reverted_commit", "parent_commit", "revert_action", "restored_relation_sha256",
    "subsequent_commits", "warnings", "reason",
)


def _identifier(prefix: str) -> str:
    stamp = utc_now_iso().replace("-", "").replace(":", "")
    return f"{prefix}-{stamp}-{secrets.token_hex(2)}"


def _named_dir(vault: Vault, parent: Path, identifier: str, prefix: str) -> Path:
    if not identifier.startswith(prefix) or not re.fullmatch(r"[a-zA-Z0-9-]+", identifier):
        raise WikiError(ErrorCode.SCOPE_VIOLATION, f"Invalid identifier: {identifier!r}")
    return vault.checked_path(parent / identifier)


def _read_json(path: Path, *, missing_code: str = ErrorCode.INVALID_INPUT) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
    except FileNotFoundError as exc:
        raise WikiError(missing_code, f"Artifact not found: {path}") from exc
    except (OSError, ValueError) as exc:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Cannot read JSON artifact: {path}") from exc
    return data


def _json_hash(data: dict[str, Any]) -> str:
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256_bytes(canonical.encode("utf-8"))


def calculate_seal(proposal: dict[str, Any], candidate: str, summary: str) -> str:
    operation = proposal.get("operation")
    extra_fields = ("operation", "verified_citations") if operation is not None else ()
    if operation == "dream":
        extra_fields += _DREAM_FIELDS
    elif operation == "revert":
        extra_fields += _REVERT_FIELDS
    return _json_hash({
        **{field: proposal[field] for field in _SEAL_FIELDS if field not in {"candidate_sha256", "summary_sha256"}},
        **{field: proposal[field] for field in extra_fields},
        "candidate_sha256": sha256_bytes(candidate.encode("utf-8")),
        "summary_sha256": sha256_bytes(summary.encode("utf-8")),
    })


def topic_paths(vault: Vault, topic_id: str) -> tuple[Path, Path]:
    validate_topic_id(topic_id)
    return (
        vault.checked_path(vault.wiki_dir / f"{topic_id}.md"),
        vault.checked_path(vault.topic_relations_dir / f"{topic_id}.json"),
    )


def _hash_if_present(path: Path) -> str | None:
    return sha256_file(path) if path.is_file() else None


def _registered_source(vault: Vault, source_id: str) -> dict[str, Any]:
    registry_path = vault.checked_path(vault.source_registry_dir / f"{_component(source_id)}.json")
    registry = _read_json(registry_path, missing_code=ErrorCode.SOURCE_NOT_FOUND)
    version = registry.get("current_version")
    versions = registry.get("versions")
    record = next(
        (entry for entry in versions if isinstance(entry, dict) and entry.get("version") == version), {},
    ) if isinstance(versions, list) else {}
    digest = registry.get("current_sha256")
    if (registry.get("status") != "ready" or not isinstance(version, str) or not version
            or not isinstance(digest, str) or not digest or digest != record.get("sha256")):
        raise WikiError(ErrorCode.SOURCE_UNAVAILABLE, f"Source '{source_id}' has no ready, registered evidence.")
    path = source_evidence_path(vault, source_id, version)
    return {
        "source_id": source_id, "version": version, "sha256": digest, "evidence_path": vault.relpath(path),
        "title": registry.get("title"), "kind": registry.get("kind"),
    }


def _current_source(vault: Vault, source_id: str) -> dict[str, Any]:
    source = _registered_source(vault, source_id)
    path = vault.root / source["evidence_path"]
    try:
        digest = _hash_if_present(path)
    except OSError:
        digest = None
    if digest != source["sha256"]:
        raise WikiError(
            ErrorCode.SOURCE_UNAVAILABLE, f"Source '{source_id}' evidence does not match its registry.",
            {"source_id": source_id, "evidence_path": vault.relpath(path)},
        )
    return source


def _revisions(vault: Vault, directory: Path) -> list[int]:
    return sorted(
        int(path.name) for path in directory.iterdir()
        if re.fullmatch(r"[1-9][0-9]*", path.name) and vault.checked_path(path / "proposal.json").is_file()
    )


def _pending_for_topic(vault: Vault, topic_id: str) -> list[dict[str, Any]]:
    pending = []
    vault.checked_path(vault.reviews_dir)
    for directory in sorted(vault.reviews_dir.glob(f"prop-{topic_id}-*")):
        if not vault.checked_path(directory).is_dir():
            continue
        for revision in _revisions(vault, directory):
            proposal, path = load_proposal(vault, directory.name, revision)
            if proposal["topic_id"] == topic_id and proposal["status"] == "pending":
                pending.append({
                    "proposal_id": directory.name, "revision": revision, "seal_sha256": proposal["seal_sha256"],
                    "review_md_path": vault.relpath(path.parent / "review.md"),
                })
    return pending


def _new_proposal_dir(vault: Vault, topic_id: str) -> Path:
    while True:
        parent = _named_dir(vault, vault.reviews_dir, _identifier(f"prop-{topic_id}"), "prop-")
        if not parent.exists():
            return parent


def load_snapshot(vault: Vault, run_id: str) -> dict[str, Any]:
    directory = _named_dir(vault, vault.runs_dir, run_id, "run-")
    snapshot = _read_json(vault.checked_path(directory / "snapshot.json"))
    snapshot_hash = snapshot.pop("snapshot_sha256", None)
    if snapshot.get("run_id") != run_id or snapshot_hash != _json_hash(snapshot):
        raise WikiError(ErrorCode.STALE_BASELINE, "The snapshot changed. Run folio prepare again.",
                        {"stale_reasons": ["snapshot_sha256 changed"]})
    return {**snapshot, "snapshot_sha256": snapshot_hash}


def _decode_relation(raw: bytes, path: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict) or any(
            not isinstance(parsed.get(key), list) for key in ("sources", "verified_citations")
        ):
            raise ValueError("Expected a topic relation with sources and verified citations.")
    except ValueError as exc:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid published topic relation: {path}") from exc
    return parsed


def _topic_blobs(vault: Vault, topic_id: str, commit: str) -> tuple[bytes | None, bytes | None]:
    validate_topic_id(topic_id)
    return (
        read_git_blob(vault, commit, f"wiki/{topic_id}.md"),
        read_git_blob(vault, commit, f".knowledge-wiki/topics/{topic_id}.json"),
    )


def published_baseline(vault: Vault, topic_id: str, head: str) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Read a published topic and its baseline hashes directly from one Git commit."""
    page, relation = _topic_blobs(vault, topic_id, head)
    if page is None or relation is None:
        raise WikiError(ErrorCode.SOURCE_NOT_FOUND, f"Published page and relation for '{topic_id}' are required.")
    baseline = {
        "topic_id": topic_id, "base_commit": head,
        "target_page_sha256": sha256_bytes(page), "topic_relation_sha256": sha256_bytes(relation),
    }
    return baseline, page.decode("utf-8"), _decode_relation(relation, f".knowledge-wiki/topics/{topic_id}.json")


def prepare_ingest(vault: Vault, topic_id: str, source_ids: list[str], *, title: str | None = None, promote_topic_local_only: bool = False) -> dict[str, Any]:
    """Record the source bindings and formal baseline for one ingest run."""
    page, relation_path = topic_paths(vault, topic_id)
    base_commit = vault.git_head()
    if not source_ids:
        raise WikiError(ErrorCode.INVALID_INPUT, "Prepare requires at least one source.", {"option": "--source"})
    relation = _read_json(relation_path) if relation_path.is_file() else {}
    frontmatter = None
    if page.is_file():
        frontmatter, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
        title = title or frontmatter["title"]
    elif not title or not title.strip():
        raise WikiError(ErrorCode.INVALID_INPUT, "A new topic requires a title.", {"option": "--title"})

    existing = [source["source_id"] for source in relation.get("sources", [])]
    sources = [_current_source(vault, source_id) for source_id in dict.fromkeys([*existing, *source_ids])]
    from .privacy import assert_topic_ingest_allowed
    target_privacy, promoted = assert_topic_ingest_allowed(vault, topic_id, relation, [s["source_id"] for s in sources], is_existing_published=page.is_file(), existing_frontmatter=frontmatter, promote_topic_local_only=promote_topic_local_only)
    pending = _pending_for_topic(vault, topic_id)
    runs_dir = vault.checked_path(vault.runs_dir)
    while True:
        run_id = _identifier("run")
        directory = runs_dir / run_id
        try:
            directory.mkdir(parents=True)
            break
        except FileExistsError:
            continue
    snapshot_path = directory / "snapshot.json"
    snapshot = {
        "run_id": run_id, "operation": "ingest", "topic_id": topic_id, "title": title,
        "is_new_topic": not page.is_file(), "base_commit": base_commit,
        "target_page_sha256": _hash_if_present(page), "topic_relation_sha256": _hash_if_present(relation_path),
        "sources": sources, "contract_version": CONTRACT_VERSION, "created_at": utc_now_iso(),
        "model_id": None, "amend_diff": None, "existing_pending_proposals": pending,
        "privacy_scope": target_privacy,
    }
    if promoted:
        snapshot["promoted_to_local_only"] = True
    snapshot["snapshot_sha256"] = _json_hash(snapshot)
    atomic_write_json(snapshot_path, snapshot)
    return {**snapshot, "snapshot_path": vault.relpath(snapshot_path)}


def stale_reasons(vault: Vault, baseline: dict[str, Any], sources: list[dict[str, Any]]) -> list[str]:
    page, relation = topic_paths(vault, baseline["topic_id"])
    reasons = []
    if vault.git_head() != baseline["base_commit"]:
        reasons.append("base_commit changed")
    if _hash_if_present(page) != baseline["target_page_sha256"]:
        reasons.append("target_page_sha256 changed")
    if _hash_if_present(relation) != baseline["topic_relation_sha256"]:
        reasons.append("topic_relation_sha256 changed")
    for source in sources:
        path = source_evidence_path(vault, source["source_id"], source["version"])
        try:
            digest = _hash_if_present(path)
        except OSError:
            digest = None
        if digest != source["sha256"]:
            reasons.append(f"evidence_sha256 changed: {source['source_id']} ({source['version']})")
        elif baseline.get("operation") == "dream":
            try:
                current = _registered_source(vault, source["source_id"])
            except WikiError:
                reasons.append(f"current evidence unavailable: {source['source_id']}")
            else:
                if (current["version"], current["sha256"]) != (source["version"], source["sha256"]):
                    reasons.append(f"current evidence version changed: {source['source_id']}")
    return reasons


def require_fresh(vault: Vault, baseline: dict[str, Any], sources: list[dict[str, Any]]) -> None:
    reasons = stale_reasons(vault, baseline, sources)
    if reasons:
        raise WikiError(
            ErrorCode.STALE_BASELINE, "The baseline changed. Run folio prepare again.",
            {"stale_reasons": reasons},
        )


def _read_markdown(vault: Vault, path: Path, *, error_code: str = ErrorCode.INVALID_INPUT) -> str:
    path = Path(path).expanduser()
    path = vault.checked_path(path if path.is_absolute() else vault.root / path)
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise WikiError(error_code, f"Cannot read UTF-8 Markdown: {path}") from exc


def _diff(before: str, after: str, before_name: str, after_name: str) -> str:
    return "\n".join(difflib.unified_diff(before.splitlines(), after.splitlines(), before_name, after_name, lineterm=""))


def _code_block(text: str) -> str:
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    return f"{fence}diff\n{text}\n{fence}"


def _dream_review(proposal: dict[str, Any]) -> list[str]:
    lines = ["", "## Dreaming drift diagnostics", "", f"Status: `{proposal['dream_status']}`", "", "### Sources", ""]
    for source in proposal["source_diagnostics"]:
        detail = source.get("reason", "")
        if source["status"] == "updated":
            detail = f"{source['old_version']} → {source['new_version']}"
        lines.append(f"- `{source['source_id']}` — `{source['status']}`" + (f" ({detail})" if detail else ""))
    lines.extend(["", "### Previously published citations", ""])
    for citation in proposal["drift_report"]:
        evidence = citation["old_evidence"]
        start, end = evidence["line_start"], evidence["line_end"]
        lines.append(
            f"- [{citation['citation_id']}] `{evidence['source_id']}` — `{citation['status']}` "
            f"(previous lines {start}–{end})"
        )
        if citation["status"] != "VALID":
            lines.append(f"  - Previous excerpt: {evidence['excerpt']}")
        if "new_lines" in citation:
            start, end = citation["new_lines"]
            lines.append(f"  - Current version `{citation['new_version']}`, lines {start}–{end}")
        if "timestamp_start" in citation:
            lines.append(f"  - Transcript: {citation['timestamp_start']}–{citation['timestamp_end']}")
        if "reason" in citation:
            lines.append(f"  - {citation['reason']}")
        for match in citation.get("closest_lines", []):
            lines.append(f"  - Nearby line {match['line']}: {match['preview']}")
    return lines


def _review_markdown(vault: Vault, proposal: dict[str, Any], candidate: str, summary: str) -> str:
    topic_id = proposal["topic_id"]
    proposal_id = proposal["proposal_id"]
    revision = proposal["revision"]
    seal = proposal["seal_sha256"]
    page, _ = topic_paths(vault, topic_id)
    old = _read_markdown(vault, page) if page.is_file() else ""
    deleting = proposal.get("revert_action") == "delete_page"
    formal_diff = _diff(old, candidate, f"wiki/{topic_id}.md", "/dev/null" if deleting else "candidate.md")
    command = shlex.join(["folio", "--vault", str(vault.root), "publish", proposal_id, "--revision", str(revision), "--seal", seal])
    sections = [
        f"# Review {topic_id}", f"- proposal_id: `{proposal_id}`", f"- revision: `{revision}`",
        f"- seal_sha256: `{seal}`", "", "## Publish command", "", f"```bash\n{command}\n```",
        "", "## Change summary", "", summary.rstrip(), "", "## Diff against the published page", "",
        _code_block(formal_diff),
    ]
    if proposal.get("operation") == "dream":
        sections.extend(_dream_review(proposal))
    elif proposal.get("operation") == "revert":
        sections.extend(["", "## Revert details", "", f"- Reverted commit: `{proposal['reverted_commit']}`",
                         f"- Restore from commit: `{proposal['parent_commit']}`",
                         f"- Action: `{proposal['revert_action']}`"])
        if proposal["subsequent_commits"]:
            sections.extend(["", "Warning: Later commits modified this topic. Review the diff against the current page.",
                             "", "Subsequent commits:", ""])
            sections.extend(f"- `{commit}`" for commit in proposal["subsequent_commits"])
        if proposal["warnings"]:
            sections.extend(["", "Historical evidence warnings:", ""])
            sections.extend(f"- {warning['reason']}" for warning in proposal["warnings"])
    sections.extend(["", "## Verified evidence", "", "| Citation | Evidence | Lines | Timestamps | Verbatim excerpt |",
                     "| --- | --- | --- | --- | --- |"])
    for citation in proposal["verified_citations"]:
        path = citation["evidence_path"].removesuffix(".md")
        evidence_link = f"[[{path}\\|{citation['source_id']}]]"
        lines = f"{citation['line_start']}-{citation['line_end']}"
        timestamps = ""
        if "timestamp_start" in citation:
            timestamps = f"{citation['timestamp_start']} - {citation['timestamp_end']}"
        excerpt = citation["excerpt"].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        excerpt = excerpt.replace("|", "&#124;").replace("[", "&#91;").replace("]", "&#93;")
        sections.append(f"| [{citation['citation_id']}] | {evidence_link} | {lines} | {timestamps} | {excerpt} |")
    sections.extend(["", "## Candidate", "", "_This proposal deletes the published page._" if deleting else candidate])
    return "\n".join(sections)


def _extract_title_from_candidate(candidate: str, fallback: str) -> str:
    if not candidate.strip():
        return fallback
    try:
        frontmatter, _ = parse_frontmatter(candidate)
        title = str(frontmatter.get("title") or "").strip()
        if title:
            return title
    except WikiError:
        pass
    return fallback


def build_review_card(
    vault: Vault,
    proposal: dict[str, Any],
    *,
    review_md_path: str,
    candidate: str,
    summary: str,
    stale: bool = False,
    stale_reasons_list: list[str] | None = None,
) -> dict[str, Any]:
    """Build a human-friendly review card payload for interactive approval UX."""
    operation = str(proposal.get("operation") or "ingest")
    topic_id = str(proposal["topic_id"])
    title = _extract_title_from_candidate(candidate, topic_id)
    is_new_topic = proposal.get("target_page_sha256") is None and operation != "revert"
    status = str(proposal.get("status") or "pending")
    seal = str(proposal.get("seal_sha256") or "")
    reasons = list(stale_reasons_list or [])

    warnings: list[str] = []
    if stale:
        warnings.append(f"基线已变更（{'; '.join(reasons)}），请重新 prepare 后再封存。")
    if operation == "revert":
        if proposal.get("revert_action") == "delete_page":
            warnings.append("高危提示：批准此撤回提案将删除当前已发布的正式主题页（历史提交仍保留在 Git 中）。")
        subsequent = proposal.get("subsequent_commits") or []
        if subsequent:
            warnings.append(f"后续已有 {len(subsequent)} 个提交修改过本主题，请先在 review.md 核对差异。")
        for w in proposal.get("warnings") or []:
            if isinstance(w, dict) and w.get("reason"):
                warnings.append(str(w["reason"]))
    elif operation == "dream" and proposal.get("dream_status"):
        warnings.append(f"Dreaming 诊断状态：{proposal['dream_status']}")

    citations_preview: list[dict[str, Any]] = []
    for c in (proposal.get("verified_citations") or [])[:6]:
        excerpt = str(c.get("excerpt") or "").strip()
        if len(excerpt) > 160:
            excerpt = excerpt[:157] + "..."
        item: dict[str, Any] = {
            "citation_id": c.get("citation_id"),
            "source_id": c.get("source_id"),
            "version": c.get("version"),
            "lines": f"L{c.get('line_start')}-L{c.get('line_end')}" if c.get("line_start") != c.get("line_end") else f"L{c.get('line_start')}",
            "evidence_path": c.get("evidence_path"),
            "excerpt": excerpt,
        }
        if c.get("timestamp_start"):
            item["timestamp"] = f"{c['timestamp_start']} - {c['timestamp_end']}"
        citations_preview.append(item)

    if status != "pending":
        actions: list[dict[str, str]] = []
    elif stale:
        actions = [
            {"key": "1", "action": "reprepare", "label": "重新 prepare 生成基于最新基线的提案"},
            {"key": "2", "action": "reject", "label": "放弃此过期提案"},
        ]
    elif operation == "revert":
        actions = [
            {"key": "1", "action": "approve", "label": "批准并执行撤回（生成新的 Git 撤回提交）"},
            {"key": "2", "action": "reject", "label": "取消撤回并保留当前正式页"},
        ]
    else:
        actions = [
            {"key": "1", "action": "approve", "label": "批准并发布（写入正式 wiki/ 并提交 Git）"},
            {"key": "2", "action": "amend", "label": "提出修改意见（生成下一修订版再次确认）"},
            {"key": "3", "action": "reject", "label": "拒绝并放弃"},
        ]

    summary_lines = [line.strip() for line in summary.strip().splitlines() if line.strip()]
    return {
        "topic_id": topic_id,
        "title": title,
        "operation": operation,
        "is_new_topic": is_new_topic,
        "revert_action": proposal.get("revert_action"),
        "proposal_id": proposal["proposal_id"],
        "revision": proposal["revision"],
        "status": status,
        "stale": stale,
        "stale_reasons": reasons,
        "source_count": len(proposal.get("target_sources") or []),
        "citation_count": len(proposal.get("verified_citations") or []),
        "summary_excerpt": "\n".join(summary_lines[:8]),
        "citations_preview": citations_preview,
        "warnings": warnings,
        "review_md_path": review_md_path,
        "seal_short": seal[:12],
        "seal_sha256": seal,
        "actions": actions,
    }


def _store_revision(
    vault: Vault, directory: Path, proposal: dict[str, Any], candidate: str, summary: str,
    *, previous: tuple[Path, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    directory.parent.mkdir(parents=True, exist_ok=True)
    review = _review_markdown(vault, proposal, candidate, summary)
    with TemporaryDirectory(prefix=".revision-", dir=directory.parent) as tmp:
        staged = Path(tmp) / "revision"
        atomic_write_text(staged / "candidate.md", candidate)
        atomic_write_text(staged / "summary.md", summary)
        atomic_write_json(staged / "proposal.json", proposal)
        atomic_write_text(staged / "review.md", review)
        staged.rename(directory)
    if previous:
        path, old = previous
        atomic_write_json(path, {**old, "status": "superseded"})
    review_rel = vault.relpath(directory / "review.md")
    card = build_review_card(
        vault,
        proposal,
        review_md_path=review_rel,
        candidate=candidate,
        summary=summary,
        stale=False,
        stale_reasons_list=[],
    )
    return {**proposal, "review_md_path": review_rel, "review_card": card}


def _revision(
    vault: Vault, draft: dict[str, Any], proposal_id: str, revision: int, candidate: str, summary: str,
    *, model_id: str | None, amend_diff: str | None = None,
) -> dict[str, Any]:
    citations = verify_candidate_markdown(vault, draft["topic_id"], candidate, draft["sources"])
    proposal = {
        **{field: draft[field] for field in _BASELINE_FIELDS},
        "proposal_id": proposal_id, "revision": revision, "status": "pending", "run_id": draft["run_id"],
        "snapshot_sha256": draft["snapshot_sha256"], "target_sources": draft["sources"],
        "candidate_sha256": sha256_bytes(candidate.encode("utf-8")),
        "summary_sha256": sha256_bytes(summary.encode("utf-8")), "verified_citations": citations,
        "contract_version": CONTRACT_VERSION, "model_id": model_id, "amend_diff": amend_diff, "sealed_at": utc_now_iso(),
    }
    if draft.get("operation") == "dream":
        proposal.update(operation="dream", **{field: draft[field] for field in _DREAM_FIELDS})
    proposal["seal_sha256"] = calculate_seal(proposal, candidate, summary)
    return proposal


def seal_proposal(
    vault: Vault, run_id: str, candidate_path: Path, summary_path: Path, *, model_id: str | None = None,
) -> dict[str, Any]:
    """Verify and seal an ingest or Dreaming candidate against its prepared snapshot."""
    with vault.write_lock():
        check_formal_tree_clean(vault)
        snapshot = load_snapshot(vault, run_id)
        require_fresh(vault, snapshot, snapshot["sources"])
        is_dream = snapshot["operation"] == "dream"
        if is_dream and snapshot["dream_status"] == "needs_review" and not snapshot["sources"]:
            raise WikiError(
                ErrorCode.SOURCE_UNAVAILABLE, "No available evidence remains. The published page is preserved.",
                {"citation_diagnostics": snapshot["citation_diagnostics"]},
            )
        candidate = _read_markdown(vault, candidate_path)
        summary = _read_markdown(vault, summary_path)
        parent = _new_proposal_dir(vault, snapshot["topic_id"])
        existing_pending = _pending_for_topic(vault, snapshot["topic_id"])
        proposal = _revision(vault, snapshot, parent.name, 1, candidate, summary, model_id=model_id)
        if snapshot.get("privacy_scope"):
            proposal["privacy_scope"] = snapshot["privacy_scope"]
        if is_dream:
            _, published, relation = published_baseline(vault, snapshot["topic_id"], snapshot["base_commit"])
            if (candidate, proposal["target_sources"], proposal["verified_citations"]) == (
                published, relation["sources"], relation["verified_citations"],
            ):
                return {
                    "status": "no_changes", "topic_id": snapshot["topic_id"], "run_id": run_id,
                    "checked_sources": snapshot["sources"], "verified_citations": proposal["verified_citations"],
                    "drift_report": snapshot["drift_report"],
                }
        stored = _store_revision(vault, parent / "1", proposal, candidate, summary)
        return {**stored, "existing_pending_proposals": existing_pending}


def load_proposal(vault: Vault, proposal_id: str, revision: int) -> tuple[dict[str, Any], Path]:
    if type(revision) is not int or revision < 1:
        raise WikiError(ErrorCode.INVALID_INPUT, "Revision must be a positive integer.")
    directory = _named_dir(vault, vault.reviews_dir, proposal_id, "prop-")
    path = vault.checked_path(directory / str(revision) / "proposal.json")
    proposal = _read_json(path)
    if proposal.get("proposal_id") != proposal_id or proposal.get("revision") != revision:
        raise WikiError(ErrorCode.SEAL_MISMATCH, "Proposal identity differs from its revision path.")
    # The new revision may be active even if updating the previous status was interrupted.
    if proposal.get("status") == "pending" and any(newer > revision for newer in _revisions(vault, directory)):
        proposal["status"] = "superseded"
    return proposal, path


def require_pending(proposal: dict[str, Any]) -> None:
    if proposal["status"] != "pending":
        raise WikiError(ErrorCode.INVALID_INPUT, "Only a pending revision can be changed.", {"status": proposal["status"]})


def read_sealed_files(vault: Vault, path: Path, proposal: dict[str, Any]) -> tuple[str, str]:
    candidate = _read_markdown(vault, path.parent / "candidate.md", error_code=ErrorCode.SEAL_MISMATCH)
    summary = _read_markdown(vault, path.parent / "summary.md", error_code=ErrorCode.SEAL_MISMATCH)
    try:
        valid = (
            proposal["candidate_sha256"] == sha256_bytes(candidate.encode("utf-8"))
            and proposal["summary_sha256"] == sha256_bytes(summary.encode("utf-8"))
            and calculate_seal(proposal, candidate, summary) == proposal["seal_sha256"]
        )
    except KeyError as exc:
        raise WikiError(ErrorCode.SEAL_MISMATCH, "Proposal seal fields are incomplete.") from exc
    if not valid:
        raise WikiError(ErrorCode.SEAL_MISMATCH, "The sealed proposal artifacts or baseline metadata changed.")
    return candidate, summary


def review_proposal(vault: Vault, proposal_id: str, *, revision: int | None = None) -> dict[str, Any]:
    """Read a sealed revision and describe any changes to its baseline."""
    directory = _named_dir(vault, vault.reviews_dir, proposal_id, "prop-")
    revisions = _revisions(vault, directory) if directory.is_dir() else []
    if not revisions:
        raise WikiError(ErrorCode.INVALID_INPUT, f"No revisions found for proposal '{proposal_id}'.")
    proposal, path = load_proposal(vault, proposal_id, revision if revision is not None else revisions[-1])
    sources = [] if proposal.get("operation") == "revert" else proposal["target_sources"]
    reasons = stale_reasons(vault, proposal, sources)
    review_rel = vault.relpath(vault.checked_path(path.parent / "review.md"))
    cand_path = vault.checked_path(path.parent / "candidate.md")
    sum_path = vault.checked_path(path.parent / "summary.md")
    candidate = cand_path.read_text(encoding="utf-8", errors="replace") if cand_path.is_file() else ""
    summary = sum_path.read_text(encoding="utf-8", errors="replace") if sum_path.is_file() else ""
    card = build_review_card(
        vault,
        proposal,
        review_md_path=review_rel,
        candidate=candidate,
        summary=summary,
        stale=bool(reasons),
        stale_reasons_list=reasons,
    )
    return {
        **proposal, "stale": bool(reasons), "stale_reasons": reasons, "all_revisions": revisions,
        "review_md_path": review_rel, "review_card": card,
    }


def list_proposals(
    vault: Vault,
    *,
    status: str = "pending",
    topic_id: str | None = None,
) -> list[dict[str, Any]]:
    """List proposals across the Vault without taking a write lock or mutating any files."""
    allowed_statuses = {"pending", "published", "rejected", "superseded", "all"}
    if status not in allowed_statuses:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Unsupported proposal status filter: {status}",
            repair_hints={"allowed_statuses": sorted(allowed_statuses)},
        )
    if topic_id is not None:
        validate_topic_id(topic_id)

    reviews_root = vault.checked_path(vault.reviews_dir)
    if not reviews_root.is_dir():
        return []

    entries: list[dict[str, Any]] = []
    for directory in sorted(reviews_root.glob("prop-*"), reverse=True):
        try:
            directory = vault.checked_path(directory)
        except WikiError:
            continue
        if not directory.is_dir():
            continue
        revs = _revisions(vault, directory)
        if not revs:
            continue
        # For `pending` or `all`, inspect the latest revision per proposal (unless status asks for historical revisions).
        target_revs = [revs[-1]] if status in ("pending", "all") else revs
        for rev in target_revs:
            try:
                proposal, path = load_proposal(vault, directory.name, rev)
                if topic_id is not None and proposal.get("topic_id") != topic_id:
                    continue
                prop_status = str(proposal.get("status") or "")
                if status != "all" and prop_status != status:
                    continue
                sources = [] if proposal.get("operation") == "revert" else proposal.get("target_sources", [])
                reasons = stale_reasons(vault, proposal, sources)
                cand_path = vault.checked_path(path.parent / "candidate.md")
                sum_path = vault.checked_path(path.parent / "summary.md")
                review_md_path = vault.relpath(vault.checked_path(path.parent / "review.md"))
            except WikiError:
                continue
            candidate = cand_path.read_text(encoding="utf-8", errors="replace") if cand_path.is_file() else ""
            summary = sum_path.read_text(encoding="utf-8", errors="replace") if sum_path.is_file() else ""
            first_line = next((line.strip() for line in summary.splitlines() if line.strip()), "")
            entries.append(
                {
                    "proposal_id": proposal["proposal_id"],
                    "topic_id": proposal["topic_id"],
                    "title": _extract_title_from_candidate(candidate, proposal["topic_id"]),
                    "operation": proposal.get("operation") or "ingest",
                    "revision": proposal["revision"],
                    "all_revisions": revs,
                    "status": prop_status,
                    "stale": bool(reasons),
                    "stale_reasons": reasons,
                    "source_count": len(proposal.get("target_sources") or []),
                    "citation_count": len(proposal.get("verified_citations") or []),
                    "sealed_at": proposal.get("sealed_at"),
                    "review_md_path": review_md_path,
                    "seal_sha256": proposal.get("seal_sha256"),
                    "summary_first_line": first_line[:200],
                    **({"published_commit": proposal["published_commit"]} if proposal.get("published_commit") else {}),
                    **({"published_at": proposal["published_at"]} if proposal.get("published_at") else {}),
                    **({"auto_published": True} if proposal.get("auto_published") is True else {}),
                    **({"privacy_scope": proposal["privacy_scope"]} if proposal.get("privacy_scope") else {}),
                }
            )
    entries.sort(key=lambda item: (str(item.get("sealed_at") or ""), item["proposal_id"]), reverse=True)
    return entries


def amend_proposal(
    vault: Vault, proposal_id: str, revision: int, candidate_path: Path, summary_path: Path,
    *, model_id: str | None = None,
) -> dict[str, Any]:
    """Seal a new revision and supersede the pending revision it replaces."""
    from .transactions import recover_vault_locked

    with vault.write_lock():
        recover_vault_locked(vault)
        old, path = load_proposal(vault, proposal_id, revision)
        require_pending(old)
        if old.get("operation") == "revert":
            raise WikiError(ErrorCode.INVALID_INPUT, "A revert revision is fixed to its historical target.")
        old_candidate, _ = read_sealed_files(vault, path, old)
        require_fresh(vault, old, old["target_sources"])
        candidate = _read_markdown(vault, candidate_path)
        summary = _read_markdown(vault, summary_path)
        amend_diff = _diff(old_candidate, candidate, f"r{revision}/candidate.md", f"r{revision + 1}/candidate.md")
        proposal = _revision(
            vault, {**old, "sources": old["target_sources"]}, proposal_id, revision + 1, candidate, summary,
            model_id=model_id, amend_diff=amend_diff,
        )
        if old.get("privacy_scope"):
            proposal["privacy_scope"] = old["privacy_scope"]
        directory = vault.checked_path(path.parent.parent / str(revision + 1))
        if directory.exists():
            raise WikiError(ErrorCode.INVALID_INPUT, "The next revision already exists.")
        return _store_revision(vault, directory, proposal, candidate, summary, previous=(path, old))


def reject_proposal(vault: Vault, proposal_id: str, revision: int, *, reason: str | None = None) -> dict[str, Any]:
    """Reject a pending revision without changing its sealed artifacts."""
    from .transactions import recover_vault_locked

    with vault.write_lock():
        recover_vault_locked(vault)
        proposal, path = load_proposal(vault, proposal_id, revision)
        require_pending(proposal)
        proposal.update(status="rejected", reject_reason=reason, rejected_at=utc_now_iso())
        atomic_write_json(path, proposal)
        return proposal


def _revert_commit(vault: Vault, commit_ref: str, head: str) -> tuple[str, str, str]:
    result = run_git(vault.root, ["rev-parse", "--verify", "--end-of-options", f"{commit_ref}^{{commit}}"], check=False)
    if result.returncode:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Cannot resolve Git commit {commit_ref!r}.")
    commit = result.stdout.strip()
    if run_git(vault.root, ["merge-base", "--is-ancestor", commit, head], check=False).returncode:
        raise WikiError(ErrorCode.SCOPE_VIOLATION, "The target commit must be an ancestor of Git HEAD.")
    parents = run_git(vault.root, ["rev-list", "--parents", "-n", "1", commit]).stdout.split()
    if len(parents) != 2:
        raise WikiError(ErrorCode.SCOPE_VIOLATION, "A revert target must have exactly one parent.")
    changed = run_git(vault.root, ["diff-tree", "--no-commit-id", "--no-renames", "--name-only", "-r", "-z", commit]).stdout
    formal_changes = set(filter(None, changed.split("\0"))) - {"wiki/_index.md", "wiki/_log.md"}
    topics = set()
    for path in formal_changes:
        match = re.fullmatch(r"(?:wiki/([a-z0-9-]+)\.md|\.knowledge-wiki/topics/([a-z0-9-]+)\.json)", path)
        if not match:
            raise WikiError(ErrorCode.SCOPE_VIOLATION, "The target changes paths outside one formal topic.",
                            {"paths": sorted(formal_changes)})
        topics.add(validate_topic_id(match[1] or match[2]))
    if len(topics) != 1:
        raise WikiError(ErrorCode.SCOPE_VIOLATION, "The target must change one formal topic.",
                        {"paths": sorted(formal_changes)})
    return commit, parents[1], topics.pop()


def _revert_blobs(vault: Vault, topic_id: str, parent: str) -> tuple[bytes | None, bytes | None]:
    page, relation = _topic_blobs(vault, topic_id, parent)
    if (page is None) != (relation is None):
        raise WikiError(ErrorCode.SCOPE_VIOLATION, "Historical page and topic relation must agree.")
    return page, relation


def _historical_source_warnings(vault: Vault, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    warnings = []
    for source in sources:
        source_id, version = source["source_id"], source["version"]
        try:
            path = source_evidence_path(vault, source_id, version)
            raw = path.read_bytes()
            raw.decode("utf-8")
            if sha256_bytes(raw) == source["sha256"]:
                continue
            reason = "Evidence hash differs from the historical binding."
        except (OSError, UnicodeError, WikiError) as exc:
            reason = str(exc)
        warnings.append({
            "source_id": source_id, "version": version, "error_code": ErrorCode.SOURCE_UNAVAILABLE,
            "reason": f"{source_id} ({version}): {reason}",
        })
    return warnings


def revert_target(
    vault: Vault, proposal: dict[str, Any], candidate: str,
) -> tuple[bytes | None, bytes | None, dict[str, Any]]:
    """Verify that sealed revert artifacts still describe the exact historical target."""
    page, raw_relation = _revert_blobs(vault, proposal["topic_id"], proposal["parent_commit"])
    if proposal["revert_action"] == "delete_page" and page is None and candidate == "":
        return None, None, {}
    if (
        proposal["revert_action"] == "restore_page" and page == candidate.encode("utf-8")
        and raw_relation is not None and sha256_bytes(raw_relation) == proposal["restored_relation_sha256"]
    ):
        relation = _decode_relation(raw_relation, proposal["topic_id"])
        if (relation["sources"], relation["verified_citations"]) == (
            proposal["target_sources"], proposal["verified_citations"],
        ):
            return page, raw_relation, relation
    raise WikiError(ErrorCode.SEAL_MISMATCH, "The sealed revert does not match its historical target.")


def create_revert_proposal(vault: Vault, commit_ref: str, *, reason: str | None = None) -> dict[str, Any]:
    """Seal a proposal to restore the target commit's parent state for one topic."""
    from .transactions import recover_vault_locked

    with vault.write_lock():
        recover_vault_locked(vault)
        check_formal_tree_clean(vault)
        head = vault.git_head()
        commit, parent, topic_id = _revert_commit(vault, commit_ref, head)
        historical, raw_relation = _revert_blobs(vault, topic_id, parent)
        target_page, _ = _revert_blobs(vault, topic_id, commit)
        if historical is None and target_page is None:
            raise WikiError(ErrorCode.SCOPE_VIOLATION, "The target does not publish or remove a topic.")
        page, relation_path = topic_paths(vault, topic_id)
        current, current_relation = _revert_blobs(vault, topic_id, head)
        subsequent = run_git(vault.root, ["rev-list", f"{commit}..{head}", "--", vault.relpath(page)]).stdout.splitlines()

        candidate = historical.decode("utf-8") if historical is not None else ""
        relation = _decode_relation(raw_relation, vault.relpath(relation_path)) if raw_relation is not None else {}
        sources = relation.get("sources", [])
        action = "restore_page" if historical is not None else "delete_page"
        summary = f"Revert {commit} by {'restoring the previous published page' if historical is not None else 'deleting the published page'}.\n"
        if reason:
            summary += f"\n{reason}\n"
        directory = _new_proposal_dir(vault, topic_id)
        proposal = {
            "proposal_id": directory.name, "revision": 1, "status": "pending", "operation": "revert",
            "reverted_commit": commit, "parent_commit": parent, "revert_action": action,
            "subsequent_commits": subsequent, "warnings": _historical_source_warnings(vault, sources), "reason": reason,
            "restored_relation_sha256": sha256_bytes(raw_relation) if raw_relation is not None else None,
            "topic_id": topic_id, "base_commit": head,
            "target_page_sha256": sha256_bytes(current) if current is not None else None,
            "topic_relation_sha256": sha256_bytes(current_relation) if current_relation is not None else None,
            "target_sources": sources, "verified_citations": relation.get("verified_citations", []),
            "candidate_sha256": sha256_bytes(candidate.encode("utf-8")),
            "summary_sha256": sha256_bytes(summary.encode("utf-8")),
            "contract_version": CONTRACT_VERSION, "model_id": None, "amend_diff": None, "sealed_at": utc_now_iso(),
            "run_id": None, "snapshot_sha256": None,
        }
        require_fresh(vault, proposal, [])
        if candidate:
            parse_frontmatter(candidate)
        proposal["seal_sha256"] = calculate_seal(proposal, candidate, summary)
        return _store_revision(vault, directory / "1", proposal, candidate, summary)
