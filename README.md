# TransFolio

<!-- mcp-name: io.github.tonylt/transfolio -->

English | [中文](./README.zh-CN.md)

[![CI](https://github.com/tonylt/transfolio/actions/workflows/ci.yml/badge.svg)](https://github.com/tonylt/transfolio/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Website](https://img.shields.io/badge/Website-transfolio-blue)](https://tonylt.github.io/transfolio/)

> **Local-first, auditable personal research wiki for your Obsidian Vault** — verbatim citation sealing, Dreaming evidence drift detection, managed local ASR, and Git-atomic publish/revert.

TransFolio turns arXiv papers, YouTube videos, podcasts (RSS / Apple Podcasts / Xiaoyuzhou), web articles, and local PDFs into content-addressed, line- and timestamp-anchored primary evidence. Your AI agent drafts digests and topic revisions inside an Obsidian Vault, while a deterministic Python standard-library engine enforces verbatim citation verification before anything is published to Git.

---

## Why TransFolio?

### How TransFolio Compares

| Capability | TransFolio | Cloud AI Notebooks (e.g. NotebookLM) | Vector-DB RAG | Obsidian AI Plugins |
|---|---|---|---|---|
| Local-first / File-as-System | Markdown, JSON and Git in your Vault | Hosted workspace | Depends on deployment | Usually Vault-local |
| Deterministic Verbatim Citation Gate (`seal`) | Exact excerpt gate before review | Source-grounded answers, no local publish gate | Retrieval similarity | Plugin-dependent |
| Evidence Drift Detection (`Dreaming`) | Auditable drift proposals | Notebook/source refresh dependent | Re-indexing dependent | Plugin-dependent |
| Human-Gated Git Publish & Revert | Explicit approval, atomic Git history | Platform workflow | Application-dependent | Plugin-dependent |
| Agent Ergonomics (`CLI + Skills` + Thin Profiled MCP) | First-class CLI, Skills, profiled MCP | Web workspace | Custom integration | Plugin-dependent |

Most AI note tools and cloud notebooks suffer from three structural flaws: your private files leave your machine, AI summaries silently hallucinate quotes, and old notes rot when new evidence arrives. TransFolio is built on four hard invariants:

1. **File-as-System & 100% Local Privacy** — Every source snapshot, reading manuscript, review diff, and published topic lives as plain Markdown and JSON in your local Obsidian Vault. Zero cloud lock-in, zero opaque vector database as source of truth.
2. **Deterministic Citation Sealing (`seal`)** — Every claim in a candidate wiki page must bind to a specific source version and verbatim excerpt. Fabricated or altered quotes are rejected deterministically (`QUOTE_NOT_FOUND`) with closest matching lines before publication.
3. **Living Knowledge Evolution (`Dreaming`)** — When a new source challenges an existing conclusion or an underlying source changes, `prepare --dream` detects shifted anchors (`ANCHOR_SHIFTED`), vanished quotes (`QUOTE_MISSING`), and removed sources (`SOURCE_REMOVED`), generating an auditable diff proposal instead of silently overwriting truth.
4. **Human-Gated Git Transactions & Read-Only Q&A** — Pending proposals stay isolated in `reviews/`. Explicit approval commits the published topic, index, and provenance graph atomically to Git — and any publication can be reverted with full history preserved. New-session Q&A is strictly read-only.

```text
Paste URL / PDF ──▶ capture (arXiv / YouTube / Podcast / Web / Local ASR)
                         │
                         ▼
               sources/<id>/<ver>/evidence.md  ──▶  library/.../digest.md (+ validate-digest)
                         │
                         ▼
               wiki prepare ──▶ Agent drafts topic ──▶ wiki seal (hard verbatim gate)
                                                            │
                                                            ▼ (Human review in Obsidian)
               New-session read-only Q&A ◀── Git-atomic wiki publish / revert
                         ▲
                         └── wiki prepare --dream (drift & contradiction recheck)
```

---

## Quickstart (Recommended)

Requires **Python 3.11+**, **Git**, and a POSIX environment with `fcntl` locks (macOS, Linux, or WSL).

**No pre-installed host binaries required** (no Homebrew, Poppler, Node, or external web-scraping CLIs). The core engine, MCP server, and offline benchmark use the Python standard library; the three Python capture libraries (`pypdf`, `trafilatura`, `yt-dlp`) are declared in `pyproject.toml` and automatically installed into a project-local `.venv/` by `./install.sh`.

```bash
./install.sh
```

For a zero-clone package install, use `uvx` for one-off runs or `pipx` for a persistent CLI:

```bash
uvx transfolio demo
uvx transfolio mcp --profile reader
pipx install transfolio
```

Use `./install.sh` from a source checkout when you want optional local ASR setup and Agent Skill symlinks. The interactive setup wizard runs environment checks, installs the global `wiki` command into `~/.local/bin/wiki` (editable install also exposes both `transfolio` and `wiki` entrypoints), optionally symlinks Agent Skills (`capture`, `digest`, `llm-wiki`), registers the local stdio MCP server for detected Codex / Claude Code installations, and initializes a Vault.

Common flags and commands:
- `./install.sh --yes` — non-interactive default install, MCP registration, and `./vault` initialization (`./attachments` for media);
- `./install.sh --uninstall` — cleanly removes the `wiki` shim, skill symlinks, and MCP registration (**never deletes any Vault or notes**);
- `wiki doctor` — read-only health check for Python, Git, Obsidian, local ASR, Skills, and MCP registration;
- `wiki agent [--tool auto|codex|claude]` — launch Codex or Claude Code with local `wiki mcp` and `./vault` pre-mounted;
- `wiki status` / `wiki proposals` — read-only overview of captured sources, published topics, and pending proposals;
- `wiki mcp` — zero-dependency stdio MCP server exposing `wiki_capture`, `wiki_import`, `wiki_read_evidence`, `wiki_validate_digest`, `wiki_sources`, `wiki_topics`, `wiki_search`, `wiki_show`, `wiki_prepare`, `wiki_review`, `wiki_proposals`, `wiki_status`, `wiki_recover`, and more.

### 30-Second Demo

```bash
wiki demo
wiki --vault ./transfolio-demo-vault topics
wiki --vault ./transfolio-demo-vault show local-inference
```

### See Hallucination Blocking in Action

```bash
python3 scripts/run_demo_walkthrough.py --fast
```

The walkthrough intentionally changes the source's `98.4 percent` to `99.9 percent`; sealing returns `ok: false`, `error_code: "QUOTE_NOT_FOUND"`, and actionable `repair_hints.closest_lines`.

The demo creates synthetic public-safe evidence, publishes one topic, validates a transcript digest, and leaves a Dreaming proposal pending for review. TransFolio's primary workflow is the CLI plus bundled Skills; MCP is a thin, profiled bridge (`bridge`, `reader`, or `full`) with read-only Resources and Prompts. Vault resolution is `--vault` > `TRANSFOLIO_VAULT` > `KW_VAULT` > current Vault root > `./vault`.

<details>
<summary>Copy-Paste MCP Client Configs (5 Clients + Token Footprint)</summary>

Measured tool-profile sizes: `bridge` 6 tools (~1,317 tokens), `reader` 7 tools (~1,109 tokens), `full` 24 tools (~3,953 tokens).

**Claude Desktop / Cursor / Windsurf / Claude Code (JSON, `reader` profile):**

```json
{
  "mcpServers": {
    "transfolio": {
      "command": "uvx",
      "args": ["transfolio", "mcp", "--profile", "reader"]
    }
  }
}
```

**Codex CLI (`~/.codex/config.toml`, `bridge` profile):**

```toml
[mcp_servers.transfolio]
command = "uvx"
args = ["transfolio", "mcp", "--profile", "bridge"]
```

</details>

Generate ready-to-paste client configurations with `wiki mcp --print-config <claude-desktop|cursor|windsurf|codex|claude-code>`; add `--uvx` for the published package command. The Official MCP Registry manifest for `io.github.tonylt/transfolio` is provided in `server.json`. Examples:

```bash
wiki mcp --print-config claude-desktop --uvx
wiki mcp --print-config cursor --uvx
wiki mcp --print-config windsurf --uvx
wiki mcp --print-config codex --uvx
wiki mcp --print-config claude-code --uvx
```

Once installed, Vault resolution automatically checks `--vault` > `TRANSFOLIO_VAULT` > `KW_VAULT` > current directory (if a Vault root) > `./vault`:

```bash
wiki init           # initializes ./vault by default
wiki topics         # auto-detects ./vault
```

## Standalone Run (Without Installing)

```bash
export KW_ROOT="$(pwd -P)"
export PYTHONPATH="$KW_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
wiki() { python3 -m knowledge_wiki "$@"; }
wiki --help
```

Initialize a dedicated Vault with Git author identity:

```bash
export KW_VAULT="$HOME/research-wiki"
mkdir -p "$KW_VAULT"
git -C "$KW_VAULT" init -b main
git -C "$KW_VAULT" config user.name "Your Name"
git -C "$KW_VAULT" config user.email "you@example.com"
wiki init "$KW_VAULT"
```

Open the Vault root in Obsidian (**Open folder as vault**) and browse published knowledge starting from `wiki/_index.md`.

### Vault Layout

| Vault Path | Contents |
| --- | --- |
| `sources/<source-id>/<version>/evidence.md` | Content-addressed primary evidence with line numbers, timestamps, and segment IDs |
| `library/<source-id>/<version>/digest.md` | Reading manuscript and deterministic `validation.json` |
| `reviews/<proposal-id>/<revision>/review.md` | Isolated review note with diffs, verbatim citations, and publish receipt |
| `wiki/`, `.knowledge-wiki/topics/` | Git-tracked published topic pages, `_index.md`, and source provenance |
| `.knowledge-wiki/{sources,runs,transactions}/` | Local source registry, deterministic snapshots, and crash-recovery logs |

---

## Agent Skills Integration

Open Codex, Claude Code, Pi, or OpenCode with access to this repo and your Vault, and point the agent to the three bundled skills:

| Skill | Purpose |
| --- | --- |
| [capture](skills/capture/SKILL.md) | Route papers, videos, podcasts, web articles, or local PDFs into `sources/` |
| [digest](skills/digest/SKILL.md) | Draft faithful, chunked reading manuscripts in `library/` and run `validate-digest` |
| [llm-wiki](skills/llm-wiki/SKILL.md) | Run topic ingestion, Obsidian review cards, Dreaming rechecks, reverts, and read-only Q&A |

Example prompt for your coding agent:

> Read the three SKILL.md files and use my TransFolio Vault. Capture this URL, write and validate the reading digest, draft a topic candidate with verbatim citations, seal it, and give me the Obsidian review card. Wait for my explicit approval before publishing.

---

## Capture, Local ASR, Digest & Sealed Publication

```bash
wiki --vault "$KW_VAULT" capture https://arxiv.org/abs/2505.17612
wiki --vault "$KW_VAULT" capture https://www.youtube.com/watch?v=dQw4w9WgXcQ
wiki --vault "$KW_VAULT" capture https://www.xiaoyuzhoufm.com/episode/<eid> --asr qwen3-asr
wiki --vault "$KW_VAULT" capture "$FEED_URL" --episode "$EPISODE"
wiki --vault "$KW_VAULT" capture https://example.com/blog/article
wiki --vault "$KW_VAULT" capture /path/to/local-paper.pdf
wiki --vault "$KW_VAULT" import /path/to/local-paper.pdf --kind paper
wiki --vault "$KW_VAULT" import "$LOCAL_TRANSCRIPT" --kind transcript --lang en --source-id my-episode
wiki --vault "$KW_VAULT" sources
wiki --vault "$KW_VAULT" validate-digest "$SOURCE_ID" "$DIGEST_PATH" --version "$SOURCE_VERSION"
```

### Supported Capture Adapters
- **arXiv papers**: Atom API with automatic `/abs/` Highwire metadata fallback and `/html/` full-text extraction.
- **YouTube videos & channels**: recognizes `watch`, `youtu.be`, `live`, and `shorts` (prefers manual captions); channel/playlist URLs list recent episodes interactively instead of scraping blindly.
- **Podcasts & recurring feeds**: public RSS/Atom (including `<link rel="alternate">` discovery), Apple Podcasts, and Xiaoyuzhou FM; unified subscription tracking (`wiki episodes` & `wiki feed add/policy/sync/digest-config/schedule`) for YouTube channels, podcasts, and arXiv topics, including nighttime backfill windows, AC-power/anti-sleep guards (`--window 00:00-06:00 --include-backfill --ac-only --prevent-sleep`), triple-locked headless auto-digest (`wiki feed digest-config`), and macOS `launchd` scheduling.
- **Local & direct web PDFs**: page-anchored Markdown (`## Page N`) via managed `pypdf` (with stdlib fallback).
- **Web articles**: clean Markdown extraction via managed `trafilatura` (with stdlib fallback). Pass `--download-media` to archive raw audio/PDF files locally.

### Pluggable ASR Configuration

Three ways to transcribe audio/podcasts when publisher captions are unavailable:

**Option A — Managed local Qwen3-ASR (Apple Silicon, MLX)** (isolated in `.venv-asr/`):
```bash
wiki asr setup --engine qwen3-asr
wiki asr start
```

**Option B — Managed local Whisper** (`mlx-whisper` on Apple Silicon; `faster-whisper` on Linux/Intel):
```bash
wiki asr setup --engine whisper
wiki asr start
```

**Option C — Any OpenAI-compatible `/v1/audio/transcriptions` endpoint** (local vLLM/whisper.cpp/SenseVoice or cloud; only the env var name is stored, never plaintext keys):
```bash
wiki asr configure --endpoint https://api.example.com/v1/audio/transcriptions --model whisper-1 --api-key-env OPENAI_API_KEY
```

Manage the local ASR lifecycle with real-time progress telemetry and scale-to-zero idle timeout (default 900s):

```bash
wiki asr status
wiki asr watch      # live dashboard
wiki asr logs -f    # follow server logs
wiki asr restart
wiki asr stop
wiki asr disable
```

### Preparing, Sealing, Reviewing & Publishing a Topic

```bash
wiki --vault "$KW_VAULT" prepare local-inference --source "$PAPER_ID" --source "$PODCAST_ID" --title "Local Inference"
wiki --vault "$KW_VAULT" seal "$RUN_ID" library/draft.md --summary library/changes.md --model-id "$MODEL_ID"
wiki --vault "$KW_VAULT" review "$PROPOSAL_ID" --revision 1
wiki --vault "$KW_VAULT" amend "$PROPOSAL_ID" --revision 1 library/revised.md --summary library/changes.md
wiki --vault "$KW_VAULT" review "$PROPOSAL_ID" --revision 2
wiki --vault "$KW_VAULT" publish "$PROPOSAL_ID" --revision 2 --seal "$REVISION_2_SEAL"
```

Candidate topic format (each quote must match the snapshot-bound evidence verbatim with at least 8 non-whitespace characters):

```markdown
---
title: Local Inference
summary: Quantization accuracy results and operating conditions
tags: [quantization]
---

The paper reports accuracy at the evaluated batch size [S1].

## Sources

- [S1] `source-id` (`version`): "Exact excerpt from the bound evidence."
```

## Dreaming, Read-Only Queries & Reverts

```bash
wiki --vault "$KW_VAULT" prepare local-inference --dream
wiki --vault "$KW_VAULT" prepare local-inference --dream --source "$CHALLENGE_ID"
wiki --vault "$KW_VAULT" prepare local-inference --dream --remove-source "$OBSOLETE_ID"
wiki --vault "$KW_VAULT" topics
wiki --vault "$KW_VAULT" search "quantization batch" --limit 5
wiki --vault "$KW_VAULT" show local-inference
wiki --vault "$KW_VAULT" revert "$PUBLISHED_COMMIT" --reason "Revert to pre-revision conclusion"
wiki --vault "$KW_VAULT" recover
```

- `prepare --dream` compares published citations against current evidence and reports `source_diagnostics`, `citation_diagnostics`, and `revision_needed` / `needs_review` / `no_changes`.
- `topics`, `search`, and `show` read strictly from Git HEAD without mutating files or proposals.
- `revert` creates a reviewable proposal restoring the parent commit while preserving full Git audit history.

---

## Automated Feed Sync, Overnight Backfill & Cost-Gated Auto-Digest

Subscriptions have three modes: `notify` reports new items without capturing them, `capture` fetches eligible items and can run local ASR, and `digest` also makes items eligible for automatic LLM digesting. Feed sync works on macOS, Linux, and Windows; the built-in scheduler uses macOS `launchd`, while Linux can use a `systemd` timer and Windows can use Task Scheduler (`schtasks`) to invoke the same CLI. `--window 00:00-06:00` limits runs to local midnight through 06:00, so a machine waking from sleep during the day will not trigger a catch-up burst. Add `--ac-only` to require AC power. On macOS, `--prevent-sleep` wraps the run with `caffeinate` so it can finish without idle sleep.

Automatic digest is protected by three independent locks: the global cost switch must be explicitly enabled (it defaults to `enabled=false`), the subscription must use `mode=digest`, and the sync run or schedule must include `--with-digest`. Daily, per-run, and per-source character caps bound eligible LLM work. Capture and local ASR can continue when digesting is disabled. Automatic digest creates reviewable local artifacts; it never publishes to the formal wiki.

### Agent prompts

Send these requests to an Agent connected to the TransFolio MCP tools:

1. **Zero-token overnight backfill:** “Set subscription `<sub-id>` to `capture` with `wiki_feed_policy`. Configure `wiki_feed_sync` to include backfill from `2026-01-01`, run only in the local `00:00-06:00` window, require AC power, and use local ASR only. Install the overnight schedule with `wiki_feed_schedule`. Keep automatic digest disabled; do not call any LLM.”
2. **Cost-gated auto-digest:** “Set subscription `<sub-id>` to `digest` with `wiki_feed_policy`. Use `wiki_feed_digest_config` to enable automatic digest with at most 2 digests per run, 5 per day, and 60,000 source characters per item. Configure `wiki_feed_sync` / `wiki_feed_schedule` for the `00:00-06:00` window, AC power, backfill, and `with_digest=true`. Report the configured limits; never publish digests to the formal wiki.”
3. **Stop LLM spend:** “Use `wiki_feed_digest_config` to disable automatic digest globally now; keep subscriptions and free capture/local ASR unchanged.”
4. **Preview and status:** “Run `wiki_feed_sync` with `dry_run=true` for `<sub-id>` and report eligible items without capturing or digesting; then use `wiki_feed_schedule` to show schedule status.”

### CLI examples

```bash
# Free overnight capture and local ASR; no digest lock is enabled.
wiki --vault "$KW_VAULT" feed policy "$SUB_ID" --mode capture --auto-since 2026-01-01
wiki --vault "$KW_VAULT" feed sync "$SUB_ID" --dry-run --window 00:00-06:00 --include-backfill --ac-only --asr qwen3-asr
wiki --vault "$KW_VAULT" feed schedule install --at 00:30 --window 00:00-06:00 --include-backfill --ac-only --prevent-sleep --asr qwen3-asr
wiki --vault "$KW_VAULT" feed schedule status
wiki --vault "$KW_VAULT" feed schedule uninstall

# Enable the global lock with explicit quotas, then opt in at subscription and run levels.
wiki --vault "$KW_VAULT" feed digest-config --enable --max-per-run 2 --max-per-day 5 --max-source-chars 60000
wiki --vault "$KW_VAULT" feed policy "$SUB_ID" --mode digest
wiki --vault "$KW_VAULT" feed sync "$SUB_ID" --window 00:00-06:00 --include-backfill --ac-only --prevent-sleep --with-digest --max-digests 2

# Stop LLM calls while keeping capture and local ASR available.
wiki --vault "$KW_VAULT" feed digest-config --disable
```

## CLI Quick Reference

All commands output structured JSON (`ok`, `data`, `error_code`, `repair_hints`) on stdout with standard exit codes.

| Command | Arguments / Role |
| --- | --- |
| `init` | `<vault> [--attachments <dir>]` |
| `capture` | `<url> [--asr <none\|qwen3-asr>] [--asr-endpoint <url>] [--lang <tag>] [--download-media] [--episode <title-or-guid>]` |
| `import` | `<path> --kind <paper\|transcript\|article> [--title <title>] [--source-id <id>] [--url <url>] [--lang <tag>] [--public-safe]` |
| `sources` | List registered sources and content versions |
| `evidence` | `<source-id> [--version <ver>] [--start-line <n>] [--max-lines <n>]` |
| `episodes` | `<url> [--limit <n>]` (list recent channel/playlist/podcast episodes with capture status) |
| `feed` | `add` / `policy` / `sync` / `digest-config` / `schedule {install,status,uninstall}` / `list` / `check` / `remove` |
| `asr` | `setup` / `configure` / `start` / `restart` / `status` / `watch` / `logs` / `stop` / `disable` |
| `validate-digest` | `<source-id> <digest.md> [--version <version>]` |
| `prepare` | `<topic> [--title <title>] [--source <id>]... [--dream [--remove-source <id>]...]` |
| `seal` | `<run-id> <candidate.md> --summary <summary.md> [--model-id <id>]` |
| `review` | `<proposal-id> [--revision <n>]` |
| `proposals` | `[--status pending\|published\|rejected\|superseded\|all] [--topic <id>]` |
| `status` | Read-only Vault summary (sources, topics, proposals) |
| `amend` | `<proposal-id> --revision <n> <candidate.md> --summary <summary.md> [--model-id <id>]` |
| `publish` | `<proposal-id> --revision <n> --seal <sha256>` |
| `reject` | `<proposal-id> --revision <n> [--reason <text>]` |
| `revert` | `<commit> [--reason <text>]` |
| `recover` | Finalize or roll back an interrupted publish transaction |
| `topics` / `search` / `show` | Read-only queries over published Git HEAD knowledge |
| `mcp` | Run local stdio MCP server; `--profile bridge\|reader\|full`, `--print-config <client>`, `--uvx` |
| `demo` | `[path] [--force]` — create a synthetic demo Vault |
| `agent` | `[--tool auto\|codex\|claude] [--mcp-profile bridge\|reader\|full] [--dry-run] [-- <args>...]` |

## Common Errors & Recovery

| Error Code | Recovery |
| --- | --- |
| `GIT_AUTHOR_MISSING` | Set `user.name` and `user.email` in the Vault Git repo and retry. |
| `ADAPTER_UNSUPPORTED` / `FETCH_FAILED` | Inspect `stage` and `repair_hints`, check the URL, or fall back to `import`. |
| `ASR_UNAVAILABLE` / `ASR_FAILED` | Check `partial_artifacts` and cached audio; start local ASR or import a transcript with the same `--source-id`. |
| `MISSING_SEGMENT` / `BROKEN_LINK` | Restore missing segments or links listed in `validation.json` and re-run `validate-digest`. |
| `OVER_COMPRESSED` / `UNTRANSLATED_DIGEST` | Expand coarse sections into 3–5 minute chronological blocks or translate raw captions per `repair_hints`. |
| `QUOTE_NOT_FOUND` | Check `repair_hints.closest_lines` for exact wording; revise or remove unsupported claims. |
| `STALE_BASELINE` / `SEAL_MISMATCH` | Re-run `prepare` on the updated baseline, re-seal, and approve the new revision. |
| `LOCK_TIMEOUT` | Wait for concurrent Vault writes to complete and retry. |
| Interrupted publish / `GIT_DIRTY_CONFLICT` | Run `wiki recover` to reconcile transactions, or inspect manual edits with `git status` / `git diff`. |

---

## Tests & Offline Benchmark v1

Run the full deterministic test suite and immutable offline benchmark:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

[Benchmark v1](benchmarks/v1/manifest.json) verifies SHA-256 integrity of five public-safe synthetic fixtures and evaluates six deterministic tasks (digest coverage, verbatim sealing & fabricated quote blocking, Dreaming drift classification, read-only Q&A invariant, and revert). To benchmark a local or cloud model's outputs:

```bash
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode submissions \
  --submissions /path/to/model-outputs --model-id qwen3.5-9b-4bit --out /tmp/scorecard.json
```

See [tasks](benchmarks/v1/tasks/), [reference](benchmarks/v1/reference/), and the [acceptance runbook](docs/acceptance-runbook.md) for format details.

## Honest Boundaries & Known Limitations

The core uses POSIX `fcntl` file locks (including WSL on Windows); the built-in scheduler is macOS-first, while `feed sync` remains available cross-platform. Search over formal `wiki/` content is deterministic keyword search rather than opaque vector embeddings. See the [Benchmark v1 report](docs/benchmark-v1-report.md), [adapter guide](docs/writing-an-adapter.md), and [demo recording guide](docs/demo-recording-guide.md).

---

## License

Released under the [Apache License 2.0](./LICENSE). The core trust engine (`seal` verbatim verification, `Dreaming` drift detection, Git-atomic publish/revert, local MCP server, and Benchmark v1) will always remain open source.

---

*In memory of Chuan.*
