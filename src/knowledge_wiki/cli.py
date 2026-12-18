"""Command-line interface for Knowledge Wiki."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Any

from . import __version__
from .asr import resolve_asr_adapter
from .asr_manager import (
    DEFAULT_ASR_IDLE_TIMEOUT,
    asr_status,
    configure_asr,
    disable_asr,
    restart_local_asr,
    setup_local_asr,
    start_local_asr,
    stop_local_asr,
    tail_asr_log,
    watch_local_asr,
)
from .auto_digest import configure_auto_digest, read_auto_digest_config
from .capture import capture_url, import_local_file, read_source_evidence
from .demo import create_demo_vault
from .digest import (
    DIGEST_DEPTHS,
    TRANSLATION_MODES,
    validate_digest,
    validate_translation,
)
from .dream import prepare_dream
from .errors import ErrorCode, WikiError, error_response, ok_response
from .evidence import PAGE_TYPES
from .feed_scheduler import (
    feed_schedule_status,
    install_feed_schedule,
    render_feed_schedule_config,
    uninstall_feed_schedule,
)
from .feed_sync import sync_state_file, sync_subscriptions
from .feeds import (
    add_subscription,
    check_subscriptions,
    list_episodes,
    list_subscriptions,
    remove_subscription,
    update_subscription_policy,
)
from .human_format import render_human_error, render_human_response
from .installer import (
    CLI_NAME,
    build_agent_launch_plan,
    launch_agent,
    render_mcp_client_config,
    run_doctor,
    run_interactive_setup,
    uninstall_knowledge_wiki,
)
from .lint import lint_vault
from .mcp_server import serve_stdio
from .model_client import (
    SUPPORTED_PROVIDERS,
    configure_model_slot,
    detect_local_models,
    get_model_status,
    setup_model_preset,
)
from .proposals import (
    amend_proposal,
    create_revert_proposal,
    list_proposals,
    prepare_ingest,
    reject_proposal,
    review_proposal,
    seal_proposal,
)
from .publish import amend_and_publish, publish_proposal, seal_and_publish
from .query import list_topics, search_wiki, show_topic, vault_status
from .transactions import recover_vault
from .updater import run_update
from .vault import (
    AUTONOMY_MODES,
    init_vault,
    load_vault,
    read_autonomy_mode,
    read_preferred_language,
    resolve_vault_path,
    write_autonomy_mode,
    write_preferred_language,
)


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _emit_result(
    command: str,
    data: dict[str, Any],
    *,
    human: bool = False,
    vault_path: Path | None = None,
) -> None:
    if human:
        sys.stdout.write(render_human_response(command, data, vault_path=vault_path) + "\n")
        return
    _emit(ok_response(command, data))


def _emit_error(command: str, exc: WikiError, *, human: bool = False) -> None:
    if human:
        sys.stderr.write(render_human_error(command, exc) + "\n")
        return
    _emit(error_response(command, exc))


def _stderr_progress(msg: str) -> None:
    if os.environ.get("TRANSFOLIO_QUIET", "").strip().lower() in {"1", "true", "yes"}:
        return
    print(msg, file=sys.stderr, flush=True)


def _add_human_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--human",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Render human-readable terminal output instead of JSON.",
    )


def _add_briefing_options(parser: argparse.ArgumentParser) -> None:
    _add_human_option(parser)
    parser.add_argument("--vault", default=argparse.SUPPRESS)
    parser.add_argument("--period", choices=("daily", "weekly"), default=argparse.SUPPRESS)
    parser.add_argument("--date", metavar="YYYY-MM-DD", default=argparse.SUPPRESS)
    parser.add_argument("--week", metavar="YYYY-Www", default=argparse.SUPPRESS)


def _resolve_vault_arg(vault_opt: str | None) -> Path:
    return resolve_vault_path(vault_opt)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=CLI_NAME,
        description="TransFolio CLI: local-first research vault, capture, and wiki workflow.",
        epilog=(
            "Capture and import save source material. Runtime commands invoke the selected model and external "
            "backends may incur charges. Publish or an explicit --publish in autonomous mode writes to the local "
            "wiki and Git. Sharing content publicly requires separate authorization."
        ),
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--vault",
        default=None,
        help="Path to the Vault (defaults to TRANSFOLIO_VAULT, KW_VAULT, current/parent Vault root, or ./vault).",
    )
    parser.add_argument(
        "--human",
        action="store_true",
        default=False,
        help="Render human-readable terminal output instead of JSON.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # folio init [vault]
    p_init = sub.add_parser(
        "init", help="Initialize a dedicated Vault and Git repository."
    )
    _add_human_option(p_init)
    p_init.add_argument(
        "target_vault",
        nargs="?",
        default="./vault",
        help="Target directory for the new Vault (default: ./vault).",
    )
    p_init.add_argument(
        "--attachments",
        default=None,
        help="External directory for raw PDFs and media attachments.",
    )

    p_init.add_argument("--preferred-language", help="Preferred language tag (defaults to the system language).")
    p_init.add_argument(
        "--autonomy",
        choices=list(AUTONOMY_MODES),
        default=None,
        help="Vault autonomy mode: supervised (default, approval required) or autonomous (allow explicit --publish).",
    )
    p_config = sub.add_parser("config", help="Read or set Vault preferences (language and autonomy mode).")
    _add_human_option(p_config)
    p_config.add_argument("--preferred-language", help="Save a preferred language tag, such as en or zh-CN.")
    p_config.add_argument(
        "--autonomy",
        choices=list(AUTONOMY_MODES),
        default=None,
        help="Set Vault autonomy mode: supervised (approval required) or autonomous (allow explicit --publish).",
    )

    # folio capture <url-or-local-pdf>
    p_cap = sub.add_parser(
        "capture",
        help="Capture an arXiv paper, YouTube video, podcast (RSS / Apple / Xiaoyuzhou), web article, or local PDF into sources/.",
    )
    _add_human_option(p_cap)
    p_cap.add_argument(
        "url",
        help="Source URL (arXiv, YouTube, RSS/Apple/Xiaoyuzhou podcast, web article/PDF) or local .pdf path.",
    )
    p_cap.add_argument(
        "--asr",
        default="auto",
        help="ASR backend (auto | none | qwen3-asr | whisper | openai-compatible; default: auto uses Vault config if set).",
    )
    p_cap.add_argument(
        "--asr-endpoint",
        default=None,
        help="Optional ASR HTTP endpoint override.",
    )
    p_cap.add_argument(
        "--asr-model",
        default=None,
        help="Optional ASR model name override.",
    )
    p_cap.add_argument(
        "--lang", default="auto", help="Source language hint (e.g. en, zh, auto)."
    )
    p_cap.add_argument(
        "--download-media",
        action="store_true",
        help="Download raw PDF or audio into the configured attachments directory.",
    )
    p_cap.add_argument("--local-only", action="store_true", help="Keep this source local-only.")
    p_cap.add_argument(
        "--episode",
        default=None,
        help="Optional episode title/GUID substring when capturing from a multi-episode RSS feed.",
    )

    # folio import <path>
    p_imp = sub.add_parser(
        "import",
        help="Import an existing local PDF, Markdown, HTML, subtitle, or transcript file.",
    )
    _add_human_option(p_imp)
    p_imp.add_argument("path", help="Local file path to import.")
    p_imp.add_argument(
        "--kind",
        required=True,
        choices=["paper", "transcript", "article"],
        help="Normalized source kind.",
    )
    p_imp.add_argument("--title", default=None, help="Optional display title.")
    p_imp.add_argument(
        "--source-id", default=None, help="Optional stable source ID override."
    )
    p_imp.add_argument("--url", default=None, help="Optional provenance URL to record with the import.")
    p_imp.add_argument(
        "--lang",
        default="unknown",
        help="Language tag for imported subtitles/transcripts.",
    )
    p_imp.add_argument(
        "--public-safe",
        action="store_true",
        help="Allow external processing of this import, subject to prior privacy restrictions and Vault policy.",
    )
    p_imp.add_argument(
        "--local-only", action="store_true", help="Keep this import local-only (default). Incompatible with --public-safe.",
    )

    # folio validate-digest <source-id> <digest.md>
    p_val = sub.add_parser(
        "validate-digest",
        help="Validate a library digest against its source evidence.",
    )
    _add_human_option(p_val)
    p_val.add_argument("source_id", help="Registered source ID.")
    p_val.add_argument(
        "digest_path", help="Vault-relative or absolute path to digest Markdown."
    )
    p_val.add_argument(
        "--version",
        default=None,
        help="Specific source version (defaults to current_version).",
    )
    p_val.add_argument(
        "--depth",
        choices=DIGEST_DEPTHS,
        help="Validation depth (defaults to frontmatter depth, or deep if absent).",
    )

    p_translation = sub.add_parser(
        "validate-translation",
        help="Validate a full or bilingual library translation against its source evidence.",
    )
    _add_human_option(p_translation)
    p_translation.add_argument("source_id", help="Registered source ID.")
    p_translation.add_argument("translation_path", help="Vault-relative or absolute path to translation.md.")
    p_translation.add_argument("--version", help="Specific source version (defaults to current_version).")
    p_translation.add_argument(
        "--mode",
        choices=TRANSLATION_MODES,
        help="Validation mode (defaults to frontmatter translation_mode, or full if absent).",
    )

    # folio sources (read-only list)
    p_sources = sub.add_parser("sources", help="List registered sources in the Vault (read-only).")
    _add_human_option(p_sources)

    # folio evidence <source-id> (read-only chunked reader with line numbers)
    p_ev = sub.add_parser(
        "evidence",
        help="Read a line-numbered window of a source's evidence.md (read-only).",
    )
    _add_human_option(p_ev)
    p_ev.add_argument("source_id", help="Registered source ID.")
    p_ev.add_argument(
        "--version",
        default=None,
        help="Specific source version (defaults to current_version).",
    )
    p_ev.add_argument(
        "--start-line",
        type=int,
        default=1,
        help="1-based starting line number (default: 1).",
    )
    p_ev.add_argument(
        "--max-lines",
        type=int,
        default=200,
        help="Maximum number of lines to return (default: 200).",
    )

    feed_url_help = (
        "URL for a YouTube channel or playlist, a podcast RSS/Atom feed, an Apple Podcasts show, "
        "or a public company investor relations (IR) RSS/Atom feed."
    )
    p_eps = sub.add_parser(
        "episodes",
        help="List recent YouTube videos, podcast episodes, or company IR feed items (read-only).",
    )
    _add_human_option(p_eps)
    p_eps.add_argument("url", help=feed_url_help)
    p_eps.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Maximum number of recent items to list (default: 10).",
    )
    p_eps.add_argument(
        "--include-shorts",
        action="store_true",
        help="Include YouTube Shorts / short clips (<= 3 min) when listing a YouTube channel.",
    )

    # folio feed {add,list,remove,check}
    p_feed = sub.add_parser(
        "feed",
        help="Follow YouTube channels and playlists, podcasts, company IR feeds, or arXiv research topics.",
    )
    feed_sub = p_feed.add_subparsers(dest="feed_action", required=True)

    p_fadd = feed_sub.add_parser(
        "add",
        help="Add a subscription for a YouTube channel or playlist, podcast, company IR feed, or research topic.",
    )
    _add_human_option(p_fadd)
    p_fadd.add_argument(
        "url",
        nargs="?",
        default=None,
        help=feed_url_help,
    )
    p_fadd.add_argument(
        "--topic",
        default=None,
        dest="query",
        help="Research topic query to track on arXiv (e.g. 'agent distillation').",
    )
    p_fadd.add_argument("--name", default=None, help="Optional display name override.")
    p_fadd.add_argument(
        "--categories",
        default=None,
        help="Optional comma-separated arXiv categories (e.g. cs.AI,cs.CL).",
    )
    p_fadd.add_argument(
        "--link-topic",
        default=None,
        help="Optional Vault wiki topic ID to associate with this subscription.",
    )
    p_fadd.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Number of recent items to preview on subscribe.",
    )
    p_fadd.add_argument("--mode", choices=["notify", "capture", "skim", "digest"], default=None)
    p_fadd.add_argument("--auto-since", default=None)
    p_fadd.add_argument("--min-duration", type=int, default=None)
    p_fadd.add_argument("--exclude-keywords", default=None)
    p_fadd.add_argument("--backfill-limit", type=int, default=None)
    p_fadd.add_argument("--region", metavar="CC", help="Fallback Apple Podcasts storefront.")
    p_fadd.add_argument("--rss-fallback", metavar="URL", help="Public RSS fallback for a Bilibili channel.")
    p_fadd.add_argument("--show-group", metavar="ID", help="Associate video and podcast subscriptions for one show.")
    p_fadd.add_argument(
        "--include-shorts",
        action="store_true",
        help="Include YouTube Shorts / short clips in the initial preview.",
    )

    p_flist = feed_sub.add_parser("list", help="List all subscriptions in the Vault (read-only).")
    _add_human_option(p_flist)

    p_frem = feed_sub.add_parser(
        "remove",
        help="Unsubscribe from a feed (never deletes captured sources or wiki pages).",
    )
    _add_human_option(p_frem)
    p_frem.add_argument("sub_id", help="Subscription ID to remove.")

    p_fchk = feed_sub.add_parser(
        "check",
        help="Check one or all subscriptions for new uncaptured items.",
    )
    _add_human_option(p_fchk)
    p_fchk.add_argument(
        "sub_id",
        nargs="?",
        default=None,
        help="Optional subscription ID (omit to check all).",
    )
    p_fchk.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Maximum items to inspect per subscription.",
    )
    p_fchk.add_argument(
        "--mark-seen",
        action="store_true",
        help="Record inspected items into seen_item_ids watermark.",
    )
    p_fchk.add_argument(
        "--include-shorts",
        action="store_true",
        help="Include YouTube Shorts / short clips (<= 3 min) when checking YouTube channels.",
    )
    p_policy = feed_sub.add_parser(
        "policy", help="Update subscription automation policy."
    )
    _add_human_option(p_policy)
    p_policy.add_argument("sub_id")
    p_policy.add_argument("--mode", choices=["notify", "capture", "skim", "digest"])
    p_policy.add_argument("--auto-since")
    p_policy.add_argument("--min-duration", type=int)
    p_policy.add_argument("--exclude-keywords")
    p_policy.add_argument("--backfill-limit", type=int, default=None)
    p_policy.add_argument("--region", metavar="CC", help="Fallback Apple Podcasts storefront.")
    p_policy.add_argument("--rss-fallback", metavar="URL", help="Public RSS fallback for a Bilibili channel.")
    p_policy.add_argument("--show-group", metavar="ID", help="Associate video and podcast subscriptions for one show.")

    p_sync = feed_sub.add_parser(
        "sync", help="Discover and capture eligible subscription updates."
    )
    _add_human_option(p_sync)
    p_sync.add_argument("sub_id", nargs="?", default=None)
    p_sync.add_argument("--limit", type=int, default=10)
    p_sync.add_argument("--max-items", type=int, default=3)
    p_sync.add_argument("--max-asr-minutes", type=int, default=180)
    p_sync.add_argument("--asr", default="auto")
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument(
        "--clippings-only", action="store_true",
        help="Import local notes/clippings files without checking subscriptions.",
    )
    p_sync.add_argument("--retry-failed", action="store_true")
    p_sync.add_argument("--window")
    p_sync.add_argument("--include-backfill", action="store_true")
    p_sync.add_argument("--ac-only", action="store_true")
    p_sync.add_argument("--prevent-sleep", action="store_true")
    p_sync.add_argument("--with-digest", action="store_true")
    p_sync.add_argument("--build-briefing", action="store_true", help="Build deterministic daily and due weekly briefings after sync.")
    p_sync.add_argument("--dream", action="store_true", help="After sync, use rule candidates for Dreaming synthesis. The selected backend receives topic content and evidence and may charge for inference. With --dry-run, preview the rule candidates only.")
    p_sync.add_argument("--dream-ai-router", action="store_true", help="With --dream, use the selected Dreaming backend to compare topic and recent source metadata. Adds a separate inference request that may incur charges, including in dry-run.")
    p_sync.add_argument("--dream-max-topics", type=int, default=None, help="Maximum topics to Dream per sync run.")
    p_sync.add_argument(
        "--dream-backend",
        choices=["auto", "pi", "api", "local"],
        default=None,
        help="Runtime backend for automatic Dreaming (auto | pi | api | local).",
    )
    p_sync.add_argument("--max-digests", type=int, default=None)
    p_sync.add_argument(
        "--digest-backend", choices=["auto", "local", "pi", "codex", "claude", "command"], default=None
    )
    p_dcfg = feed_sub.add_parser(
        "digest-config", help="Inspect or configure guarded automatic digests."
    )
    _add_human_option(p_dcfg)
    dcfg_switch = p_dcfg.add_mutually_exclusive_group()
    dcfg_switch.add_argument("--enable", action="store_true")
    dcfg_switch.add_argument("--disable", action="store_true")
    p_dcfg.add_argument("--max-per-run", type=int)
    p_dcfg.add_argument("--max-per-day", type=int)
    p_dcfg.add_argument("--max-source-chars", type=int)
    p_dcfg.add_argument("--backend", choices=["auto", "local", "pi", "codex", "claude", "command"])
    p_dcfg.add_argument("--command-template")

    p_sched = feed_sub.add_parser(
        "schedule", help="Manage automated feed sync schedule."
    )
    sched_sub = p_sched.add_subparsers(dest="schedule_action", required=True)
    p_inst = sched_sub.add_parser("install")
    _add_human_option(p_inst)
    p_inst.add_argument("--every")
    p_inst.add_argument("--at")
    p_inst.add_argument("--max-items", type=int, default=3)
    p_inst.add_argument("--max-asr-minutes", type=int, default=180)
    p_inst.add_argument("--asr", default="auto")
    p_inst.add_argument("--no-load", action="store_true")
    for flag in ("window",):
        p_inst.add_argument("--" + flag)
    for flag in ("include-backfill", "ac-only", "prevent-sleep", "with-digest"):
        p_inst.add_argument("--" + flag, action="store_true")
    p_inst.add_argument("--max-digests", type=int, default=None)
    p_inst.add_argument(
        "--digest-backend", choices=["auto", "local", "pi", "codex", "claude", "command"], default=None
    )
    p_stat = sched_sub.add_parser("status")
    _add_human_option(p_stat)
    p_stat.add_argument("--lines", type=int, default=10)
    p_un = sched_sub.add_parser("uninstall")
    _add_human_option(p_un)
    p_un.add_argument("--no-unload", action="store_true")
    p_fprint = sched_sub.add_parser(
        "print-config",
        help="Render ready-to-paste systemd user unit or crontab config (read-only).",
    )
    _add_human_option(p_fprint)
    p_fprint.add_argument("target", choices=["systemd", "cron"])
    p_fprint.add_argument("--every")
    p_fprint.add_argument("--at")
    p_fprint.add_argument("--max-items", type=int, default=3)
    p_fprint.add_argument("--max-asr-minutes", type=int, default=180)
    p_fprint.add_argument("--asr", default="auto")
    for flag in ("window",):
        p_fprint.add_argument("--" + flag)
    for flag in ("include-backfill", "ac-only", "prevent-sleep", "with-digest"):
        p_fprint.add_argument("--" + flag, action="store_true")
    p_fprint.add_argument("--max-digests", type=int, default=None)
    p_fprint.add_argument(
        "--digest-backend", choices=["auto", "local", "pi", "codex", "claude", "command"], default=None
    )

    prepare = sub.add_parser(
        "prepare", help="Snapshot a topic and its authorized sources."
    )
    _add_human_option(prepare)
    prepare.add_argument("topic")
    prepare.add_argument("--promote-topic-local-only", action="store_true", help="Promote this published topic to local-only.")
    prepare.add_argument(
        "--dream",
        action="store_true",
        help="Review current evidence for a published topic.",
    )
    prepare.add_argument(
        "--source",
        action="append",
        default=[],
        help="Source to include. Required for ingest.",
    )
    prepare.add_argument(
        "--remove-source",
        action="append",
        default=[],
        help="Remove a published source during Dreaming.",
    )
    prepare.add_argument("--title")

    seal = sub.add_parser("seal", help="Verify and seal a candidate for review.")
    _add_human_option(seal)
    seal.add_argument("run_id")
    amend = sub.add_parser("amend", help="Verify and seal a replacement revision.")
    _add_human_option(amend)
    amend.add_argument("proposal_id")
    amend.add_argument("--revision", type=int, required=True)
    for draft in (seal, amend):
        draft.add_argument("candidate", type=Path)
        draft.add_argument("--summary", type=Path, required=True)
        draft.add_argument("--model-id")
        draft.add_argument(
            "--publish",
            action="store_true",
            help="Authorize this verified revision to be written to the local wiki and Git in autonomous mode.",
        )

    review = sub.add_parser(
        "review", help="Read a sealed revision and its baseline status."
    )
    _add_human_option(review)
    review.add_argument("proposal_id")
    review.add_argument("--revision", type=int)

    proposals_p = sub.add_parser(
        "proposals", help="List proposals in the Vault (read-only)."
    )
    _add_human_option(proposals_p)
    proposals_p.add_argument(
        "--status",
        default="pending",
        choices=["pending", "published", "rejected", "superseded", "all"],
        help="Filter proposals by status (default: pending).",
    )
    proposals_p.add_argument("--topic", default=None, help="Optional topic ID filter.")

    p_status = sub.add_parser(
        "status",
        help="Show a read-only overview of sources, published topics, and pending proposals.",
    )
    _add_human_option(p_status)
    p_status.add_argument("--vault", default=argparse.SUPPRESS, help="Path to the Vault.")

    publish = sub.add_parser("publish", help="Publish an explicitly approved revision.")
    _add_human_option(publish)
    publish.add_argument("proposal_id")
    publish.add_argument("--revision", type=int, required=True)
    publish.add_argument("--seal", required=True)

    reject = sub.add_parser("reject", help="Reject a pending revision.")
    _add_human_option(reject)
    reject.add_argument("proposal_id")
    reject.add_argument("--revision", type=int, required=True)
    reject.add_argument("--reason")

    revert = sub.add_parser(
        "revert", help="Prepare a review proposal to revert one formal topic commit."
    )
    _add_human_option(revert)
    revert.add_argument("commit")
    revert.add_argument("--reason")
    p_recover = sub.add_parser("recover", help="Reconcile interrupted publication transactions.")
    _add_human_option(p_recover)

    p_topics = sub.add_parser("topics", help="List published topics.")
    _add_human_option(p_topics)
    show = sub.add_parser(
        "show", help="Read a published topic and its verified evidence."
    )
    _add_human_option(show)
    show.add_argument("topic")
    search = sub.add_parser("search", help="Search published topics.")
    _add_human_option(search)
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=10)
    p_lint = sub.add_parser("lint", help="Inspect published wiki health without changing the Vault.")
    _add_human_option(p_lint)

    # folio doctor & folio setup
    p_doc = sub.add_parser(
        "doctor",
        help="Inspect Python, Git, Obsidian, local ASR, and installed skills (read-only).",
    )
    _add_human_option(p_doc)
    p_doc.add_argument("--vault", default=argparse.SUPPRESS, help="Path to the Vault to inspect.")
    p_doc.add_argument(
        "--bin-dir",
        default=None,
        help="Directory to check for the `folio` command (default: ~/.local/bin).",
    )

    p_update = sub.add_parser(
        "update",
        help="Check for or apply safe TransFolio updates (Git checkout or package install).",
    )
    _add_human_option(p_update)
    p_update.add_argument(
        "--check",
        action="store_true",
        help="Check for updates without modifying files, dependencies, or shims.",
    )
    p_update.add_argument(
        "--remote",
        default=None,
        help="Git remote override for checkout installations.",
    )
    p_update.add_argument(
        "--branch",
        default=None,
        help="Git branch override for checkout installations.",
    )
    p_update.add_argument(
        "--skip-deps",
        action="store_true",
        help="Skip syncing project .venv dependencies after updating.",
    )
    p_update.add_argument(
        "--sync-deps",
        action="store_true",
        help="Force syncing project .venv dependencies even if pyproject.toml is unchanged.",
    )
    p_update.add_argument(
        "--bin-dir",
        default=None,
        help="Directory containing managed launchers to refresh (default: ~/.local/bin).",
    )

    p_setup = sub.add_parser(
        "setup",
        help="Interactive installer for the `folio` command, Agent Skills, and Vault init.",
    )
    p_setup.add_argument(
        "--yes",
        action="store_true",
        help="Accept recommended defaults non-interactively.",
    )
    p_setup.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove managed launchers and skill symlinks (never deletes Vaults).",
    )
    p_setup.add_argument(
        "--bin-dir",
        default=None,
        help="Target bin directory for the `folio` command (default: ~/.local/bin).",
    )
    p_setup.add_argument(
        "--target-vault", default=None, help="Vault directory path to initialize."
    )
    p_setup.add_argument(
        "--attachments", default=None, help="External attachments directory path."
    )
    p_setup.add_argument("--preferred-language", help="Preferred language tag for the new Vault.")
    p_setup.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit JSON result instead of interactive terminal summary.",
    )

    # folio asr {setup,configure,disable,start,status,stop}
    p_asr = sub.add_parser(
        "asr",
        help="Configure OpenAI-compatible ASR endpoints or manage isolated local Qwen3-ASR / Whisper server.",
    )
    asr_sub = p_asr.add_subparsers(dest="asr_action", required=True)

    p_asetup = asr_sub.add_parser(
        "setup",
        help="Install isolated .venv-asr preset (qwen3-asr or whisper) and save Vault config.",
    )
    _add_human_option(p_asetup)
    p_asetup.add_argument(
        "--engine",
        default="qwen3-asr",
        choices=["qwen3-asr", "whisper"],
        help="Local ASR preset engine (default: qwen3-asr).",
    )
    p_asetup.add_argument(
        "--model", default=None, help="Optional model repo/name override."
    )
    p_asetup.add_argument(
        "--port", type=int, default=8000, help="Local ASR HTTP port (default: 8000)."
    )
    p_asetup.add_argument(
        "--auto-start",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Automatically start local ASR daemon on demand during capture (default: enabled).",
    )
    p_asetup.add_argument(
        "--idle-timeout",
        type=int,
        default=DEFAULT_ASR_IDLE_TIMEOUT,
        help="Auto-shutdown after N idle seconds (default: 900; 0 disables).",
    )

    p_acfg = asr_sub.add_parser(
        "configure",
        help="Configure any local or cloud OpenAI-compatible /v1/audio/transcriptions endpoint.",
    )
    _add_human_option(p_acfg)
    p_acfg.add_argument(
        "--endpoint", required=True, help="Full /v1/audio/transcriptions HTTP(S) URL."
    )
    p_acfg.add_argument(
        "--model", required=True, help="Model name sent to the endpoint."
    )
    p_acfg.add_argument(
        "--engine",
        default="openai-compatible",
        help="Display backend label (default: openai-compatible).",
    )
    p_acfg.add_argument(
        "--api-key-env",
        default=None,
        help="Environment variable name holding the Bearer token (never stores raw secret).",
    )
    p_acfg.add_argument(
        "--auto-start",
        action="store_true",
        help="Auto-start managed local daemon if endpoint is localhost.",
    )

    p_adisable = asr_sub.add_parser("disable", help="Clear Vault default ASR configuration.")
    _add_human_option(p_adisable)

    def add_asr_start_options(
        parser: argparse.ArgumentParser, *, foreground: bool
    ) -> None:
        parser.add_argument(
            "--engine",
            default=None,
            choices=["qwen3-asr", "whisper"],
            help="Override engine preset.",
        )
        parser.add_argument("--model", default=None, help="Override model repo/name.")
        parser.add_argument(
            "--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)."
        )
        parser.add_argument(
            "--port",
            type=int,
            default=None,
            help="Bind port (default: Vault config or 8000).",
        )
        parser.add_argument(
            "--chunk-seconds",
            type=int,
            default=300,
            help="Long-audio chunk window in seconds (default: 300).",
        )
        parser.add_argument(
            "--idle-timeout",
            type=int,
            default=None,
            help="Auto-shutdown after N idle seconds (default: Vault config or 900; 0 disables).",
        )
        if foreground:
            parser.add_argument(
                "--foreground",
                action="store_true",
                help="Run server in foreground instead of daemonizing.",
            )

    p_astart = asr_sub.add_parser(
        "start", help="Start the managed local ASR HTTP server."
    )
    _add_human_option(p_astart)
    add_asr_start_options(p_astart, foreground=True)
    p_arestart = asr_sub.add_parser(
        "restart", help="Restart the managed local ASR HTTP server."
    )
    _add_human_option(p_arestart)
    add_asr_start_options(p_arestart, foreground=False)

    p_astatus = asr_sub.add_parser(
        "status",
        help="Inspect Vault ASR config, .venv-asr engines, and daemon /health (read-only).",
    )
    _add_human_option(p_astatus)
    p_astatus.add_argument(
        "--lines", type=int, default=8, help="Recent log lines to include (default: 8)."
    )
    p_awatch = asr_sub.add_parser(
        "watch", help="Show a live local ASR status dashboard."
    )
    p_awatch.add_argument("--interval", type=float, default=1.0)
    p_awatch.add_argument("--lines", type=int, default=8)
    p_awatch.add_argument("--once", action="store_true")
    p_alogs = asr_sub.add_parser("logs", help="Show local ASR server log tail.")
    p_alogs.add_argument("--lines", type=int, default=30)
    p_alogs.add_argument("-f", "--follow", action="store_true")
    p_astop = asr_sub.add_parser("stop", help="Stop the managed local ASR daemon.")
    _add_human_option(p_astop)

    # folio mcp (local stdio MCP server)
    p_mcp = sub.add_parser(
        "mcp",
        help="Run the zero-dependency local MCP stdio server for Coding Agents (Codex, Claude Code, etc.).",
    )
    _add_human_option(p_mcp)
    p_mcp.add_argument("--profile", choices=["bridge", "reader", "full"], default=None)
    p_mcp.add_argument("--print-config", choices=["claude-desktop", "cursor", "windsurf", "codex", "claude-code"], default=None)
    p_mcp.add_argument("--uvx", action="store_true")

    # folio agent (zero-friction launcher with local MCP pre-mounted)
    p_agent = sub.add_parser(
        "agent",
        help="Launch Codex or Claude Code with local Knowledge Wiki MCP and Vault pre-mounted.",
    )
    p_agent.add_argument(
        "--tool",
        default="auto",
        choices=["auto", "codex", "claude"],
        help="Agent CLI to launch (default: auto-detect codex then claude).",
    )

    p_agent.add_argument("--mcp-profile", choices=["bridge", "reader", "full"], default="bridge")
    p_agent.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resolved launch plan as JSON without starting the Agent.",
    )

    p_agent.add_argument(
        "agent_args",
        nargs=argparse.REMAINDER,
        help="Optional extra arguments passed through to the Agent CLI (prefix with --).",
    )

    p_demo = sub.add_parser("demo", help="Create a synthetic, public-safe demonstration Vault.")
    _add_human_option(p_demo)
    p_demo.add_argument("path", nargs="?", default="./transfolio-demo-vault")
    p_demo.add_argument("--force", action="store_true")

    p_model = sub.add_parser("model", help="Detect and configure local model runtimes.")
    model_sub = p_model.add_subparsers(dest="model_action", required=True)
    p_md = model_sub.add_parser("detect", help="Inspect local model servers (read-only unless --apply).")
    _add_human_option(p_md); p_md.add_argument("--vault", default=argparse.SUPPRESS); p_md.add_argument("--apply", action="store_true"); p_md.add_argument("--prefer", choices=["balanced", "bilingual", "strict-json"], default="bilingual")
    p_ms = model_sub.add_parser("setup", help="Configure model slots without downloading weights.")
    _add_human_option(p_ms); p_ms.add_argument("--vault", default=argparse.SUPPRESS); p_ms.add_argument("--preset", choices=["auto", "cloud-assist", "compact-8g", "baseline-16g", "pro-24g", "studio-32g-48g", "flagship-64g-plus", "external"], default="auto"); p_ms.add_argument("--prefer", choices=["balanced", "bilingual", "strict-json"], default="bilingual")
    for flag in ("endpoint", "chat-model", "vision-model", "asr-model", "api-key-env"): p_ms.add_argument("--"+flag)
    p_mc = model_sub.add_parser("configure", help="Configure one model slot.")
    _add_human_option(p_mc); p_mc.add_argument("--vault", default=argparse.SUPPRESS); p_mc.add_argument("--slot", choices=["chat", "vision", "asr", "llm_local", "vlm_local", "llm_strong"], required=True)
    p_mc.add_argument("--provider", choices=list(SUPPORTED_PROVIDERS), default=None, help="Wire protocol provider (openai_compatible | anthropic | gemini).")
    for flag in ("endpoint", "model", "api-key-env"): p_mc.add_argument("--"+flag)
    p_mc.add_argument("--max-context-tokens", type=int); thinking=p_mc.add_mutually_exclusive_group(); thinking.add_argument("--disable-thinking", dest="disable_thinking", action="store_true"); thinking.add_argument("--allow-thinking", dest="disable_thinking", action="store_false"); p_mc.set_defaults(disable_thinking=None)
    p_mst = model_sub.add_parser("status", help="Read model configuration and local reachability.")
    _add_human_option(p_mst); p_mst.add_argument("--vault", default=argparse.SUPPRESS)

    for name in ("skim", "translate", "digest"):
        op = sub.add_parser(name, help=f"Run local-first {name} processing for one source.")
        _add_human_option(op)
        op.add_argument("--vault", default=argparse.SUPPRESS)
        op.add_argument("source_id"); op.add_argument("--version")
        op.add_argument("--local", action="store_true")
        op.add_argument("--backend", choices=["auto", "local", "pi", "codex", "claude", "command"], default="auto")
        op.add_argument("--force", action="store_true")
        if name == "skim": op.add_argument("--refresh", action="store_true"); op.add_argument("--stale-model", action="store_true")
        if name == "translate": op.add_argument("--mode", choices=["full", "bilingual"], default="full")
        if name == "digest": op.add_argument("--depth", choices=["deep", "skim"], default="deep"); op.add_argument("--command-template")

    p_dream = sub.add_parser(
        "dream",
        help="Scan or autonomously execute rule- and AI-triggered Dreaming consolidation.",
    )
    dream_sub = p_dream.add_subparsers(dest="dream_action", required=True)

    p_dscan = dream_sub.add_parser(
        "scan",
        help="Scan Vault for Dreaming triggers (Stage 1 rules + optional Stage 2 AI router, read-only).",
    )
    _add_human_option(p_dscan)
    p_dscan.add_argument("--vault", default=argparse.SUPPRESS)
    p_dscan.add_argument("--days", type=int, default=None, help="Lookback window in days (0 = all ready sources).")
    dscan_ai = p_dscan.add_mutually_exclusive_group()
    dscan_ai.add_argument("--ai-router", dest="use_ai_router", action="store_true", help="Send topic and recent source metadata to the selected backend for a semantic preview. Inference may incur charges.")
    dscan_ai.add_argument("--no-ai-router", dest="use_ai_router", action="store_false")
    p_dscan.set_defaults(use_ai_router=False)
    p_dscan.add_argument("--no-new-topics", action="store_true", help="Skip emerging new-topic cluster detection.")
    p_dscan.add_argument("--backend", choices=["auto", "pi", "api", "local"], default=None)
    p_dscan.add_argument("--pi-model", default=None, help="Optional pi model pattern (e.g. anthropic/claude-sonnet-4-5).")
    p_dscan.add_argument("--force", action="store_true", help="Ignore topic cooldown window.")

    p_drun = dream_sub.add_parser(
        "run",
        help="Autonomously run triggered Dreaming and emerging-topic synthesis via TransFolio's Runtime.",
    )
    _add_human_option(p_drun)
    p_drun.add_argument("--vault", default=argparse.SUPPRESS)
    p_drun.add_argument("--max-topics", type=int, default=None, help="Maximum topics to process in this run.")
    p_drun.add_argument("--days", type=int, default=None, help="Lookback window in days (0 = all ready sources).")
    drun_ai = p_drun.add_mutually_exclusive_group()
    drun_ai.add_argument("--ai-router", dest="use_ai_router", action="store_true", help="Send topic and recent source metadata to the selected backend for semantic routing, including in dry-run. Inference may incur charges.")
    drun_ai.add_argument("--no-ai-router", dest="use_ai_router", action="store_false")
    p_drun.set_defaults(use_ai_router=None)
    p_drun.add_argument("--no-new-topics", action="store_true", help="Only update existing topics; skip new topic creation.")
    p_drun.add_argument("--backend", choices=["auto", "pi", "api", "local"], default=None)
    p_drun.add_argument("--pi-model", default=None, help="Optional pi model pattern.")
    p_drun.add_argument("--dry-run", action="store_true", help="Preview rule candidates without model calls or Vault changes. Add --ai-router for semantic preview.")
    p_drun.add_argument("--force", action="store_true", help="Ignore daily cap and topic cooldown.")
    drun_publish = p_drun.add_mutually_exclusive_group()
    drun_publish.add_argument("--publish", action="store_true", help="Authorize verified revisions from this run to be written to the local wiki and Git in autonomous mode.")
    drun_publish.add_argument("--no-publish", action="store_true", help="Seal pending proposals (default).")
    p_drun.add_argument("--build-briefing", action="store_true", help="Refresh today's daily briefing if any topic updated.")

    p_dconf = dream_sub.add_parser(
        "config",
        help="Inspect or configure automatic Dreaming and runtime backend defaults.",
    )
    _add_human_option(p_dconf)
    p_dconf.add_argument("--vault", default=argparse.SUPPRESS)
    dconf_en = p_dconf.add_mutually_exclusive_group()
    dconf_en.add_argument("--enable", action="store_true")
    dconf_en.add_argument("--disable", action="store_true")
    p_dconf.add_argument("--max-per-run", type=int, default=None)
    p_dconf.add_argument("--max-per-day", type=int, default=None)
    p_dconf.add_argument("--days", type=int, default=None)
    dconf_ai = p_dconf.add_mutually_exclusive_group()
    dconf_ai.add_argument("--ai-router", dest="use_ai_router", action="store_true")
    dconf_ai.add_argument("--no-ai-router", dest="use_ai_router", action="store_false")
    p_dconf.set_defaults(use_ai_router=None)
    dconf_new = p_dconf.add_mutually_exclusive_group()
    dconf_new.add_argument("--include-new-topics", dest="include_new_topics", action="store_true")
    dconf_new.add_argument("--no-new-topics", dest="include_new_topics", action="store_false")
    p_dconf.set_defaults(include_new_topics=None)
    p_dconf.add_argument("--min-cluster", type=int, default=None)
    p_dconf.add_argument("--cooldown-hours", type=int, default=None)
    p_dconf.add_argument("--backend", choices=["auto", "pi", "api", "local"], default=None)
    p_dconf.add_argument("--pi-model", default=None)

    p_synth = sub.add_parser(
        "synthesize",
        help="Compile and verify a wiki proposal via TransFolio's internal Runtime.",
    )
    _add_human_option(p_synth)
    p_synth.add_argument("--vault", default=argparse.SUPPRESS)
    p_synth.add_argument("topic", help="Lowercase kebab-case topic ID.")
    p_synth.add_argument("--source", action="append", required=True, help="Ready source ID to include (repeatable).")
    p_synth.add_argument("--title", required=True, help="Human-readable topic title.")
    p_synth.add_argument("--type", dest="page_type", choices=list(PAGE_TYPES), default="synthesis")
    p_synth.add_argument("--focus", default="", help="Optional synthesis angle or questions to prioritize.")
    p_synth.add_argument("--backend", choices=["auto", "pi", "api", "local"], default=None)
    p_synth.add_argument("--pi-model", default=None, help="Optional pi model pattern.")
    synth_publish = p_synth.add_mutually_exclusive_group()
    synth_publish.add_argument("--publish", action="store_true", help="Authorize this verified proposal to be written to the local wiki and Git in autonomous mode.")
    synth_publish.add_argument("--no-publish", action="store_true", help="Seal a pending proposal (default).")
    p_synth.add_argument("--promote-topic-local-only", action="store_true")

    p_ask = sub.add_parser(
        "ask",
        help="Strictly read-only Grounded Q&A and Unslop creator extraction over your Vault.",
    )
    _add_human_option(p_ask)
    p_ask.add_argument("--vault", default=argparse.SUPPRESS)
    p_ask.add_argument("question", help="Research question or extraction prompt.")
    p_ask.add_argument(
        "--mode",
        choices=["qa", "x_thread", "wechat", "xiaohongshu", "memo"],
        default="qa",
        help="Output preset (default: qa).",
    )
    p_ask.add_argument(
        "--include-sources",
        action="store_true",
        help="Include relevant supplemental sources for this question. By default, use published topics and their bound evidence.",
    )
    p_ask.add_argument(
        "--backend",
        choices=["auto", "pi", "api", "local"],
        help="Inference backend. Remote backends may process the question, matched topic text, and evidence excerpts where privacy rules allow.",
    )
    p_ask.add_argument("--pi-model", default=None, help="Optional pi model pattern.")

    p_ui = sub.add_parser(
        "ui",
        help="Launch the local loopback Companion Web UI (zero-terminal Morning Paper & Research Desk).",
    )
    p_ui.add_argument("--vault", default=argparse.SUPPRESS)
    p_ui.add_argument("--host", default="127.0.0.1", help="Loopback bind host (127.0.0.1 or localhost).")
    p_ui.add_argument("--port", type=int, default=7842, help="Local TCP port (default: 7842).")
    p_ui.add_argument("--no-browser", action="store_true", help="Start server without opening the browser.")

    polish = sub.add_parser("polish", help="Generate a validated standalone transcript polish.")
    _add_human_option(polish); polish.add_argument("--vault", default=argparse.SUPPRESS)
    polish.add_argument("source_id"); polish.add_argument("--version"); polish.add_argument("--mode", choices=["full", "bilingual"], default="full"); polish.add_argument("--force", action="store_true")

    p_discover = sub.add_parser(
        "discover",
        help="Discover and filter high-quality topic papers (arXiv + OpenAlex signals, read-only).",
    )
    _add_human_option(p_discover)
    p_discover.add_argument("--vault", default=argparse.SUPPRESS)
    p_discover.add_argument("query", help="Topic or keywords (e.g. 'JEPA', 'world models').")
    p_discover.add_argument(
        "--sort",
        choices=["hybrid", "citations", "recent", "relevance"],
        default="hybrid",
        help="Discovery strategy: hybrid (landmarks + frontier), citations, recent, or relevance.",
    )
    p_discover.add_argument(
        "--categories",
        default=None,
        help="Comma-separated arXiv categories (e.g. cs.CV,cs.LG,cs.AI).",
    )
    p_discover.add_argument("--since", type=int, default=None, help="Minimum publication year (e.g. 2023).")
    p_discover.add_argument("--min-citations", type=int, default=None, help="Minimum OpenAlex citation count.")
    p_discover.add_argument("--venue-only", action="store_true", help="Keep only papers with a peer-reviewed venue signal.")
    p_discover.add_argument("--with-code", action="store_true", help="Keep only papers with open code/project links.")
    p_discover.add_argument("--exclude", default=None, help="Comma-separated keywords to exclude from title/abstract.")
    p_discover.add_argument("--include-flagged", action="store_true", help="Include arXiv admin-flagged (withdrawn/overlap) papers.")
    p_discover.add_argument("--no-citations", action="store_true", help="Skip OpenAlex citation enrichment (arXiv only).")
    p_discover.add_argument("--limit", type=int, default=15, help="Maximum papers to return (1-50, default 15).")

    triage = sub.add_parser("triage", help="Score one or more sources for your interests.")
    _add_human_option(triage); triage.add_argument("--vault", default=argparse.SUPPRESS)
    triage.add_argument("source_ids", nargs="+"); triage.add_argument("--version"); triage.add_argument("--force", action="store_true")
    triage.add_argument(
        "--record",
        default=None,
        help="Persist a Host-Agent triage JSON file (or '-' for stdin) without calling a local LLM.",
    )
    triage.add_argument(
        "--model-id",
        default="host-agent",
        help="Provenance model_id when using --record (default: host-agent).",
    )

    briefing = sub.add_parser("briefing", help="Read or explicitly build daily and weekly briefings.")
    _add_briefing_options(briefing)
    briefing.add_argument("--show-skipped", action="store_true", default=argparse.SUPPRESS)
    briefing.add_argument(
        "--auto-build",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Explicitly allow a deterministic build if the issue is missing.",
    )
    briefing.add_argument(
        "--include-captured",
        action="store_true",
        default=argparse.SUPPRESS,
        help="With --auto-build, include newly captured sources without local triage/skim.",
    )
    briefing_sub = briefing.add_subparsers(dest="briefing_action")
    briefing_show = briefing_sub.add_parser("show", help="Read an issue without building by default.")
    _add_briefing_options(briefing_show)
    briefing_show.add_argument("--show-skipped", action="store_true", default=argparse.SUPPRESS)
    briefing_show.add_argument(
        "--auto-build",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Explicitly allow a deterministic build if the issue is missing.",
    )
    briefing_show.add_argument(
        "--include-captured",
        action="store_true",
        default=argparse.SUPPRESS,
        help="With --auto-build, include newly captured sources without local triage/skim.",
    )
    briefing_build = briefing_sub.add_parser("build", help="Generate and publish an issue.")
    _add_briefing_options(briefing_build)
    briefing_build.add_argument("--force", action="store_true")
    briefing_build.add_argument("--rerender-only", action="store_true")
    briefing_build.add_argument(
        "--include-captured",
        action="store_true",
        help="Include ready captured sources even without local-LLM triage or skim cards.",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command
    human = bool(getattr(args, "human", False))

    try:
        if cmd == "doctor":
            bin_dir = Path(args.bin_dir) if args.bin_dir else None
            resolved_vault = _resolve_vault_arg(args.vault)
            doctor_vault = (
                resolved_vault
                if (resolved_vault / ".knowledge-wiki" / "config.json").is_file()
                else None
            )
            _emit_result(cmd, run_doctor(bin_dir=bin_dir, vault_path=doctor_vault), human=human)
            return 0

        if cmd == "model":
            action=args.model_action; vault_path=_resolve_vault_arg(getattr(args,"vault",None)); has_vault=(vault_path/".knowledge-wiki/config.json").is_file()
            vault=load_vault(vault_path) if (action!="detect" or args.apply or has_vault) else None
            if action=="detect": data=detect_local_models(vault=vault,apply=args.apply,prefer=args.prefer)
            elif action=="setup": data=setup_model_preset(vault,preset=args.preset,prefer=args.prefer,endpoint=args.endpoint,chat_model=args.chat_model,vision_model=args.vision_model,asr_model=args.asr_model,api_key_env=args.api_key_env)
            elif action=="configure": data=configure_model_slot(vault,slot=args.slot,endpoint=args.endpoint,model=args.model,provider=args.provider,api_key_env=args.api_key_env,max_context_tokens=args.max_context_tokens,disable_thinking=args.disable_thinking)
            else: data=get_model_status(vault)
            _emit_result("model-"+action,data,human=human,vault_path=vault.root if vault else None); return 0

        if cmd == "update":
            bin_dir = Path(args.bin_dir) if args.bin_dir else None
            data = run_update(
                check_only=args.check,
                remote=args.remote,
                branch=args.branch,
                skip_deps=args.skip_deps,
                sync_deps=args.sync_deps,
                bin_dir=bin_dir,
                progress_fn=_stderr_progress,
            )
            _emit_result(cmd, data, human=human)
            return 0

        if cmd == "mcp":
            default_vault = Path(args.vault) if args.vault else None
            if args.print_config:
                _emit_result(
                    "mcp",
                    render_mcp_client_config(
                        args.print_config,
                        profile=args.profile,
                        vault_path=Path(args.vault) if args.vault else None,
                        use_uvx=args.uvx,
                        argv0=sys.argv[0],
                    ),
                    human=human,
                )
                return 0
            return serve_stdio(default_vault=default_vault, profile=args.profile or "full")

        if cmd == "demo":
            _emit_result(cmd, create_demo_vault(Path(args.path), force=args.force), human=human)
            return 0

        if cmd in {"skim", "translate", "digest"}:
            from .local_ops import run_digest, run_skim, run_translate
            vault = load_vault(_resolve_vault_arg(getattr(args, "vault", None)))
            if cmd == "skim": data = run_skim(vault, args.source_id, version=args.version, local=args.local, backend=args.backend, force=args.force, refresh=args.refresh, stale_model=args.stale_model)
            elif cmd == "translate": data = run_translate(vault, args.source_id, version=args.version, mode=args.mode, local=args.local, backend=args.backend, force=args.force)
            else: data = run_digest(vault, args.source_id, version=args.version, depth=args.depth, local=args.local, backend=args.backend, force=args.force, command_template=args.command_template, progress_fn=_stderr_progress)
            _emit_result(cmd, data, human=human, vault_path=vault.root); return 0

        if cmd == "polish":
            from .local_ops import run_polish
            vault = load_vault(_resolve_vault_arg(getattr(args, "vault", None)))
            data = run_polish(vault, args.source_id, version=args.version, mode=args.mode, force=args.force, progress_fn=_stderr_progress)
            _emit_result(cmd, data, human=human, vault_path=vault.root); return 0

        if cmd == "dream":
            from .auto_dream import (
                configure_dream,
                read_dream_config,
                run_auto_dream,
                scan_dream_candidates,
            )
            from .runtime import detect_pi_runtime

            vault = load_vault(_resolve_vault_arg(getattr(args, "vault", None)))
            action = args.dream_action
            if action == "scan":
                data = scan_dream_candidates(
                    vault,
                    days=args.days,
                    use_ai_router=args.use_ai_router,
                    include_new_topics=False if args.no_new_topics else None,
                    backend=args.backend,
                    pi_model=args.pi_model,
                    force=args.force,
                )
            elif action == "run":
                data = run_auto_dream(
                    vault,
                    max_topics=args.max_topics,
                    days=args.days,
                    use_ai_router=args.use_ai_router,
                    include_new_topics=False if args.no_new_topics else None,
                    backend=args.backend,
                    pi_model=args.pi_model,
                    dry_run=args.dry_run,
                    force=args.force,
                    auto_publish=args.publish,
                    build_briefing_after=args.build_briefing,
                    progress_fn=_stderr_progress,
                )
            else:
                mutating = any(
                    x is not None
                    for x in (
                        True if args.enable else (False if args.disable else None),
                        args.max_per_run,
                        args.max_per_day,
                        args.days,
                        args.use_ai_router,
                        args.include_new_topics,
                        args.min_cluster,
                        args.cooldown_hours,
                        args.backend,
                        args.pi_model,
                    )
                )
                if mutating:
                    data = configure_dream(
                        vault,
                        enabled=True if args.enable else (False if args.disable else None),
                        max_topics_per_run=args.max_per_run,
                        max_topics_per_day=args.max_per_day,
                        lookback_days=args.days,
                        use_ai_router=args.use_ai_router,
                        include_new_topics=args.include_new_topics,
                        min_cluster_size=args.min_cluster,
                        cooldown_hours=args.cooldown_hours,
                        backend=args.backend,
                        pi_model=args.pi_model,
                    )
                else:
                    from .vault import read_vault_config

                    rt = read_vault_config(vault).get("runtime")
                    rt = rt if isinstance(rt, dict) else {}
                    data = {
                        **read_dream_config(vault),
                        "runtime_backend": rt.get("backend", "auto"),
                        "pi_model": rt.get("pi_model"),
                        "pi_runtime": detect_pi_runtime(),
                    }
            _emit_result(f"dream-{action}", data, human=human, vault_path=vault.root)
            return 0

        if cmd == "synthesize":
            from .runtime import run_topic_synthesis

            vault = load_vault(_resolve_vault_arg(getattr(args, "vault", None)))
            data = run_topic_synthesis(
                vault,
                args.topic,
                args.source,
                title=args.title,
                page_type=args.page_type,
                focus=args.focus,
                backend=args.backend,
                pi_model=args.pi_model,
                auto_publish=args.publish,
                promote_topic_local_only=args.promote_topic_local_only,
                progress_fn=_stderr_progress,
            )
            _emit_result(cmd, data, human=human, vault_path=vault.root)
            return 0

        if cmd == "ask":
            from .runtime import run_grounded_qa

            vault = load_vault(_resolve_vault_arg(getattr(args, "vault", None)))
            data = run_grounded_qa(
                vault,
                args.question,
                mode=args.mode,
                include_sources=args.include_sources,
                backend=args.backend,
                pi_model=args.pi_model,
                progress_fn=_stderr_progress,
            )
            _emit_result(cmd, data, human=human, vault_path=vault.root)
            return 0

        if cmd == "ui":
            from .web_server import serve_companion_ui

            vault = load_vault(_resolve_vault_arg(getattr(args, "vault", None)))
            return serve_companion_ui(
                vault,
                host=args.host,
                port=args.port,
                open_browser=not args.no_browser,
            )

        if cmd == "discover":
            from .papers import discover_papers

            resolved_vault = _resolve_vault_arg(getattr(args, "vault", None))
            vault_obj = (
                load_vault(resolved_vault)
                if (resolved_vault / ".knowledge-wiki" / "config.json").is_file()
                else None
            )
            cats = [c.strip() for c in (args.categories or "").split(",") if c.strip()] or None
            excludes = [w.strip() for w in (args.exclude or "").split(",") if w.strip()] or None
            data = discover_papers(
                args.query,
                sort=args.sort,
                categories=cats,
                since_year=args.since,
                min_citations=args.min_citations,
                venue_only=bool(args.venue_only),
                with_code_only=bool(args.with_code),
                exclude_keywords=excludes,
                include_flagged=bool(args.include_flagged),
                enrich_citations=not bool(args.no_citations),
                limit=args.limit,
                vault=vault_obj,
            )
            _emit_result(cmd, data, human=human, vault_path=vault_obj.root if vault_obj else None)
            return 0

        if cmd == "triage":
            from .triage import record_triage, run_triage, run_triage_batch
            if len(args.source_ids) > 1 and args.version:
                raise WikiError(ErrorCode.INVALID_INPUT, "--version can only be used with one source.")
            vault = load_vault(_resolve_vault_arg(getattr(args, "vault", None)))
            if args.record is not None:
                if len(args.source_ids) != 1:
                    raise WikiError(ErrorCode.INVALID_INPUT, "--record accepts exactly one source_id.")
                raw_json = (
                    sys.stdin.read()
                    if args.record == "-"
                    else Path(args.record).read_text(encoding="utf-8")
                )
                try:
                    assessment = json.loads(raw_json)
                except ValueError as exc:
                    raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid JSON for --record: {exc}") from exc
                data = record_triage(
                    vault,
                    args.source_ids[0],
                    assessment,
                    version=args.version,
                    model_id=args.model_id,
                )
            else:
                data = run_triage(vault, args.source_ids[0], version=args.version, force=args.force) if len(args.source_ids) == 1 else run_triage_batch(vault, args.source_ids, force=args.force)
            _emit_result("triage", data, human=human, vault_path=vault.root); return 0

        if cmd == "briefing":
            from .briefing import build_briefing, show_briefing

            action = args.briefing_action or "show"
            cmd = f"briefing-{action}"
            period = getattr(args, "period", None)
            date_value = getattr(args, "date", None)
            week_value = getattr(args, "week", None)
            show_skipped = getattr(args, "show_skipped", False)
            auto_build = getattr(args, "auto_build", False)
            include_captured = getattr(args, "include_captured", False)
            if action == "build" and show_skipped:
                raise WikiError(ErrorCode.INVALID_INPUT, "--show-skipped is only available when reading an issue.")
            if action == "build" and auto_build:
                raise WikiError(ErrorCode.INVALID_INPUT, "--auto-build is only available when reading an issue.")
            vault = load_vault(_resolve_vault_arg(args.vault))
            if action == "show":
                data = show_briefing(
                    vault,
                    period=period,
                    date_value=date_value,
                    week_value=week_value,
                    show_skipped=show_skipped,
                    auto_build=auto_build,
                    include_captured=include_captured,
                )
            else:
                data = build_briefing(
                    vault, period=period, date_value=date_value, week_value=week_value,
                    force=args.force, rerender_only=args.rerender_only,
                    include_captured=include_captured,
                )
            _emit_result(cmd, data, human=human, vault_path=vault.root)
            return 0

        if cmd == "agent":
            extra = list(args.agent_args or [])
            if extra and extra[0] == "--":
                extra = extra[1:]
            resolved_vault = _resolve_vault_arg(args.vault)
            if args.dry_run:
                plan = build_agent_launch_plan(
                    vault_path=resolved_vault,
                    tool=args.tool,
                    extra_args=extra,
                    argv0=sys.argv[0],
                    mcp_profile=args.mcp_profile,
                )
                _emit_result(cmd, plan, human=human)
                return 0
            return launch_agent(
                vault_path=resolved_vault,
                tool=args.tool,
                extra_args=extra,
                argv0=sys.argv[0],
                mcp_profile=args.mcp_profile,
            )

        if cmd == "setup":
            bin_dir = Path(args.bin_dir) if args.bin_dir else None
            if args.uninstall:
                data = uninstall_knowledge_wiki(bin_dir=bin_dir)
                if args.json_output:
                    _emit(ok_response(cmd, data))
                else:
                    print("TransFolio 卸载完成（未触碰任何 Vault 数据）：")
                    removed_shims = data.get("removed_shims") or (
                        [data["removed_shim"]] if data.get("removed_shim") else []
                    )
                    for item in removed_shims:
                        print(f"  - 已移除命令: {item}")
                    for item in data["removed_skills"]:
                        print(f"  - 已移除 Skill 软链接: {item}")
                    for item in data.get("removed_mcp", []):
                        print(f"  - 已注销 MCP 服务: {item} (knowledge-wiki)")
                    if (
                        not removed_shims
                        and not data["removed_skills"]
                        and not data.get("removed_mcp")
                    ):
                        print("  - 未发现由本工具安装的命令、Skill 软链接或 MCP 服务。")
                return 0
            target_vault = Path(args.target_vault) if args.target_vault else None
            attachments = Path(args.attachments) if args.attachments else None
            try:
                data = run_interactive_setup(
                    bin_dir=bin_dir,
                    vault_path=target_vault,
                    attachments_dir=attachments,
                    preferred_language=args.preferred_language,
                    assume_yes=args.yes,
                    print_fn=(lambda _msg: None) if args.json_output else print,
                )
            except KeyboardInterrupt:
                if not args.json_output:
                    print("\n已取消安装，未修改任何文件。", file=sys.stderr)
                return 130
            if args.json_output:
                _emit(ok_response(cmd, data))
            return 130 if data.get("cancelled") else 0

        if cmd == "asr":
            action = args.asr_action
            maybe_vault = None
            resolved_vault_path = _resolve_vault_arg(args.vault)
            if (resolved_vault_path / ".knowledge-wiki" / "config.json").is_file():
                maybe_vault = load_vault(resolved_vault_path)

            if action == "setup":
                data = setup_local_asr(
                    maybe_vault,
                    engine=args.engine,
                    model=args.model,
                    port=args.port,
                    auto_start=args.auto_start,
                    idle_timeout=args.idle_timeout,
                    progress_fn=_stderr_progress,
                )
            elif action == "configure":
                target_v = load_vault(resolved_vault_path)
                data = configure_asr(
                    target_v,
                    endpoint=args.endpoint,
                    model=args.model,
                    engine=args.engine,
                    api_key_env=args.api_key_env,
                    auto_start=args.auto_start,
                )
            elif action == "disable":
                target_v = load_vault(resolved_vault_path)
                data = disable_asr(target_v)
            elif action == "start":
                data = start_local_asr(
                    vault=maybe_vault,
                    engine=args.engine,
                    model=args.model,
                    host=args.host,
                    port=args.port,
                    chunk_seconds=args.chunk_seconds,
                    idle_timeout=args.idle_timeout,
                    foreground=args.foreground,
                    progress_fn=_stderr_progress,
                )
            elif action == "restart":
                data = restart_local_asr(
                    vault=maybe_vault,
                    engine=args.engine,
                    model=args.model,
                    host=args.host,
                    port=args.port,
                    chunk_seconds=args.chunk_seconds,
                    idle_timeout=args.idle_timeout,
                    progress_fn=_stderr_progress,
                )
            elif action == "status":
                data = asr_status(vault=maybe_vault, log_lines=args.lines)
            elif action == "watch":
                return watch_local_asr(
                    vault=maybe_vault,
                    interval=args.interval,
                    log_lines=args.lines,
                    once=args.once,
                )
            elif action == "logs":
                return tail_asr_log(lines=args.lines, follow=args.follow)
            elif action == "stop":
                data = stop_local_asr()
            else:
                raise WikiError(
                    ErrorCode.INVALID_INPUT, f"Unknown asr action: {action}"
                )
            _emit_result(f"asr-{action}", data, human=human)
            return 0

        if cmd == "init":
            attachments = Path(args.attachments) if args.attachments else None
            data = init_vault(
                Path(args.target_vault),
                attachments_dir=attachments,
                preferred_language=args.preferred_language,
                autonomy_mode=args.autonomy,
            )
            _emit_result(cmd, data, human=human)
            return 0

        vault = load_vault(_resolve_vault_arg(args.vault))

        if cmd == "config":
            if args.preferred_language is None:
                preferred, configured = read_preferred_language(vault)
            else:
                preferred = write_preferred_language(vault, args.preferred_language)
                configured = True
            if args.autonomy is None:
                autonomy_mode, autonomy_configured = read_autonomy_mode(vault)
            else:
                autonomy_mode = write_autonomy_mode(vault, args.autonomy)
                autonomy_configured = True
            _emit_result(cmd, {
                "preferred_language": preferred,
                "preferred_language_configured": configured,
                "autonomy_mode": autonomy_mode,
                "autonomy_mode_configured": autonomy_configured,
            }, human=human)
            return 0

        if cmd == "capture":
            asr_adapter = resolve_asr_adapter(
                args.asr,
                endpoint=args.asr_endpoint,
                model=args.asr_model,
                vault=vault,
            )
            data = capture_url(
                vault,
                args.url,
                asr_adapter=asr_adapter,
                language=args.lang,
                download_media=args.download_media,
                episode_hint=args.episode,
                progress_fn=_stderr_progress,
                local_only=args.local_only,
            )
            _emit_result(cmd, data, human=human)
            return 0

        if cmd == "import":
            data = import_local_file(
                vault,
                Path(args.path),
                kind=args.kind,
                title=args.title,
                source_id=args.source_id,
                original_url=args.url,
                language=args.lang,
                public_safe=args.public_safe,
                local_only=args.local_only,
            )
            _emit_result(cmd, data, human=human)
            return 0

        if cmd in ("validate-digest", "validate-translation"):
            if cmd == "validate-translation":
                report = validate_translation(
                    vault, args.source_id, Path(args.translation_path), version=args.version, mode=args.mode,
                )
            else:
                report = validate_digest(
                    vault, args.source_id, Path(args.digest_path), version=args.version, depth=args.depth,
                )
            if not report["valid"]:
                first_err = report["errors"][0]
                raise WikiError(
                    first_err["error_code"],
                    first_err["message"],
                    repair_hints={
                        "validation_path": report["validation_path"],
                        "errors": report["errors"],
                        "warnings": report["warnings"],
                    },
                    partial_artifacts=report,
                )
            _emit_result(cmd, report, human=human)
            return 0

        if cmd == "sources":
            items = []
            for reg_file in sorted(vault.source_registry_dir.glob("*.json")):
                items.append(json.loads(reg_file.read_text(encoding="utf-8")))
            _emit_result(cmd, {"count": len(items), "sources": items}, human=human)
            return 0

        if cmd == "evidence":
            data = read_source_evidence(
                vault,
                args.source_id,
                version=args.version,
                start_line=args.start_line,
                max_lines=args.max_lines,
            )
            _emit_result(cmd, data, human=human)
            return 0

        if cmd == "episodes":
            data = list_episodes(
                vault,
                args.url,
                limit=args.limit,
                include_shorts=args.include_shorts,
            )
            _emit_result(cmd, data, human=human)
            return 0

        if cmd == "feed":
            action = args.feed_action
            if action == "add":
                cats = (
                    [c.strip() for c in args.categories.split(",") if c.strip()]
                    if args.categories
                    else None
                )
                data = add_subscription(
                    vault,
                    url=args.url,
                    query=args.query,
                    name=args.name,
                    categories=cats,
                    link_topic=args.link_topic,
                    limit=args.limit,
                    mode=args.mode,
                    auto_since=args.auto_since,
                    min_duration_seconds=args.min_duration,
                    exclude_keywords=(
                        [
                            v.strip()
                            for v in args.exclude_keywords.split(",")
                            if v.strip()
                        ]
                        if args.exclude_keywords is not None
                        else None
                    ),
                    backfill_limit=args.backfill_limit,
                    region=args.region,
                    rss_fallback=args.rss_fallback,
                    canonical_show_group=args.show_group,
                    include_shorts=args.include_shorts,
                )
            elif action == "list":
                subs = list_subscriptions(vault)
                data = {"count": len(subs), "subscriptions": subs}
            elif action == "remove":
                data = remove_subscription(vault, args.sub_id)
            elif action == "check":
                data = check_subscriptions(
                    vault,
                    sub_id=args.sub_id,
                    limit=args.limit,
                    mark_seen=args.mark_seen,
                    include_shorts=args.include_shorts,
                )
            elif action == "policy":
                clear_since = (
                    isinstance(args.auto_since, str)
                    and args.auto_since.strip().lower() == "none"
                )
                data = update_subscription_policy(
                    vault,
                    args.sub_id,
                    mode=args.mode,
                    auto_since=None if clear_since else args.auto_since,
                    clear_auto_since=clear_since,
                    min_duration_seconds=args.min_duration,
                    exclude_keywords=(
                        [
                            v.strip()
                            for v in args.exclude_keywords.split(",")
                            if v.strip()
                        ]
                        if args.exclude_keywords is not None
                        else None
                    ),
                    backfill_limit=args.backfill_limit,
                    region=args.region,
                    rss_fallback=args.rss_fallback,
                    canonical_show_group=args.show_group,
                )
            elif action == "sync":
                data = sync_subscriptions(
                    vault,
                    sub_id=args.sub_id,
                    limit=args.limit,
                    max_items=args.max_items,
                    max_asr_minutes=args.max_asr_minutes,
                    asr_name=args.asr,
                    dry_run=args.dry_run,
                    clippings_only=args.clippings_only,
                    include_clippings=True,
                    staged=True,
                    build_briefing=args.build_briefing,
                    retry_failed=args.retry_failed,
                    window=args.window,
                    include_backfill=args.include_backfill,
                    ac_only=args.ac_only,
                    prevent_sleep=args.prevent_sleep,
                    with_digest=args.with_digest,
                    max_digests=args.max_digests,
                    digest_backend=args.digest_backend,
                    run_dream=args.dream,
                    dream_max_topics=args.dream_max_topics,
                    dream_backend=args.dream_backend,
                    dream_ai_router=args.dream_ai_router,
                )
            elif action == "digest-config":
                mutating = (
                    args.enable
                    or args.disable
                    or args.max_per_run is not None
                    or args.max_per_day is not None
                    or args.max_source_chars is not None
                    or args.backend is not None
                    or args.command_template is not None
                )
                if mutating:
                    data = configure_auto_digest(
                        vault,
                        enabled=(
                            True if args.enable else False if args.disable else None
                        ),
                        max_digests_per_run=args.max_per_run,
                        max_digests_per_day=args.max_per_day,
                        max_source_chars=args.max_source_chars,
                        backend=args.backend,
                        command_template=args.command_template,
                    )
                else:
                    data = read_auto_digest_config(vault)
                    state = {}
                    try:
                        state = json.loads(
                            sync_state_file(vault).read_text(encoding="utf-8")
                        )
                    except (OSError, ValueError):
                        pass
                    data["today_used"] = int(
                        state.get("daily_digest_counts", {}).get(
                            date.today().isoformat(), 0
                        )
                    )
            elif action == "schedule":
                if args.schedule_action == "install":
                    data = install_feed_schedule(
                        vault,
                        every=args.every or (None if args.at else "6h"),
                        at=args.at,
                        max_items=args.max_items,
                        max_asr_minutes=args.max_asr_minutes,
                        asr_name=args.asr,
                        load=not args.no_load,
                        window=args.window,
                        include_backfill=args.include_backfill,
                        ac_only=args.ac_only,
                        prevent_sleep=args.prevent_sleep,
                        with_digest=args.with_digest,
                        max_digests=args.max_digests,
                        digest_backend=args.digest_backend,
                        build_briefing=True,
                    )
                elif args.schedule_action == "status":
                    data = feed_schedule_status(vault, log_lines=args.lines)
                elif args.schedule_action == "print-config":
                    data = render_feed_schedule_config(
                        vault,
                        target=args.target,
                        every=args.every or (None if args.at else "6h"),
                        at=args.at,
                        max_items=args.max_items,
                        max_asr_minutes=args.max_asr_minutes,
                        asr_name=args.asr,
                        window=args.window,
                        include_backfill=args.include_backfill,
                        ac_only=args.ac_only,
                        prevent_sleep=args.prevent_sleep,
                        with_digest=args.with_digest,
                        max_digests=args.max_digests,
                        digest_backend=args.digest_backend,
                        build_briefing=True,
                    )
                else:
                    data = uninstall_feed_schedule(vault, unload=not args.no_unload)
            else:
                raise WikiError(
                    ErrorCode.INVALID_INPUT, f"Unknown feed action: {action}"
                )
            _emit_result(f"feed-{action}", data, human=human)
            return 0

        if cmd == "prepare":
            if args.dream:
                data = prepare_dream(
                    vault,
                    args.topic,
                    add_source_ids=args.source,
                    remove_source_ids=args.remove_source,
                    promote_topic_local_only=args.promote_topic_local_only,
                )
            else:
                if args.remove_source:
                    raise WikiError(
                        ErrorCode.INVALID_INPUT, "--remove-source requires --dream."
                    )
                data = prepare_ingest(vault, args.topic, args.source, title=args.title, promote_topic_local_only=args.promote_topic_local_only)
        elif cmd == "seal":
            if args.publish:
                data = seal_and_publish(
                    vault, args.run_id, args.candidate, args.summary, model_id=args.model_id
                )
            else:
                data = seal_proposal(
                    vault, args.run_id, args.candidate, args.summary, model_id=args.model_id
                )
        elif cmd == "review":
            data = review_proposal(vault, args.proposal_id, revision=args.revision)
        elif cmd == "proposals":
            items = list_proposals(vault, status=args.status, topic_id=args.topic)
            data = {
                "count": len(items),
                "status_filter": args.status,
                "proposals": items,
            }
        elif cmd == "status":
            data = vault_status(vault)
        elif cmd == "amend":
            if args.publish:
                data = amend_and_publish(
                    vault,
                    args.proposal_id,
                    args.revision,
                    args.candidate,
                    args.summary,
                    model_id=args.model_id,
                )
            else:
                data = amend_proposal(
                    vault,
                    args.proposal_id,
                    args.revision,
                    args.candidate,
                    args.summary,
                    model_id=args.model_id,
                )
        elif cmd == "publish":
            data = publish_proposal(vault, args.proposal_id, args.revision, args.seal)
        elif cmd == "reject":
            data = reject_proposal(
                vault, args.proposal_id, args.revision, reason=args.reason
            )
        elif cmd == "revert":
            data = create_revert_proposal(vault, args.commit, reason=args.reason)
        elif cmd == "recover":
            data = recover_vault(vault)
        elif cmd == "topics":
            topics = list_topics(vault)
            data = {"count": len(topics), "topics": topics}
        elif cmd == "show":
            data = show_topic(vault, args.topic)
        elif cmd == "search":
            hits = search_wiki(vault, args.query, limit=args.limit)
            data = {"count": len(hits), "hits": hits}
        elif cmd == "lint":
            data = lint_vault(vault)
        else:
            raise WikiError(ErrorCode.INVALID_INPUT, f"Unknown command: {cmd}")
        _emit_result(cmd, data, human=human, vault_path=vault.root)
        return 0
    except BrokenPipeError:
        return 0
    except WikiError as exc:
        _emit_error(cmd, exc, human=human)
        return exc.exit_code
    except (OSError, UnicodeError) as exc:
        error = WikiError(ErrorCode.INVALID_INPUT, str(exc))
        _emit_error(cmd, error, human=human)
        return error.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
