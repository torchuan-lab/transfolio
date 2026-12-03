# Changelog

All notable changes to **TransFolio** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Milestone 4 offline four-act walkthrough (`scripts/run_demo_walkthrough.py`), scorecard Markdown renderer (`scripts/render_benchmark_report.py`), Benchmark v1 report, capture adapter guide, and demo recording guide.
- README comparison matrix, profiled MCP client configuration/token footprint, and honest boundaries sections in English and Chinese.
- Milestone 2 CLI-first workflow, synthetic `wiki demo` Vault, profiled MCP tools, read-only Resources and Prompts, and generated client configuration snippets.
- GitHub Actions CI matrix running unit tests and offline `benchmarks/v1` across Ubuntu/macOS and Python 3.11–3.13.
- Repository governance and security documentation (`SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, GitHub Issue/PR templates).
- Project URL metadata in `pyproject.toml`.
- Official MCP Registry `server.json` manifest and README `mcp-name` ownership marker.
- PyPI Trusted Publishing and GitHub Release workflow, plus GitHub Pages deployment for `docs/index.html`.
- Offline packaging metadata synchronization tests.

### Changed
- Standardized `install.sh` status messages to English for cross-locale CLI compatibility.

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
