"""Human-readable terminal formatters for `--human` CLI output (pure stdlib)."""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any, TextIO

from .asr_manager import format_asr_status_panel
from .errors import WikiError
from .vault import SUPPORTED_MAX_VAULT_FORMAT_VERSION


def _use_color(stream: TextIO | None = None) -> bool:
    target = stream or sys.stdout
    return bool(getattr(target, "isatty", lambda: False)()) and os.environ.get("NO_COLOR") is None


def _style(text: str, code: str, *, stream: TextIO | None = None) -> str:
    if not _use_color(stream):
        return text
    return f"\033[{code}m{text}\033[0m"


def _badge(ok: bool, yes: str = "OK", no: str = "MISSING", *, warn: bool = False) -> str:
    if ok:
        return _style(yes, "32")
    return _style(no, "33" if warn else "31")


def _heading(title: str) -> str:
    return _style(title, "1;36")


def _section(title: str) -> str:
    return _style(title, "1;33")


def _dim(text: str) -> str:
    return _style(text, "90")


def _render_doctor(data: dict[str, Any]) -> str:
    lines: list[str] = [_heading("TransFolio Environment Doctor"), ""]

    py_ok = bool(data.get("python_ok"))
    lines.append(
        f"  Python:      {data.get('python_version', '?')} [{_badge(py_ok, 'OK', 'NEED >=3.11')}] "
        f"{_dim(str(data.get('python_executable') or ''))}"
    )

    git_ok = bool(data.get("git_available"))
    author_ok = bool(data.get("git_author_configured"))
    author = data.get("git_author") or {}
    author_desc = (
        f"{author.get('name')} <{author.get('email')}>"
        if author_ok
        else "not configured"
    )
    lines.append(
        f"  Git:         {data.get('git_path') or 'not found'} [{_badge(git_ok)}] "
        f"(author: {author_desc} [{_badge(author_ok, 'OK', 'UNSET', warn=True)}])"
    )

    obs_ok = bool(data.get("obsidian_detected"))
    lines.append(
        f"  Obsidian:    [{_badge(obs_ok, 'DETECTED', 'NOT DETECTED', warn=True)}]"
    )
    runtime = data.get("local_runtime") or {}
    tier = (runtime.get("recommended_tier") or {}).get("tier", "unknown")
    lines.append(f"  Local Runtime: {tier} (oMLX {'installed' if (runtime.get('omlx_install_hint') or {}).get('installed') else 'not detected'})")
    for row in data.get("feed_warnings", []):
        details = [f"{row['consecutive_failures']} consecutive failures"] if row["consecutive_failures"] else []
        if row["stale"]:
            details.append("no successful check in over 48 hours")
        lines.append(f"  Feed {row['sub_id']} · {' · '.join(details)}")

    folio_ok = bool(data.get("folio_command_installed"))
    lines.append(
        f"  folio:       [{_badge(folio_ok, 'INSTALLED', 'NOT INSTALLED', warn=True)}] "
        f"{data.get('folio_command_path') or '-'}"
    )

    bin_dir = str(data.get("bin_dir") or "")
    in_path = bool(data.get("bin_dir_in_path"))
    lines.append(
        f"  PATH check:  {bin_dir or '-'} [{_badge(in_path, 'IN PATH', 'NOT IN PATH', warn=True)}]"
    )
    if bin_dir and not in_path:
        lines.append(f'    Hint: export PATH="{bin_dir}:$PATH"')
    vault_format = data.get("vault_format")
    if isinstance(vault_format, dict):
        version = vault_format.get("vault_format_version")
        if vault_format.get("unsupported"):
            status = "unsupported -> run: folio update"
        elif version is not None:
            status = f"v{version} (current)" if version == SUPPORTED_MAX_VAULT_FORMAT_VERSION else f"v{version} (compatible)"
        else:
            status = str(vault_format.get("error") or "unknown")
        lines.append(f"  Vault Format: {status}")

    asr_info = data.get("asr")
    if isinstance(asr_info, dict):
        asr_status_val = asr_info.get("status")
        ep = str(asr_info.get("endpoint") or "127.0.0.1:8000")
        eng = str(asr_info.get("engine") or "").strip()
        if asr_status_val == "online":
            detail = f"{eng} @ {ep}" if eng else ep
            lines.append(f"  ASR:         [{_badge(True, f'ONLINE ({detail})')}]")
        elif asr_status_val == "configured_remote":
            env_name = asr_info.get("api_key_env")
            env_part = ""
            if env_name:
                env_state = "SET" if asr_info.get("api_key_env_set") else "UNSET"
                env_part = f", api_key_env={env_name} [{env_state}]"
            label = eng or "openai-compatible"
            lines.append(f"  ASR:         [{_badge(True, 'CONFIGURED')}] (remote {label} @ {ep}{env_part})")
        elif asr_status_val == "offline":
            label = eng or "local"
            lines.append(f"  ASR:         [{_badge(False, no='OFFLINE', warn=True)}] (configured: {label} @ {ep})")
        else:
            lines.append(f"  ASR:         [{_badge(False, no='NOT CONFIGURED', warn=True)}] {_dim('(optional: folio asr setup)')}")
    else:
        asr_online = bool(data.get("local_qwen_asr_online"))
        lines.append(
            f"  Local ASR:   [{_badge(asr_online, 'ONLINE (127.0.0.1:8000)', 'OFFLINE', warn=True)}]"
        )

    deps = data.get("managed_dependencies") or {}
    if isinstance(deps, dict):
        lines.extend(["", _section("Managed Dependencies")])
        label_map = {"pypdf": "pypdf", "trafilatura": "trafilatura", "yt_dlp": "yt-dlp"}
        for key, label in label_map.items():
            ver = deps.get(key)
            status = _badge(ver is not None, f"v{ver}", "fallback (stdlib)", warn=True)
            lines.append(f"  - {label:12s} [{status}]")

    skill_dirs = data.get("agent_skill_dirs") or []
    if skill_dirs:
        lines.extend(["", _section("Agent Skill Directories")])
        for entry in skill_dirs:
            exists = bool(entry.get("exists"))
            installed = entry.get("installed_skills") or []
            skill_summary = f"{len(installed)} linked" if installed else "none linked"
            lines.append(
                f"  - {entry.get('label', entry.get('path'))}: "
                f"[{_badge(exists, 'exists', 'absent', warn=True)}] ({skill_summary})"
            )

    mcp_clients = data.get("mcp_clients") or []
    if mcp_clients:
        lines.extend(["", _section("MCP Clients")])
        for client in mcp_clients:
            cli_ok = bool(client.get("cli_available"))
            reg = bool(client.get("registered"))
            managed = bool(client.get("managed"))
            reg_label = "registered (managed)" if (reg and managed) else ("registered (custom)" if reg else "not registered")
            lines.append(
                f"  - {client.get('label', client.get('id'))}: "
                f"CLI [{_badge(cli_ok, 'FOUND', 'MISSING', warn=True)}] | {reg_label}"
            )

    return "\n".join(lines)


def _render_status(data: dict[str, Any]) -> str:
    head = str(data.get("git_head") or "")
    short_head = head[:12] if head else "-"
    lines: list[str] = [
        _heading("TransFolio Vault Status"),
        f"  Vault:    {data.get('vault_path', '-')}",
        f"  Git HEAD: {short_head} | Autonomy: {data.get('autonomy_mode', 'supervised')}",
        (
            f"  Summary:  {data.get('sources_count', 0)} sources | "
            f"{data.get('topics_count', 0)} published topics | "
            f"{data.get('pending_proposals_count', 0)} pending proposals | "
            f"{data.get('subscriptions_count', 0)} subscriptions"
        ),
    ]

    sources = data.get("sources") or []
    lines.extend(["", _section(f"Sources ({len(sources)})")])
    if not sources:
        lines.append("  (none)")
    else:
        for src in sources:
            ver = src.get("current_version") or "-"
            status = src.get("status") or "-"
            kind = src.get("kind") or "?"
            title = src.get("title") or ""
            lines.append(f"  - {src.get('source_id')} [{kind} | {ver} | {status}] {title}".rstrip())

    topics = data.get("topics") or []
    lines.extend(["", _section(f"Published Topics ({len(topics)})")])
    if not topics:
        lines.append("  (none)")
    else:
        for topic in topics:
            count = topic.get("source_count", 0)
            lines.append(f"  - {topic.get('topic_id')}: {topic.get('title', '')} ({count} sources)")

    proposals = data.get("pending_proposals") or []
    lines.extend(["", _section(f"Pending Proposals ({len(proposals)})")])
    if not proposals:
        lines.append("  (none)")
    else:
        for prop in proposals:
            stale_mark = " [STALE]" if prop.get("stale") else ""
            lines.append(
                f"  - {prop.get('proposal_id')} | topic={prop.get('topic_id')} | "
                f"r{prop.get('revision', '?')} | {prop.get('operation', 'ingest')}{stale_mark}"
            )

    subs = data.get("subscriptions") or []
    lines.extend(["", _section(f"Subscriptions ({len(subs)})")])
    if not subs:
        lines.append("  (none)")
    else:
        for sub in subs:
            lines.append(
                f"  - {sub.get('sub_id')} [{sub.get('kind', '?')}] {sub.get('name') or ''}".rstrip()
            )

    return "\n".join(lines)


def _render_topics(data: dict[str, Any]) -> str:
    topics = data.get("topics") or []
    if not topics:
        return "No published topics yet. Use `folio prepare` -> `folio seal` -> `folio publish` (or try `folio demo --human`)."
    lines: list[str] = [_heading(f"Published Topics ({len(topics)})"), ""]
    for topic in topics:
        tags = topic.get("tags") or []
        tag_str = f"  tags: {', '.join(tags)}" if tags else ""
        lines.append(
            f"  - {_style(str(topic.get('topic_id', '')), '1')}: {topic.get('title', '')} "
            f"({topic.get('source_count', 0)} sources)"
        )
        if tag_str:
            lines.append(f"  {_dim(tag_str.strip())}")
        if topic.get("summary"):
            lines.append(f"    {topic['summary']}")
    return "\n".join(lines)


def _render_sources(data: dict[str, Any]) -> str:
    sources = data.get("sources") or []
    if not sources:
        return "No registered sources yet. Run `folio capture <url>` or `folio import <file> --kind <paper|transcript|article>`."
    lines: list[str] = [_heading(f"Registered Sources ({len(sources)})"), ""]
    for src in sources:
        ver = src.get("current_version") or "-"
        status = src.get("status") or "-"
        kind = src.get("kind") or "?"
        title = src.get("title") or ""
        lines.append(
            f"  - {_style(str(src.get('source_id', '')), '1')} "
            f"[{kind} | {ver} | {status}]"
            + (f"  {title}" if title else "")
        )
    return "\n".join(lines)


def _render_show(data: dict[str, Any]) -> str:
    fm = data.get("frontmatter") or {}
    topic_id = str(data.get("topic_id") or "")
    title = str(fm.get("title") or topic_id)
    head = str(data.get("git_head") or "")
    sources = data.get("sources") or []
    citations = data.get("verified_citations") or []

    lines: list[str] = [
        _heading(f"# {title}"),
        _dim(
            f"topic_id: {topic_id} | git_head: {head[:12] if head else '-'} | "
            f"sources: {len(sources)} | verified_citations: {len(citations)}"
        ),
    ]
    tags = fm.get("tags")
    if isinstance(tags, list) and tags:
        lines.append(_dim(f"tags: {', '.join(str(t) for t in tags)}"))
    if fm.get("summary"):
        lines.append(_dim(f"summary: {fm['summary']}"))

    body = str(data.get("body") or "").strip()
    if body:
        lines.extend(["", body])

    if sources:
        lines.extend(["", _section(f"Bound Sources ({len(sources)})")])
        for src in sources:
            sid = src.get("source_id", "?")
            ver = src.get("version", "?")
            ev_path = src.get("evidence_path", "")
            lines.append(f"  - {sid} ({ver})" + (f" -> {ev_path}" if ev_path else ""))

    return "\n".join(lines)


def _render_search(data: dict[str, Any]) -> str:
    hits = data.get("hits") or []
    if not hits:
        return "No matching published topics found."
    lines: list[str] = [_heading(f"Search Results ({len(hits)})"), ""]
    for idx, hit in enumerate(hits, start=1):
        tags = hit.get("tags") or []
        tag_str = f" [{', '.join(str(t) for t in tags)}]" if tags else ""
        lines.append(
            f"  {idx}. {_style(str(hit.get('topic_id', '')), '1')} — {hit.get('title', '')}{tag_str} "
            f"(score: {hit.get('score', 0)})"
        )
        if hit.get("summary"):
            lines.append(f"     {hit['summary']}")
        for match in hit.get("matches") or []:
            lines.append(f"     L{match.get('line', '?')}: {match.get('preview', '')}")
    return "\n".join(lines)


def _render_proposals(data: dict[str, Any]) -> str:
    proposals = data.get("proposals") or []
    status_filter = data.get("status_filter", "pending")
    if not proposals:
        return f"No proposals found (filter: status={status_filter})."
    lines: list[str] = [_heading(f"Proposals ({len(proposals)}, status={status_filter})"), ""]
    for prop in proposals:
        stale_mark = " [STALE]" if prop.get("stale") else ""
        lines.append(
            f"  - {_style(str(prop.get('proposal_id', '')), '1')} | "
            f"topic={prop.get('topic_id')} | r{prop.get('revision', '?')} | "
            f"{prop.get('status', '?')} | {prop.get('operation', 'ingest')}{stale_mark}"
        )
        if prop.get("review_md_path"):
            lines.append(f"    review: {prop['review_md_path']}")
        if prop.get("summary_first_line"):
            lines.append(f"    summary: {prop['summary_first_line']}")
    return "\n".join(lines)


def _render_review(
    data: dict[str, Any],
    *,
    vault_path: Path | str | None = None,
) -> str:
    card = data.get("review_card")
    if not isinstance(card, dict):
        card = {
            "proposal_id": data.get("proposal_id"),
            "topic_id": data.get("topic_id"),
            "title": data.get("topic_id"),
            "operation": data.get("operation", "ingest"),
            "revision": data.get("revision"),
            "status": data.get("status", "pending"),
            "stale": bool(data.get("stale")),
            "stale_reasons": data.get("stale_reasons") or [],
            "source_count": len(data.get("target_sources") or []),
            "citation_count": len(data.get("verified_citations") or []),
            "summary_excerpt": "",
            "citations_preview": [],
            "warnings": [],
            "review_md_path": data.get("review_md_path"),
            "seal_sha256": data.get("seal_sha256", ""),
            "seal_short": str(data.get("seal_sha256") or "")[:12],
        }

    title = card.get("title") or card.get("topic_id") or "Proposal"
    operation = card.get("operation") or "ingest"
    revision = card.get("revision", "?")
    status = card.get("status") or "pending"
    stale = bool(card.get("stale"))
    proposal_id = str(card.get("proposal_id") or data.get("proposal_id") or "")
    seal = str(card.get("seal_sha256") or data.get("seal_sha256") or "")

    lines: list[str] = [
        _heading(f"Review Card: {title} [{operation} | r{revision} | {status}]"),
        f"  Proposal:  {proposal_id} (topic: {card.get('topic_id', '-')})",
        (
            f"  Counts:    {card.get('source_count', 0)} sources | "
            f"{card.get('citation_count', 0)} verified citations | "
            f"seal: {card.get('seal_short') or seal[:12] or '-'}"
        ),
    ]

    if stale:
        reasons = "; ".join(str(r) for r in (card.get("stale_reasons") or []))
        banner = f"STALE BASELINE: {reasons}" if reasons else "STALE BASELINE: Re-run `folio prepare` before publishing."
        lines.extend(["", _style(f"  ! {banner}", "1;31")])

    if status == "pending" and not stale:
        lines.append("  Pending approval for local publication.")
    if operation == "revert" and data.get("parent_commit"):
        lines.append(f"  Restore from Git commit {data['parent_commit']} ({data['revert_action']}).")

    warnings = card.get("warnings") or []
    if warnings:
        lines.extend(["", _section("Warnings")])
        for warning in warnings:
            lines.append(f"  ! {warning}")

    summary_excerpt = str(card.get("summary_excerpt") or "").strip()
    if summary_excerpt:
        lines.extend(["", _section("Summary")])
        for line in summary_excerpt.splitlines():
            lines.append(f"  {line}")

    citations = card.get("citations_preview") or []
    if citations:
        lines.extend(["", _section(f"Verified Citations Preview ({len(citations)})")])
        for cit in citations:
            cid = cit.get("citation_id", "?")
            sid = cit.get("source_id", "?")
            line_span = cit.get("lines", "")
            ts = f" ({cit['timestamp']})" if cit.get("timestamp") else ""
            excerpt = cit.get("excerpt", "")
            lines.append(f'  - [{cid}] {sid} {line_span}{ts}: "{excerpt}"')

    review_md = card.get("review_md_path") or data.get("review_md_path")
    if review_md:
        lines.extend(["", f"  Review Note: {review_md}"])

    if status == "pending" and not stale and proposal_id and seal:
        resolved_vault = (
            str(Path(vault_path).expanduser().resolve())
            if vault_path is not None
            else (str(data["vault_path"]) if data.get("vault_path") else None)
        )
        vault_args = ["--vault", resolved_vault] if resolved_vault else []
        pub_cmd = shlex.join(["folio", *vault_args, "publish", proposal_id, "--revision", str(revision), "--seal", seal])
        rej_cmd = shlex.join(["folio", *vault_args, "reject", proposal_id, "--revision", str(revision), "--reason", "..."])
        lines.extend(
            [
                "",
                _section("Next Actions"),
                f"  Approve & Publish: {pub_cmd}",
                f"  Reject:            {rej_cmd}",
            ]
        )

    return "\n".join(lines)


def _render_demo(data: dict[str, Any]) -> str:
    lines: list[str] = [
        _heading("TransFolio Demo Vault Ready"),
        f"  Vault Path:    {data.get('vault_path', '-')}",
        f"  Obsidian Open: {data.get('obsidian_open_path', '-')}",
    ]

    backups = data.get("backup_paths") or {}
    if backups:
        lines.extend(["", _section("Previous Demo Backups")])
        for kind, path in backups.items():
            lines.append(f"  {kind.capitalize()}: {path}")

    sources = data.get("sources") or []
    if sources:
        lines.extend(["", _section(f"Created Sources ({len(sources)})")])
        for src in sources:
            lines.append(
                f"  - {src.get('source_id')} [{src.get('kind', '?')} | {src.get('version', '?')}]"
            )

    digest = data.get("digest") or {}
    if digest:
        cov = digest.get("coverage_ratio")
        cov_str = f", coverage={cov}" if cov is not None else ""
        lines.extend(
            [
                "",
                _section("Validated Digest"),
                f"  - {digest.get('path', '-')} (valid={digest.get('valid')}{cov_str})",
            ]
        )

    pub = data.get("published_topic") or {}
    if pub:
        lines.extend(
            [
                "",
                _section("Published Topic"),
                f"  - {pub.get('topic_id')}: {pub.get('title', '')} ({pub.get('citation_count', 0)} verified citations)",
                f"    path: {pub.get('path', '-')} | commit: {str(pub.get('git_head') or '')[:12]}",
            ]
        )

    pending = data.get("pending_dream_proposal") or {}
    if pending:
        lines.extend(
            [
                "",
                _section("Pending Dreaming Proposal"),
                f"  - {pending.get('proposal_id')} (r{pending.get('revision', '?')}, status={pending.get('dream_status', '-')})",
                f"    review: {pending.get('review_md_path', '-')}",
            ]
        )

    try_cmds = data.get("try_commands") or []
    if try_cmds:
        lines.extend(["", _section("Try Next")])
        for idx, cmd in enumerate(try_cmds, start=1):
            lines.append(f"  {idx}. {cmd}")

    return "\n".join(lines)


def _render_mcp_config(data: dict[str, Any]) -> str:
    lines: list[str] = [
        _heading(f"MCP Config ({data.get('client', '-')})"),
        f"  Profile:     {data.get('profile', '-')}",
        f"  Format:      {data.get('format', '-')}",
        f"  Config Path: {data.get('config_path_hint', '-')}",
        "",
        str(data.get("snippet") or "").rstrip(),
    ]
    return "\n".join(lines)


def _render_asr_setup(data: dict[str, Any]) -> str:
    lines: list[str] = [
        _heading("TransFolio Local ASR Setup"),
        f"  Engine:      {data.get('engine', '-')}",
        f"  Model:       {data.get('model', '-')}",
        f"  Endpoint:    {data.get('endpoint', '-')}",
        f"  Platform:    {data.get('platform_note', '-')}",
        f"  ASR Venv:    {data.get('asr_venv', '-')}",
        f"  Vault Saved: {'yes' if data.get('vault_configured') else 'no'}",
    ]
    hints = data.get("download_hints")
    if isinstance(hints, dict):
        lines.extend(
            [
                "",
                _section("Model Download Hints"),
                f"  Estimated Size: {hints.get('estimated_download_size', '-')}",
                f"  Cache Dir:      {hints.get('cache_dir', '-')}",
                f"  HF_ENDPOINT:    {hints.get('hf_endpoint', '-')}",
            ]
        )
        if hints.get("mirror_hint"):
            lines.append(f"  Mirror Hint:    {hints['mirror_hint']}")
    if data.get("next_command"):
        lines.extend(["", f"  Next: {data['next_command']}"])
    return "\n".join(lines)


def _render_feed_schedule_config(data: dict[str, Any]) -> str:
    lines: list[str] = [
        _heading(f"Feed Schedule Config ({data.get('target', '-')})"),
        f"  Job ID:  {data.get('job_id', '-')}",
        f"  Vault:   {data.get('vault_path', '-')}",
    ]
    if data.get("service_path"):
        lines.append(f"  Service: {data['service_path']}")
    if data.get("timer_path"):
        lines.append(f"  Timer:   {data['timer_path']}")
    if data.get("schedule_expression"):
        lines.append(f"  Cron:    {data['schedule_expression']}")
    if data.get("note"):
        lines.append(f"  Note:    {data['note']}")
    lines.extend(["", str(data.get("snippet") or "").rstrip()])
    return "\n".join(lines)


def _render_update(data: dict[str, Any]) -> str:
    check_only = bool(data.get("check_only"))
    heading = "TransFolio Update Check" if check_only else "TransFolio Update"
    status = str(data.get("status") or "unknown")
    install_method = str(data.get("install_method") or "unknown")

    if status == "updated":
        badge = _badge(True, "UPDATED")
    elif status == "update_available":
        badge = _badge(False, no="UPDATE AVAILABLE", warn=True)
    elif status == "up_to_date":
        badge = _badge(True, "UP TO DATE")
    elif status == "ahead":
        badge = _badge(True, "AHEAD")
    elif status == "diverged":
        badge = _badge(False, no="DIVERGED", warn=False)
    else:
        badge = _style(status.upper(), "33")

    lines: list[str] = [
        _heading(heading),
        f"  Status:   [{badge}]",
        f"  Method:   {install_method}",
    ]

    if install_method == "git":
        branch = data.get("branch") or "(detached HEAD)"
        remote = data.get("remote") or "-"
        remote_branch = data.get("remote_branch") or "-"
        lines.append(f"  Branch:   {branch} <- {remote}/{remote_branch}")

        if data.get("updated"):
            prev_ver = str(data.get("previous_version") or "-")
            new_ver = str(data.get("new_version") or "-")
            prev_sha = str(data.get("previous_commit") or "")[:7] or "-"
            new_sha = str(data.get("new_commit") or "")[:7] or "-"
            ver_part = f"{prev_ver} -> {new_ver}" if prev_ver != new_ver else new_ver
            lines.append(f"  Version:  {ver_part} ({prev_sha} -> {new_sha})")
        else:
            cur_ver = str(data.get("current_version") or data.get("new_version") or "-")
            cur_sha = str(data.get("current_commit") or data.get("new_commit") or "")[:7] or "-"
            rem_sha = str(data.get("remote_commit") or "")[:7]
            ahead = int(data.get("ahead_count") or 0)
            behind = int(data.get("behind_count") or 0)
            sha_part = f"{cur_sha} -> {rem_sha}" if (rem_sha and rem_sha != cur_sha) else cur_sha
            delta_bits: list[str] = []
            if behind:
                delta_bits.append(f"{behind} behind")
            if ahead:
                delta_bits.append(f"{ahead} ahead")
            delta_str = f", {', '.join(delta_bits)}" if delta_bits else ""
            lines.append(f"  Version:  {cur_ver} ({sha_part}{delta_str})")

        if data.get("dirty"):
            dirty_count = int(data.get("dirty_count") or 0)
            lines.append(
                _style(
                    f"  ! Warning: Working tree has {dirty_count} uncommitted change(s); commit or stash before updating.",
                    "1;33",
                )
            )
    else:
        if data.get("updated"):
            prev_ver = str(data.get("previous_version") or "-")
            new_ver = str(data.get("new_version") or "-")
            lines.append(f"  Version:  {prev_ver} -> {new_ver}")
        else:
            cur_ver = str(data.get("current_version") or data.get("new_version") or "-")
            latest_ver = str(data.get("latest_version") or "-")
            lines.append(f"  Version:  {cur_ver} (latest: {latest_ver})")
        if data.get("upgrade_command"):
            lines.append(f"  Command:  {data['upgrade_command']}")

    commits = data.get("applied_commits") if data.get("updated") else data.get("incoming_commits")
    if isinstance(commits, list) and commits:
        section_title = (
            f"Applied Commits ({len(commits)})"
            if data.get("updated")
            else f"Incoming Commits ({len(commits)})"
        )
        lines.extend(["", _section(section_title)])
        for commit in commits:
            if isinstance(commit, dict):
                lines.append(
                    f"  - {commit.get('sha', '?')} {commit.get('subject', '')}".rstrip()
                )

    deps_sync = data.get("deps_sync")
    shims_refresh = data.get("shims_refresh")
    skills_refresh = data.get("skills_refresh")
    if any(isinstance(x, dict) for x in (deps_sync, shims_refresh, skills_refresh)):
        lines.extend(["", _section("Environment Sync")])
        if isinstance(deps_sync, dict):
            ds_status = deps_sync.get("status", "-")
            ds_reason = deps_sync.get("reason")
            reason_part = f" ({ds_reason})" if ds_reason else ""
            lines.append(f"  - .venv deps: {ds_status}{reason_part}")
        if isinstance(shims_refresh, dict):
            refreshed = shims_refresh.get("refreshed") or []
            preserved = shims_refresh.get("preserved") or []
            installed = shims_refresh.get("installed") or []
            removed = shims_refresh.get("removed") or []
            lines.append(
                f"  - CLI shims:  {len(refreshed)} refreshed, {len(preserved)} preserved"
                + (f", {len(installed)} installed" if installed else "")
                + (f", {len(removed)} removed" if removed else "")
            )
            for path in removed:
                lines.append(f"    Removed: {path}")
            if removed:
                lines.append("    Regenerate MCP configs that used these launchers with `folio mcp --print-config <client>`.")
            if shims_refresh.get("migration_warning"):
                lines.append(f"    {shims_refresh['migration_warning']}")
        if isinstance(skills_refresh, dict):
            dirs = skills_refresh.get("refreshed_dirs") or []
            linked = skills_refresh.get("linked") or []
            skipped = skills_refresh.get("skipped") or []
            lines.append(
                f"  - Skills:     {len(linked)} linked across {len(dirs)} dir(s), {len(skipped)} skipped"
            )

    if check_only and data.get("update_available"):
        lines.append("")
        if install_method == "uvx":
            lines.append("  Next: Run `uvx --refresh --from transfolio folio ...`")
        else:
            lines.append("  Next: Run: folio update --human")

    if data.get("note"):
        lines.extend(["", _dim(f"  Note: {data['note']}")])

    return "\n".join(lines)


def _render_generic(command: str, data: dict[str, Any]) -> str:
    lines: list[str] = [_heading(f"TransFolio: {command}")]
    for key, value in data.items():
        if isinstance(value, (dict, list)):
            formatted = json.dumps(value, ensure_ascii=False, indent=2)
            indented = "\n".join(f"    {line}" for line in formatted.splitlines())
            lines.append(f"  {key}:\n{indented}")
        else:
            lines.append(f"  {key}: {value}")
    return "\n".join(lines)


def _render_feed_sync(data: dict[str, Any]) -> str:
    if data.get("clippings_only"):
        lines = [_heading("TransFolio: feed-sync")]
    else:
        other = {key: value for key, value in data.items() if key not in {"clippings", "discovery", "pending_tasks", "briefings", "artifacts"}}
        lines = [_render_generic("feed-sync", other)]
    if tasks := data.get("pending_tasks"):
        lines.append(_section("Pending tasks"))
        lines.extend(f"  {stage} · {count}" for stage, count in tasks.items())
    if data.get("briefings") or data.get("artifacts"):
        lines.append(_section("Artifacts"))
        lines.extend(f"  {row['path']}" for row in data.get("artifacts", []) if row.get("path"))
        lines.extend(
            f"  {row.get('index_path') or row['key'] + ' · ' + row['error_code']}"
            for row in data.get("briefings", [])
        )
    if (clippings := data.get("clippings")) is not None:
        lines.append(_section("Clippings [LOCAL-ONLY]"))
        lines.append("  " + " · ".join(
            f"{len(clippings.get(key, []))} {key}" for key in ("planned", "imported", "skipped", "failed")
        ))
    if discovery := data.get("discovery"):
        lines.append(_section("Bilibili discovery"))
        for item in discovery:
            route = item.get("discovery_route") or "unavailable"
            lines.append(f"  {item['sub_id']} · {route.replace('_', ' ')}")
            if until := item.get("cooldown_until"):
                lines.append(f"    Native discovery paused until {until}.")
            if error := item.get("error_code"):
                lines.append(f"    {error}: {item.get('message', '')}")
    return "\n".join(lines)


def _render_briefing(command: str, data: dict[str, Any]) -> str:
    title = _heading(f"{str(data['period']).title()} briefing · {data['key']}")
    if not data.get("exists", True):
        return f"{title}\n  This issue is not available yet.\n  Build: {data['command_hint']}"

    lines = [title, f"  {data['index_path']}"]
    if command == "briefing-build":
        if data.get("reused"):
            lines.append("  Existing issue is up to date.")
        elif data.get("rerender_only"):
            lines.append("  Rendered from the saved issue.")
        else:
            lines.append("  Issue saved.")
        return "\n".join(lines)

    collection = data.get("collection_summary") or {}
    if "sources_curated" in collection:
        lines.append(f"  {collection['sources_curated']} sources included")
        if (
            collection["sources_curated"] == 0
            and int(collection.get("sources_discovered") or 0) > 0
        ):
            lines.append(
                _dim(
                    "  Tip: without a local LLM, run `folio briefing build --include-captured` "
                    "or record Host-Agent triage via `folio triage <id> --record <json>`."
                )
            )
    for key, heading in (("featured_items", "Highlights"), ("skipped_items", "Skipped")):
        if key not in data:
            continue
        items = data[key]
        lines.append(_section(heading))
        if not items:
            lines.append("  None")
        for item in items:
            local = " [LOCAL-ONLY]" if item.get("privacy_scope") == "local_only" else ""
            lines.append(f"  • {item.get('title') or item['source_id']}{local}")
            detail = item.get("one_liner")
            if key == "skipped_items":
                detail = item.get("archive_reason") or item.get("reason")
            if detail:
                lines.append(f"    {detail}")
    memory = data.get("memory_health") or {}
    for key, label in (
        ("dream_candidates", "topics to revisit"),
        ("stale_topics", "topics past their review date"),
        ("pending_proposals", "pending proposals"),
        ("auto_published_updates", "auto-published wiki updates"),
    ):
        if entries := memory.get(key):
            lines.append(f"  {len(entries)} {label}")
            if key == "auto_published_updates":
                for row in entries:
                    badge = " [needs review]" if row.get("needs_review") else ""
                    commit = str(row.get("commit") or "")[:8]
                    commit_suffix = f" ({commit})" if commit else ""
                    lines.append(f"    • {row.get('title') or row.get('topic_id')}{badge}{commit_suffix}")
    return "\n".join(lines)


def _render_evidence(data: dict[str, Any]) -> str:
    source_id = str(data.get("source_id") or "-")
    version = str(data.get("version") or "-")
    title = str(data.get("title") or source_id)
    start_line = data.get("start_line", 1)
    end_line = data.get("end_line", start_line)
    total_lines = data.get("total_lines", "?")
    ev_path = str(data.get("evidence_path") or "-")
    lines: list[str] = [
        _heading(f"Evidence: {title} ({source_id}@{version})"),
        _dim(f"Lines {start_line}-{end_line} of {total_lines} | {ev_path}"),
        "",
    ]
    body = str(data.get("numbered_content") or data.get("content") or "").rstrip()
    if body:
        lines.append(body)
    if data.get("has_more") and data.get("next_start_line"):
        next_cmd = shlex.join(
            [
                "folio",
                "evidence",
                source_id,
                "--version",
                version,
                "--start-line",
                str(data["next_start_line"]),
            ]
        )
        lines.extend(["", _dim(f"Next window: {next_cmd}")])
    return "\n".join(lines)


def _format_short_date(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return "-"
    if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
        return text[:10]
    try:
        from email.utils import parsedate_to_datetime

        return parsedate_to_datetime(text).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        return text[:10]


def _render_discover(data: dict[str, Any]) -> str:
    query = str(data.get("query") or "-")
    sort = str(data.get("sort") or "hybrid")
    items = data.get("items") or []
    lines: list[str] = [
        _heading(f"Paper Discovery: {query} ({sort}, {len(items)} shown / {data.get('unique_candidates', len(items))} unique)"),
    ]
    filters = data.get("filters") or {}
    active_filters: list[str] = []
    if filters.get("categories"):
        active_filters.append("cats=" + ",".join(filters["categories"]))
    if filters.get("since_year") is not None:
        active_filters.append(f"since>={filters['since_year']}")
    if filters.get("min_citations") is not None:
        active_filters.append(f"cites>={filters['min_citations']}")
    if filters.get("venue_only"):
        active_filters.append("venue-only")
    if filters.get("with_code_only"):
        active_filters.append("with-code")
    if filters.get("exclude_keywords"):
        active_filters.append("exclude=" + ",".join(filters["exclude_keywords"]))
    if active_filters:
        lines.append("  Filters: " + " | ".join(active_filters))
    filtered_out = int(data.get("filtered_out_count") or 0)
    if filtered_out:
        reasons = data.get("filtered_out_reasons") or {}
        reason_text = ", ".join(f"{k}={v}" for k, v in reasons.items())
        lines.append(f"  Filtered out: {filtered_out} ({reason_text})")
    if not items:
        lines.append("  (no matching papers)")
    else:
        lines.append("")
        tier_labels = {
            "landmark": "LANDMARK",
            "peer_reviewed": "VENUE",
            "frontier_with_code": "CODE",
            "frontier_preprint": "PREPRINT",
            "flagged": "FLAGGED",
        }
        for idx, item in enumerate(items, start=1):
            pub = _format_short_date(item.get("published"))
            tier = tier_labels.get(str(item.get("signal_tier") or ""), "PAPER")
            cites = item.get("cited_by_count")
            cite_str = f"{cites} cites" if isinstance(cites, int) else "-"
            venue = item.get("venue") or "-"
            code_mark = " +code" if item.get("has_code") else ""
            cap_mark = f" [{item['capture_status']}]" if item.get("capture_status") in {"captured", "partial"} else ""
            title = str(item.get("title") or "Untitled")
            aid = item.get("arxiv_id") or item.get("source_id") or ""
            lines.append(f"  {idx:>2}. [{tier}] [{pub}] {title} ({aid}){cap_mark}")
            lines.append(_dim(f"      {cite_str} | venue: {venue}{code_mark} | {item.get('url', '')}"))
    for warn in data.get("warnings") or []:
        lines.append(_style(f"  ! {warn}", "yellow"))
    return "\n".join(lines)


def _render_feed_add(data: dict[str, Any]) -> str:
    sub = data.get("subscription") or {}
    created = bool(data.get("created", True))
    label = "Subscription Added" if created else "Subscription Already Exists"
    name = str(sub.get("name") or sub.get("sub_id") or "-")
    sub_id = str(sub.get("sub_id") or "-")
    lines: list[str] = [
        _heading(f"{label}: {name} ({sub_id})"),
        f"  Kind:   {sub.get('kind', '?')} | Mode: {sub.get('mode', 'notify')}",
        f"  Target: {sub.get('target') or '-'}",
    ]
    categories = sub.get("categories") or []
    if categories:
        lines.append(f"  Categories: {', '.join(str(c) for c in categories)}")
    feed_url = sub.get("resolved_feed_url")
    if feed_url:
        lines.append(f"  Feed:   {feed_url}")

    recent = data.get("recent_items") or []
    if isinstance(recent, list) and recent:
        lines.extend(["", _section(f"Recent Items ({len(recent)})")])
        for idx, item in enumerate(recent[:10], start=1):
            pub = _format_short_date(item.get("published"))
            title = str(item.get("title") or item.get("source_id") or "Untitled")
            item_id = item.get("source_id") or item.get("resolved_id") or ""
            suffix = f" ({item_id})" if item_id else ""
            lines.append(f"  {idx:>2}. [{pub}] {title}{suffix}")
        if len(recent) > 10:
            lines.append(_dim(f"  ... and {len(recent) - 10} more items"))

    suggestions = data.get("show_group_suggestions") or []
    if suggestions:
        lines.extend(["", _section("Possible show associations")])
        for suggestion in suggestions:
            peer = suggestion["sub_id"]
            group = suggestion["canonical_show_group"]
            lines.append(f"  {suggestion['name']} ({peer})")
            for candidate_id in (sub_id, peer):
                lines.append(f"    folio feed policy {candidate_id} --show-group {group}")

    return "\n".join(lines)


def render_human_response(
    command: str,
    data: dict[str, Any],
    *,
    vault_path: Path | str | None = None,
) -> str:
    """Render a successful CLI response payload in human-readable terminal format."""
    if command == "doctor":
        return _render_doctor(data)
    if command.startswith("model-"):
        return _render_model(command, data)
    if command == "update":
        return _render_update(data)
    if command == "status":
        return _render_status(data)
    if command == "topics":
        return _render_topics(data)
    if command == "sources":
        return _render_sources(data)
    if command == "evidence":
        return _render_evidence(data)
    if command == "show":
        return _render_show(data)
    if command in {"skim", "translate", "digest", "polish"}:
        state = "Reused existing artifact" if data.get("reused") else "Artifact generated"
        validation = data.get("validation") or {}
        privacy = data.get("privacy_scope", "unknown")
        local = " [LOCAL-ONLY]" if privacy == "local_only" else ""
        return (f"{_heading(command.title())}: {state}{local}\n"
                f"  source: {data.get('source_id', '-')}  version: {data.get('version', '-')}\n"
                f"  privacy_scope: {privacy}\n  path: {data.get('path', '-')}\n"
                f"  validation.valid: {'yes' if validation.get('valid') else 'no'}\n"
                f"  chunks: {data.get('chunks', 0)}")
    if command == "triage":
        def render_item(item: dict[str, Any]) -> str:
            scores = item.get("scores", {})
            local = " [LOCAL-ONLY]" if item.get("privacy_scope") == "local_only" else ""
            questions = ", ".join(item.get("matched_focus_questions", [])) or "-"
            return (f"  {item.get('source_id', '-')}  score {item.get('overall_score', '-')}/5  "
                    f"R/N/U {scores.get('relevance', '-')}/{scores.get('novelty', '-')}/{scores.get('rigor_utility', '-')}  "
                    f"{item.get('decision', '-')}{local}\n    {item.get('one_liner', '')}\n    focus: {questions}\n    path: {item.get('path', '-')}")
        if isinstance(data.get("results"), list):
            return f"{_heading('Triage')}: {data.get('count', 0)} sources\n" + "\n".join(render_item(x) for x in data["results"]) + f"\n  rerank.applied: {bool((data.get('rerank') or {}).get('applied'))}"
        return f"{_heading('Triage')}\n" + render_item(data)
    if command in {"briefing-show", "briefing-build"}:
        return _render_briefing(command, data)
    if command in {"dream-scan", "dream-run", "dream-config"}:
        return _render_dream(command, data)
    if command == "synthesize" or (command in {"seal", "amend", "publish"} and data.get("auto_published")):
        return _render_publication(command, data)
    if command in {"seal", "amend", "revert"} and data.get("status") == "pending":
        return _render_review(data, vault_path=vault_path)
    if command == "ask":
        return _render_ask(data, vault_path=vault_path)
    if command == "search":
        return _render_search(data)
    if command == "proposals":
        return _render_proposals(data)
    if command == "review":
        return _render_review(data, vault_path=vault_path)
    if command == "demo":
        return _render_demo(data)
    if command == "asr-setup":
        return _render_asr_setup(data)
    if command == "asr-status":
        return format_asr_status_panel(data)
    if command == "discover":
        return _render_discover(data)
    if command == "feed-add":
        return _render_feed_add(data)
    if command == "feed-sync":
        return _render_feed_sync(data)
    if command == "feed-schedule" and "snippet" in data:
        return _render_feed_schedule_config(data)
    if command == "feed-schedule" and (autostart := data.get("omlx_autostart")):
        details = {key: value for key, value in data.items() if key != "omlx_autostart"}
        status = autostart.get("hint") or "oMLX launch agent starts at login."
        return _render_generic(command, details) + f"\n  {status}"
    if command == "mcp" and "snippet" in data:
        return _render_mcp_config(data)
    return _render_generic(command, data)


def _render_dream(command: str, data: dict[str, Any]) -> str:
    if command == "dream-config":
        lines = [_heading("Auto-Dreaming & Runtime Config")]
        for key in (
            "enabled",
            "runtime_backend",
            "pi_model",
            "max_topics_per_run",
            "max_topics_per_day",
            "lookback_days",
            "use_ai_router",
            "include_new_topics",
            "min_cluster_size",
            "cooldown_hours",
        ):
            if key in data:
                lines.append(f"  {key}: {data[key]}")
        pi_info = data.get("pi_runtime")
        if isinstance(pi_info, dict):
            state = f"v{pi_info.get('version') or '?'} ({pi_info.get('path')})" if pi_info.get("installed") else "not installed"
            lines.append(f"  pi_runtime: {state}")
        return "\n".join(lines)

    if command == "dream-scan":
        ai = data.get("ai_router") or {}
        lines = [
            _heading(f"Dreaming Scan ({data.get('candidates_count', 0)} candidates)"),
            f"  Topics: {data.get('published_topics_count', 0)} | Recent sources ({data.get('lookback_days', 14)}d): {data.get('recent_sources_count', 0)} | AI router: {ai.get('status', 'disabled')}",
        ]
        for row in data.get("candidates") or []:
            triggers = ", ".join(row.get("triggers") or [])
            sids = ", ".join(row.get("add_source_ids") or [])
            lines.append(
                f"  - [{row.get('operation')}] {_style(str(row.get('topic_id')), '1')}: {row.get('title', '')} ({triggers})"
            )
            if sids:
                lines.append(f"    sources: {sids}")
            for reason in (row.get("reasons") or [])[:2]:
                lines.append(f"    reason: {reason}")
        if not (data.get("candidates") or []):
            lines.append("  No Dreaming candidates triggered right now.")
        return "\n".join(lines)

    # dream-run
    executed = data.get("executed") or []
    failed = data.get("failed") or []
    planned = data.get("planned") or []
    lines = [
        _heading("Dreaming Run (dry-run)" if data.get("dry_run") else "Dreaming Run"),
        f"  Executed: {len(executed)} | Failed: {len(failed)} | Deferred: {len(data.get('deferred') or [])}",
    ]
    if data.get("dry_run") and planned:
        lines.append(_section(f"Planned ({len(planned)})"))
        for row in planned:
            lines.append(f"  - [{row.get('operation')}] {row.get('topic_id')} ({', '.join(row.get('triggers') or [])})")
    for row in executed:
        commit = row.get("published_commit")
        lines.append(f"  ✓ [{row.get('operation')}] {row.get('topic_id')} · {_publication_status(row)}")
        if row.get("has_conflict") and row.get("status") == "pending":
            lines.append("    Review the conflicting evidence before approving.")
        if commit:
            lines.append(f"    Git commit {commit}")
        if row.get("revert_command"):
            lines.append(f"    Undo with {row['revert_command']}")
        if row.get("status") == "pending" and row.get("review_md_path"):
            lines.append(f"    Review at {row['review_md_path']}")
    for row in failed:
        lines.append(f"  ✗ {row.get('topic_id')}: [{row.get('error_code')}] {row.get('message')}")
    if data.get("briefing_refreshed"):
        lines.append(f"  Briefing refreshed: {data.get('briefing_path', '-')}")
    return "\n".join(lines)


def _publication_status(data: dict[str, Any]) -> str:
    status = data.get("status", "-")
    if status == "pending":
        return "Pending approval for local publication"
    if status == "published":
        return "Written to the local wiki · needs_review" if data.get("needs_review") else "Written to the local wiki"
    return str(status)


def _render_publication(command: str, data: dict[str, Any]) -> str:
    rt = data.get("runtime") or {}
    lines = [
        _heading(f"{command.title()}: {data.get('topic_id', '-')}"),
        f"  {_publication_status(data)}",
    ]
    if data.get("published_commit"):
        lines.append(f"  Git commit {data['published_commit']}")
    if rt:
        lines.append(f"  Model {rt.get('provider', '-')}/{rt.get('model', '-')} (attempts {rt.get('attempts', 1)})")
    if data.get("review_md_path"):
        lines.append(f"  Review: {data['review_md_path']}")
    if data.get("revert_command"):
        lines.append(f"  Undo:   {data['revert_command']}")
    return "\n".join(lines)


def _render_ask(data: dict[str, Any], *, vault_path: Path | str | None = None) -> str:
    rt = data.get("runtime") or {}
    model = f"{rt.get('provider', '-')}/{rt.get('model', '-')}" if rt.get("model") else "-"
    lines = [
        _heading(f"TransFolio Ask ({data.get('mode', 'qa')})"),
        _dim(f"  Model: {model} | Privacy: {data.get('privacy_scope', 'public')}"),
        "",
        _section("Answer"),
        str(data.get("answer_markdown") or "").strip(),
    ]
    cites = data.get("citations") or []
    if cites:
        verified = [c for c in cites if c.get("verified")]
        unverified = [c for c in cites if not c.get("verified")]
        vault_args = ["--vault", str(vault_path)] if vault_path is not None else []
        lines.extend(["", _section(f"Verbatim Matches ({len(verified)})")])
        for c in verified:
            lines.append(f"  [{c['id']}] \"{c['quote']}\"")
            command = shlex.join([
                "folio", *vault_args, "evidence", c["source_id"], "--version", c["version"],
                "--start-line", str(c["line_start"]),
                "--max-lines", str(c["line_end"] - c["line_start"] + 1), "--human",
            ])
            lines.append(f"    {command}")
        lines.extend(["", _section(f"Unverified ({len(unverified)})")])
        for c in unverified:
            lines.append(f"  [{c.get('id') or 'Missing ID'}] \"{c.get('quote', '')}\"")
    return "\n".join(lines)


def _render_model(command: str, data: dict[str, Any]) -> str:
    if command == "model-detect":
        hw = data.get("hardware") or {}
        tier = (data.get("recommended_tier") or {}).get("tier", "unknown")
        servers = data.get("detected_servers") or []
        slots = data.get("recommended_slots") or {}
        lines = [
            _heading(f"Local Model Detection ({tier})"),
            f"  Hardware: {hw.get('cpu_brand') or hw.get('arch', '?')} | "
            f"{hw.get('total_ram_gb', 0):.1f} GB RAM | {hw.get('free_disk_gb', 0):.1f} GB free disk",
            f"  Context:  {data.get('recommended_context_tokens', '-')} tokens | Applied: {bool(data.get('applied'))}",
            f"  Servers:  {len(servers)}",
        ]
        for server in servers:
            state = "auth required" if server.get("auth_required") else "reachable"
            lines.append(
                f"  - {server.get('endpoint')} ({server.get('engine', 'unknown')}) [{state}] "
                f"({len(server.get('models') or [])} models)"
            )
        lines.append("  Recommended Slots:")
        for slot in ("llm_local", "vlm_local", "asr"):
            val = slots.get(slot)
            if isinstance(val, dict):
                lines.append(f"  - {slot}: {val.get('model')} @ {val.get('endpoint')}")
            else:
                lines.append(f"  - {slot}: (none)")
        for warning in data.get("warnings") or []:
            lines.append(f"  ! {warning}")
        return "\n".join(lines)
    if command == "model-status":
        lines = [
            _heading("Model Runtime Status"),
            f"  Vault:      {data.get('vault_path', '-')}",
            f"  Tier:       {(data.get('recommended_tier') or {}).get('tier', 'unknown')}",
            f"  ASR Source: {data.get('asr_resolution_source', 'unconfigured')}",
        ]
        for slot in ("llm_local", "vlm_local", "asr", "llm_strong"):
            value = (data.get("slots") or {}).get(slot)
            if isinstance(value, dict):
                reach = value.get("reachable")
                tag = " [ONLINE]" if reach is True else (" [OFFLINE]" if reach is False else "")
                lines.append(f"  - {slot:10s} {value.get('model') or '-'} @ {value.get('endpoint') or '-'}{tag}")
            else:
                lines.append(f"  - {slot:10s} (not configured)")
        for warning in data.get("warnings") or []:
            lines.append(f"  ! {warning}")
        return "\n".join(lines)
    if command == "model-setup":
        lines = [_heading(f"Model Setup ({data.get('preset', '-')})")]
        for slot, value in (data.get("models") or {}).items():
            lines.append(f"  - {slot:10s} {value.get('model')} @ {value.get('endpoint')}")
        for hint in data.get("setup_hints") or []:
            lines.append(f"  Note: {hint}")
        return "\n".join(lines)
    if command == "model-configure":
        cfg = data.get("config") or {}
        return "\n".join(
            [
                _heading(f"Configured Model Slot: {data.get('slot', '-')}"),
                f"  Model:    {cfg.get('model', '-')}",
                f"  Endpoint: {cfg.get('endpoint', '-')}",
            ]
        )
    return _render_generic(command, data)


def render_human_error(command: str, exc: WikiError) -> str:
    """Render a WikiError cleanly for human terminal inspection."""
    err_stream = sys.stderr
    header = _style(f"Error [{exc.error_code}]", "1;31", stream=err_stream)
    lines: list[str] = [f"{header} ({command}): {exc.message}"]
    if exc.stage:
        lines.append(f"  Stage: {exc.stage}")

    hints = exc.repair_hints or {}
    if hints:
        handled: set[str] = set()
        for key, label in (
            ("action", "Action"),
            ("hint", "Hint"),
            ("command", "Command"),
            ("resolution_order", "Resolution Order"),
        ):
            if key in hints and hints[key]:
                lines.append(f"  {label}: {hints[key]}")
                handled.add(key)

        if "example_commands" in hints and isinstance(hints["example_commands"], list):
            lines.append("  Example Commands:")
            for cmd in hints["example_commands"]:
                lines.append(f"    {cmd}")
            handled.add("example_commands")

        if "closest_lines" in hints and isinstance(hints["closest_lines"], list):
            lines.append("  Closest Lines:")
            for item in hints["closest_lines"]:
                if isinstance(item, dict):
                    lines.append(f"    L{item.get('line', '?')}: {item.get('preview', '')}")
                else:
                    lines.append(f"    {item}")
            handled.add("closest_lines")

        remaining = {k: v for k, v in hints.items() if k not in handled and v not in (None, "", [], {})}
        if remaining:
            lines.append("  Details:")
            for key, value in remaining.items():
                if isinstance(value, (dict, list)):
                    formatted = json.dumps(value, ensure_ascii=False)
                    lines.append(f"    {key}: {formatted}")
                else:
                    lines.append(f"    {key}: {value}")

    return "\n".join(lines)
