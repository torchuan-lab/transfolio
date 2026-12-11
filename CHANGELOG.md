# Changelog

All notable changes to **TransFolio** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Feed CLI stage-first capture, resumable transcription, and local `skim` automation. `feed sync --build-briefing` updates deterministic daily and weekly issues, and CLI schedules include the new flag.
- Read-only subscription health warnings in `folio doctor` and oMLX autostart hints in CLI schedule installation.
- Standalone full and bilingual `polished.md` transcripts with evidence-anchored validation reports, and complete whole-episode overviews for local long-podcast digests.
- Increased the local briefing model timeout to 60 seconds for cold model loads.
- Company investor relations RSS/Atom subscriptions and structured `earnings_context` for earnings calls, releases, and filings, with previews in feed discovery and incremental checks.
- Standalone full and bilingual `translation.md` manuscripts. `folio validate-translation` and `wiki_validate_translation` check evidence links, coverage, and target-language prose and write `translation_validation.json` beside the translation.
- Native Bilibili video capture for public `BV`, `av`, and `b23.tv` links with part selection, timestamped subtitles, Shorts labeling, and resumable ASR fallback.
- Codex and Claude Code plugins and marketplace manifests for installing the `capture`, `digest`, and `llm-wiki` skills from a source checkout.
- Milestone 4 offline four-act walkthrough (`scripts/run_demo_walkthrough.py`), scorecard Markdown renderer (`scripts/render_benchmark_report.py`), Benchmark v1 report, capture adapter guide, and demo recording guide.
- README comparison matrix, profiled MCP client configuration/token footprint, and honest boundaries sections in English and Chinese.
- Milestone 2 CLI-first workflow, synthetic `folio demo` Vault, profiled MCP tools, read-only Resources and Prompts, and generated client configuration snippets.
- GitHub Actions CI for unit tests and the offline Benchmark v1 reference gate.
- Repository governance and security documentation (`SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, GitHub Issue/PR templates).
- Project URL metadata in `pyproject.toml`.
- Official MCP Registry `server.json` manifest and README `mcp-name` ownership marker.
- PyPI Trusted Publishing and GitHub Release workflow, plus GitHub Pages deployment for `docs/index.html`.
- Offline packaging metadata synchronization tests.
- Git-ignored Vault welcome guide (`START_HERE.md`) on `folio init` with folder map and `wiki/` Git-guardrail recovery instructions.
- Human-readable CLI output mode (`--human`, supporting both `folio --human <cmd>` and `folio <cmd> --human`) across inspection and workflow commands while preserving default JSON envelopes.
- Real-time `stderr` stage progress for `folio capture` and `folio asr setup/start/restart` (silenceable via `TRANSFOLIO_QUIET=1`).
- Upward parent-directory Vault discovery in `resolve_vault_path()` (allowing CLI commands from nested Vault subdirectories) and automatic `--vault` binding during MCP registration in `./install.sh`.
- Offline, read-only active Vault ASR diagnostics in `folio doctor` (local loopback port probing and remote `api_key_env` presence checks without exposing secrets), plus first-run ASR model download size and `HF_ENDPOINT` mirror hints.
- Read-only `folio feed schedule print-config <systemd|cron>` command rendering copy-ready Linux/WSL systemd user units (with `PYTHONPATH` and `PYTHONUTF8=1`) and crontab entries.

### Changed
- CLI feed sync stores pending work and notifications in the existing sync state. MCP sync retains the legacy feed updates report.
- Long podcast capture streams audio to disk, resumes ASR at the last completed chunk, and removes temporary audio after evidence is saved.
- The English and Chinese READMEs now show the TransFolio logo in light and dark themes. SVG logos and PNG icons are available in `assets/brand/`.
- Pull requests confined to designated documentation paths run the PR policy check and skip the test matrix. Other pull requests into `main` test Python 3.11–3.13 on Ubuntu and self-hosted macOS ARM64. Pushes to `main` test Python 3.12 on Ubuntu and all three versions on macOS ARM64.
- CI and Release run the full Benchmark v1 reference gate once per test job through the unit test suite.
- Unified the CLI as `folio`. Once `folio` is ready, source setup and updates remove `wiki` and `transfolio` launchers managed by that checkout.
- Standardized `install.sh` status messages to English for cross-locale CLI compatibility.
- Streamlined `./install.sh` onboarding summary (PATH quick-fix, `TRANSFOLIO_VAULT`, `folio agent` / `folio demo --human` / `folio asr setup` paths), `folio demo` `try_commands`, `skills/capture/SKILL.md`, and bilingual READMEs (MCP profile comparison table, local vs `--uvx` config examples, and WSL note).

### Fixed
- Podcast ASR retries a full glossary prompt echo once without the prompt, including when resuming a cached chunk. An unusable retry preserves the verified prefix and reports the failure without quoting the response.
- Podcast polish generates each segment independently, checks the finished transcript against its timestamps, and detects duplicate long passages translated from different source segments. Older machine-generated drafts are regenerated on first use, and edits made after validation are protected.
- Local transcript digests ask for the minimum detail required by each window. If a multi-segment window is still too short after a retry, the final repair divides that window once. Failed checks identify the affected segment range.
- Local podcast digests measure windows through the last segment’s end and retain closing excerpts when shortening overview inputs. Transcript polish recognizes inline timestamps in older SEG-range drafts and identifies missing passages by SEG and time. Both commands report progress on stderr.
- ASR endpoint overrides inherit the Vault's configured credential only when the override has the same origin.
- `folio demo --force` preserves the previous Vault and attachments in separate sibling backups and reports their paths.
- RSS and Atom sync select episodes by exact GUID and verify the captured source ID before marking an episode complete.
- The setup summary now prints a working uninstall command and includes the custom `--bin-dir` when one was specified during setup.

## [0.1.0] - 2026-12-02

### Added
- **Local-First Obsidian Vault Engine**: Content-addressed `sources/`, reading manuscripts in `library/`, isolated pending proposals in `reviews/`, and Git-tracked formal topics in `wiki/`.
- **Deterministic Citation Sealing (`seal`)**: Verbatim excerpt matching with exact line/timestamp anchors and `QUOTE_NOT_FOUND` rejection with `closest_lines` repair hints.
- **Dreaming Drift Detection (`prepare --dream`)**: Automated detection of `ANCHOR_SHIFTED`, `QUOTE_MISSING`, `SOURCE_REMOVED`, and `SOURCE_UNAVAILABLE` with auditable revision diffs.
- **Git-Atomic Transactions**: Human-gated `publish`, history-preserving `revert`, crash recovery via `recover`, and strictly read-only Q&A (`topics`, `search`, `show`, `status`, `proposals`, `evidence`).
- **Multi-Source Capture Adapters**: arXiv papers, YouTube videos/channels/playlists, podcasts (RSS/Atom, Apple Podcasts, Xiaoyuzhou FM), web articles, direct web PDFs, and local PDFs/transcripts.
- **Managed Local ASR (`wiki asr`)**: Isolated `.venv-asr/` presets for Apple Silicon Qwen3-ASR (`mlx-audio`) and Whisper (`mlx-whisper` / `faster-whisper`), plus OpenAI-compatible `/v1/audio/transcriptions` endpoints.
- **Subscription Sync & Nightly Backfill (`wiki feed`)**: Cross-platform subscription tracking with local time windows, AC power/caffeinate guards, macOS `launchd` scheduling, and triple-locked opt-in auto-digest.
- **Agent Integration**: Zero-dependency stdio MCP server (`wiki mcp`), `wiki agent` launcher, interactive `./install.sh` setup & `wiki doctor`, and three Agent Skills (`capture`, `digest`, `llm-wiki`).
- **Offline Evaluation (`benchmarks/v1`)**: Reproducible 6-task synthetic benchmark with SHA-256 fixture verification and 131 zero-dependency unit tests.
- **Bilingual Documentation & Landing Page**: Complete English/Chinese READMEs, M4 acceptance runbook (`docs/acceptance-runbook.md`), engineering invariants (`AGENTS.md`), and bilingual landing page (`docs/index.html`).
