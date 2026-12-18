# Changelog

All notable changes to **TransFolio** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- **Dreaming previews** — Default CLI and feed previews to rules with no model calls or Vault writes. Use `--ai-router` for a Dreaming semantic preview or `folio feed sync --dream --dream-ai-router` to opt in during sync.
- **Local Wiki publishing** — Default new Vaults and Vaults without a saved mode to `supervised`. In `autonomous` mode, authorize each write with `--publish` or the corresponding Web control. Pending proposals and committed updates marked `needs_review` now have distinct labels. Dreaming refreshes the briefing only when requested separately.
- **Briefing access** — Read issues without building in the CLI and Web. Build a selected issue explicitly with `folio briefing build`, `folio briefing show --auto-build`, or the Web build control.

### Fixed
- **External deep-digest privacy** — Keep the Vault glossary, local file references, and unrelated metadata out of external prompts and temporary workspaces. Apply the same text checks to initial and validation attempts.
- **Local file import privacy** — Default CLI, MCP, and Web imports to local-only. Record import URLs as provenance and require explicit permission for external model processing of each import. Reject conflicting privacy settings and non-boolean JSON values. Preserve stricter privacy on reimport and leave older records in place.
- **Local reading privacy** — Route automatic deep reading of local-only sources to a loopback model. Private reading and explicit local processing block external runners and endpoints, with no cloud fallback.
- **Model request privacy** — Limit synthesis, Dreaming, and Q&A to the context needed for the task. Check the complete request before sending and keep any request containing local-only material on loopback. Trusted local MCP access leaves those model restrictions in force.
- **Dreaming execution budgets** — Check the enabled setting, topic budgets, cooldowns, and concurrency before ordinary runs can call a model or write. Repeat the execution checks immediately before model requests, including protocol fallbacks and retries. Web single-topic runs use the same checks.
- **Grounded Q&A** — Use published topics and their bound evidence by default. Opt in per request to include related sources. Skip inference when the selected scope has no relevant evidence. Verify quotes with unique, cited IDs against a continuous excerpt from the exact source version sent to the model. Web and terminal separate verbatim matches from unverified quotes and provide source locations only for matches. Evidence windows and quote verification use the same physical line numbers. Q&A leaves the Vault and Git unchanged.

## [0.1.4] - 2026-12-17

Includes all features and fixes prepared in `0.1.3` (whose tag was halted before PyPI publication by the Linux runner `XDG_CONFIG_HOME` test-isolation gate).

### Fixed
- **Linux CI Test Isolation**: Isolated `XDG_CONFIG_HOME` in Vault CLI subprocess tests (`tests/test_m1_vault.py`) so environments with a host-level `XDG_CONFIG_HOME` reliably verify persisted default-Vault resolution.

## [0.1.3] - 2026-12-17 (unpublished tag — superseded by 0.1.4)

### Added
- **Interactive 6-Step Setup Wizard (`folio setup`)**: Rebuilt the guided setup flow with step backtracking, TTY arrow-key menus, preferred language configuration, optional local/remote ASR setup, pre-apply review summary, `[all]` default display when all supported agents are detected, and Vault path safety guards.
- **Upgraded Podcast & Video Deep Digest Template**: Upgraded `skills/digest/profiles/transcript.md` to a structured 6-section deep digest format (`节目介绍` / Show Info, `人物介绍` / Speakers, `摘要` / Summary, `内容总结` / Content Summary, `核心 Takeaway` / Key Takeaways, and context-inferred speaker-attributed first-person `逐字精炼稿` / Refined Transcript), paired with calibrated transcript density thresholds and closed-loop validation self-repair.
- **YouTube Default Shorts & Short-Clip Filtering (`--include-shorts`)**: Channel discovery and subscription updates (`folio episodes`, `folio feed add/check/sync`, and MCP `wiki_list_episodes` / `wiki_feed_*`) now filter out YouTube Shorts and short clips (`<= 3 min`) by default using the `UULF` long-form playlist fast-path and duration checks; pass `--include-shorts` (or `include_shorts: true`) to include them.
- **Apple Podcasts Blocked-RSS Automatic Fallback**: Automatically falls back to the Apple iTunes episode directory when a show's publisher RSS host blocks requests or returns non-XML responses (e.g. Xiaoyuzhou `feed.xyzfm.space` HTTP 403) across `episodes`, `feed add/check/sync`, and `capture`.

### Changed
- **`folio agent` Vault Write & Local Loopback Defaults**: Launching Codex or Claude Code via `folio agent` now automatically grants Vault write access (`-s workspace-write` with `sandbox_workspace_write.network_access=true` on Codex so local loopback ASR/oMLX models work out of the box; `--add-dir` on Claude Code) while preserving explicit user overrides.
- **Host-Agent-First Digest Workflow & Routing**: Instructed host agents to draft deep digests directly instead of nesting `folio digest --backend codex/claude` subprocesses (which now fail fast), and clarified `digest.md` (6-section deep report) vs standalone `polished.md` routing in `skills/digest/SKILL.md`.

### Fixed
- **Global Default Vault Auto-Resolution**: Persisted the active default Vault path in `~/.config/transfolio/config.json` and added it (plus `~/.transfolio/vault`) to automatic Vault resolution from any working directory.
- **Skill Migration & Editable Launcher Reuse**: Seamlessly migrated managed skill symlinks from older TransFolio checkouts and reused console script launchers in editable package installs.
- **ASR Environment Setup & VPN/Teredo DNS Compatibility**: Used `uv` / upgraded `pip` for reliable `.venv-asr` installation and allowed public domains resolving via VPN/Teredo DNS addresses.

## [0.1.2] - 2026-12-16

### Added
- **Zero-Clone PyPI Installation (`uv tool install transfolio && folio setup`)**: Bundled all 4 Agent Skills (`capture`, `briefing`, `digest` + profiles, `llm-wiki`) directly inside the PyPI wheel (`knowledge_wiki/_skills/`) and sdist with zero Git duplication.
- **Packaged Skill Lifecycle Management**: `folio setup`, `refresh_managed_skills`, and `folio setup --uninstall` now resolve bundled wheel skills automatically, replace stale/dangling packaged symlinks cleanly across Python version upgrades, preserve package-manager console scripts, and verify bundled wheel skills inside the Release workflow smoke test.

### Changed
- Promoted `uv tool install transfolio && folio setup` (or `pipx install transfolio && folio setup`) to the primary official installation path across `README.md` and `README.zh-CN.md`.

## [0.1.1] - 2026-12-15

### Added
- **Stateless High-Quality Topic Paper Discovery & Filtering (`folio discover` / MCP `wiki_discover_papers`)**: Dual-track `hybrid` discovery combining OpenAlex high-citation landmark papers with title/abstract-scoped arXiv frontier papers, deterministic quality signals (peer-reviewed venue parsing, open code links, citation counts/velocity, and default filtering of arXiv `withdrawn`/`text_overlap` admin flags), plus `--sort`, `--categories`, `--since`, `--min-citations`, `--venue-only`, `--with-code`, `--exclude`, and `--include-flagged`.
- **Host-Agent-First Triage Persistence (`folio triage <source_id> --record <json>`)**: Persist validated structured quality verdicts directly from Codex / Claude Code / Pi without requiring a local LLM, automatically updating `library/_index.md` and feeding into daily/weekly briefings.
- **Zero-Local-LLM Briefing Support (`folio briefing build --include-captured`)**: Automatically includes sources with Host-Agent triage verdicts or curated `digest.md` / `polished.md` artifacts (linking `[Digest]` / `[Polished]` directly in rendered issues), with `--include-captured` to include newly captured raw sources when no local model is configured.
- **CLI Version Flag**: Added `folio --version` / `-V`.
- **Real-Data Full-Lifecycle Acceptance Runbook**: Upgraded `docs/acceptance-runbook.md` to a 6-stage (L0–L5, 19-checkpoint) verification guide including the JEPA topic discovery & filtering scenario.

### Changed
- The English and Chinese landing pages now show how TransFolio prepares a morning brief, with localized animations, an interactive quote check, and shareable links for each language.
- Scoped `folio feed add --topic` arXiv queries to title/abstract (`ti:`/`abs:`) to reduce bibliography noise and enriched items with deterministic quality signals.
- Improved `--human` output for `evidence` (eliminating duplicate content printing), `feed add` (compact numbered table with normalized ISO dates), `discover`, `status`, and `briefing`.
- Updated `folio setup --yes` to automatically create missing Agent `skills/` directories when `codex`, `claude`, or `pi` CLIs (or existing parent config directories) are detected.

### Fixed
- Follow safe HTTP/HTTPS `<meta http-equiv="refresh">` redirects in `WebArticleAdapter` (up to 2 hops, loop-guarded) and suppress `urllib3` `PySocks` `DependencyWarning` on offline `trafilatura` HTML parsing.
- Added `expected_format` repair hints to `MISSING_SEGMENT` errors in `validate-digest`.
- Gracefully exit on `BrokenPipeError` when piping CLI output (e.g. `| head`).

## [0.1.0] - 2026-12-15

First public release of **TransFolio** (`folio`), a 100% local-first, note-app-agnostic, auditable research wiki engine built on plain Markdown and Git.

### Added
- **Local-First Vault v2 & OKF v0.3 Storage**: Content-addressed `sources/`, reading manuscripts in `library/`, isolated pending proposals in `reviews/`, Git-tracked formal topics in `wiki/`, git-ignored welcome guide (`START_HERE.md`), upward parent-directory Vault discovery, and secret-safe config (`api_key_env` references only, zero plaintext keys).
- **Deterministic Citation Sealing (`folio seal`)**: Pure Python standard-library verbatim excerpt verification with exact line/timestamp anchors and `QUOTE_NOT_FOUND` rejection with `closest_lines` repair hints.
- **Dreaming Drift Detection (`folio prepare --dream`)**: Automated detection of `ANCHOR_SHIFTED`, `QUOTE_MISSING`, `SOURCE_REMOVED`, and `SOURCE_UNAVAILABLE` with auditable Obsidian review diffs.
- **Git-Atomic Transactions & Strict Read-Only Q&A**: Human-gated `folio publish`, history-preserving `folio revert`, crash recovery via `folio recover`, and read-only `topics`, `search`, `show`, `status`, `proposals`, `evidence`, and `lint`.
- **Multi-Source Capture Adapters**: arXiv papers, YouTube videos/channels/playlists, Bilibili (`BV`/`av`/`b23.tv` + channels + part selection), podcasts (RSS/Atom, Apple Podcasts, Xiaoyuzhou FM), X articles, company investor relations RSS/Atom feeds with structured `earnings_context`, web articles, web PDFs, and local PDFs/transcripts.
- **Managed Local ASR & Resumable Long-Audio Transcription (`folio asr`)**: Isolated `.venv-asr/` presets for Apple Silicon Qwen3-ASR (`mlx-audio`) and Whisper (`mlx-whisper` / `faster-whisper`), silence-chunked resumable transcription for long podcasts, OpenAI-compatible `/v1/audio/transcriptions` endpoints, and read-only ASR diagnostics in `folio doctor`.
- **Local Cognitive Operators, Translations & Transcript Polish**: Standalone full and bilingual `translation.md` (`folio validate-translation`) and `polished.md` transcripts with timestamp/coverage verification, layered local digests, bounded local `skim` / triage, and PrivacyGate + topic taint guards.
- **Subscription Sync & Automated Briefings (`folio feed`)**: Stage-first feed sync (`folio feed sync --build-briefing`) generating deterministic daily and weekly briefing issues, local time windows, AC power/caffeinate guards, macOS `launchd` scheduling, and read-only Linux/WSL `systemd` & `cron` config generation.
- **CLI UX & Agent Distribution**: Unified `folio` CLI with default JSON envelopes and `--human` output, real-time `stderr` stage progress (`TRANSFOLIO_QUIET=1`), synthetic `folio demo` Vault, interactive `./install.sh` & `folio update`, profiled zero-dependency stdio MCP server (`reader` / `bridge` / `full`), MCP Resources & Prompts, official MCP Registry `server.json`, and Codex / Claude Code plugin & marketplace manifests bundling `capture`, `digest`, `llm-wiki`, and `briefing` skills.
- **Offline Evaluation & Benchmarks**: Reproducible 6-task `benchmarks/v1` reference gate with SHA-256 fixture integrity, 6-track `benchmarks/model_eval` local model harness, and 536 offline zero-dependency unit tests.
- **CI, Release & Bilingual Documentation**: Unified Dockerized GitHub Actions CI, PyPI Trusted Publishing + GitHub Release workflow, GitHub Pages landing page (`docs/index.html`) with brand assets (`assets/brand/`) and reproducible 4-act demo GIF, `SECURITY.md`, `CONTRIBUTING.md`, `docs/release-policy.md`, and complete English/Chinese READMEs.
