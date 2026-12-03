# TransFolio

<!-- mcp-name: io.github.tonylt/transfolio -->

English | [中文](./README.zh-CN.md)

[![CI](https://github.com/tonylt/transfolio/actions/workflows/ci.yml/badge.svg)](https://github.com/tonylt/transfolio/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Website](https://img.shields.io/badge/Website-transfolio-blue)](https://tonylt.github.io/transfolio/)

> **A local-first, citation-verified personal research wiki for your Obsidian Vault** — turn papers, videos, podcasts, web articles, and PDFs into trustworthy notes that never hallucinate quotes.

Just paste a link or PDF to your AI Agent (**Codex**, **Claude Code**, **OpenCode**, **Pi**, etc.). TransFolio saves the original material locally with exact line numbers and timestamps, lets your Agent draft reading notes and wiki pages, and checks every single quote word-for-word before anything is published to your Obsidian Vault.

<p align="center">
  <img src="docs/assets/transfolio-demo.gif" alt="TransFolio four-act terminal demo: demo Vault, deterministic hallucination blocking (QUOTE_NOT_FOUND), Dreaming drift review, and read-only Q&A" width="860" />
</p>
<p align="center">
  <sub>Recorded offline from real <code>wiki</code> CLI output — reproduce locally with <code>wiki demo --human</code> or <code>python3 scripts/run_demo_walkthrough.py --fast</code>.</sub>
</p>

---

## Why TransFolio?

- **100% Local & Yours Forever** — Every original source, reading note, review draft, and published wiki page is stored as plain Markdown files inside your local Obsidian Vault. No cloud lock-in, no hidden database.
- **Zero Hallucinated Quotes** — Before any note can be published, TransFolio's local verification engine checks every claim against the exact original text and anchors it to line numbers or audio timestamps. Altered or fabricated quotes are automatically blocked.
- **Knowledge That Evolves Safely (`Dreaming`)** — When a new paper or podcast challenges an older conclusion, TransFolio checks what changed or broke and prepares a side-by-side update card instead of silently overwriting your notes.
- **You Stay in Control** — Drafts wait in a review inbox until you approve them. Every published change is recorded safely with full undo history, and asking questions about your wiki is strictly read-only.

<details>
<summary><strong>How TransFolio Compares (vs. Cloud Notebooks, Vector RAG &amp; Obsidian Plugins)</strong></summary>

| Capability | TransFolio | Cloud AI Notebooks (e.g. NotebookLM) | Vector-DB RAG | Obsidian AI Plugins |
|---|---|---|---|---|
| Local-first / File-as-System | Markdown, JSON and Git in your Vault | Hosted workspace | Depends on deployment | Usually Vault-local |
| Deterministic Verbatim Citation Gate (`seal`) | Exact excerpt gate before review | Source-grounded answers, no local publish gate | Retrieval similarity | Plugin-dependent |
| Evidence Drift Detection (`Dreaming`) | Auditable drift proposals | Notebook/source refresh dependent | Re-indexing dependent | Plugin-dependent |
| Human-Gated Git Publish & Revert | Explicit approval, atomic Git history | Platform workflow | Application-dependent | Plugin-dependent |
| Agent Ergonomics (`CLI + Skills` + Thin Profiled MCP) | First-class CLI, Skills, profiled MCP | Web workspace | Custom integration | Plugin-dependent |

</details>

---

## 1-Minute Setup with Your AI Agent (Recommended)

Works on **macOS, Linux, and Windows (WSL)** with **Python 3.11+** (Obsidian is optional and recommended for reading). You do **not** need to know terminal or Git commands.

Open **Codex**, **Claude Code**, **OpenCode**, or **Pi**, and paste this prompt directly:

> Please help me install and set up TransFolio (`https://github.com/tonylt/transfolio.git`) on this computer:
> 1. Download the repository to a clean local folder and run `./install.sh` (automatically installing the `wiki`/`transfolio` commands, Agent Skills, local MCP server, and initializing a personal TransFolio Vault — handle any local prerequisites automatically without asking me to run Git commands).
> 2. Run `wiki doctor --human` to confirm everything is healthy.
> 3. Tell me the exact Vault folder path I can open in Obsidian, and ask if I'd like to create a 30-second sample demo Vault first.

<details>
<summary><strong>Manual Terminal Installation (Optional — for developers / advanced users)</strong></summary>

No Homebrew, Poppler, Node, or external web-scraping binaries are required. The core engine uses only the Python standard library; optional capture libraries (`pypdf`, `trafilatura`, `yt-dlp`) are automatically installed into a project-local `.venv/` by `./install.sh`.

```bash
git clone https://github.com/tonylt/transfolio.git && cd transfolio
./install.sh          # Interactive setup (or ./install.sh --yes for defaults)
```

TransFolio has yet to ship a PyPI release. `pipx install transfolio` and `uvx transfolio` require a published package.

To install the CLI now, run `pipx install .` from your repository checkout. With GitHub SSH access to the repository, you can also install directly.

```bash
pipx install 'git+ssh://git@github.com/tonylt/transfolio.git'
```

Use `./install.sh` above for automatic Vault, Agent Skills, and MCP setup.

Useful maintenance commands:
- `wiki doctor --human` — offline, read-only health check (Python, Obsidian, active Vault ASR config, Skills, MCP clients).
- `transfolio update --human` (or `transfolio update --check --human`) — check for or apply updates to a Git checkout or a package installed from PyPI. The command preserves Vaults and `.venv-asr`.
  If new bundled skills are missing after updating a source checkout, run `transfolio update --human` again to refresh the managed skill links.
- `wiki agent` — one-click launch of Codex or Claude Code with local MCP and your Vault pre-mounted.
- `./install.sh --uninstall` — cleanly removes managed `wiki`/`transfolio` shims, skill symlinks, and MCP registration (**never deletes any Vault or notes**).

</details>

---

## How to Use TransFolio in Your AI Agent

TransFolio is designed to be used **by talking naturally to your AI Agent** (Codex, Claude Code, OpenCode, or Pi — or launch directly via `wiki agent`). Behind the scenes, the bundled Skills ([capture](skills/capture/SKILL.md), [digest](skills/digest/SKILL.md), [llm-wiki](skills/llm-wiki/SKILL.md), [search-capture-digest](skills/search-capture-digest/SKILL.md)), local MCP server, and CLI handle fetching, verification, and Vault updates automatically.

### Everyday Prompts You Can Copy & Paste

1. **Collect & Read a Source (Paper, Video, Podcast, Web Article, or PDF)**
   > Use TransFolio to capture `https://arxiv.org/abs/2505.17612`, write a faithful reading digest linked back to the original evidence, validate it, and summarize the key takeaways for me.

2. **Turn Sources into a Verified Wiki Topic (Review Before Publish)**
   > Draft or update the `local-inference` wiki topic using my newly captured sources, seal it with verbatim quotes, and show me the Review Card and Obsidian diff link. Wait for my explicit approval before publishing.

3. **Recheck & Evolve Notes When New Evidence Arrives (`Dreaming`) — or Undo**
   > I just added a new replication study. Run a TransFolio Dreaming check on `local-inference`, show me which conclusions changed or drifted, and prepare a revision card for my review.
   >
   > *(To undo a published update)*: Prepare a revert proposal for the last update to `local-inference` so I can review and roll it back safely.

4. **Ask Questions Grounded Strictly in Your Published Wiki (Read-Only Q&A)**
   > Search my TransFolio wiki and answer: "Under what batch sizes does 4-bit quantization hold accuracy?" Cite the published notes and exact quotes, tell me any gaps, and do not modify the Vault.

5. **Follow YouTube Channels, Podcasts & Research Topics Automatically**
   > Subscribe to this podcast/YouTube channel (or arXiv topic `agent distillation`) in TransFolio and show me recent uncaptured episodes.
   >
   > *(Zero-token overnight sync)*: Set this subscription to `capture`, backfill since `2026-01-01`, and schedule it to run only during `00:00–06:00` on AC power using local ASR only (keep automatic LLM digesting disabled).
   >
   > *(Optional cost-capped auto-digest)*: Enable automatic digest with at most 2 digests per run, 5 per day, and 60,000 characters per source; never auto-publish to my formal wiki.

6. **Transcribe Podcasts or Videos Locally (Optional ASR)**
   > Set up local speech transcription in TransFolio for me (Qwen3-ASR on Apple Silicon, or Whisper on Intel/Linux) — or connect my OpenAI-compatible transcription endpoint without saving plaintext API keys.

7. **Find and Digest Episodes on a Topic**
   > Use TransFolio to find three recent podcast or YouTube episodes about running small language models locally. Show me the verified shortlist, then capture the episodes I pick and write validated Chinese digests with timestamps and links to the transcripts.

### Supported Sources

- **arXiv papers** — full metadata + full-text extraction with line numbers.
- **YouTube videos & channels** — single videos (`watch`, `youtu.be`, `live`, `shorts`) with manual captions preferred; channel/playlist URLs list recent episodes and ask which to capture or follow.
- **Podcasts & recurring feeds** — public RSS/Atom feeds, Apple Podcasts, and Xiaoyuzhou FM (小宇宙), with unified subscription tracking for YouTube, podcasts, and arXiv topics.
- **Web articles & local PDFs** — clean Markdown extraction for web pages and page-anchored (`## Page N`) extraction for local or direct web PDFs.

---

## Browse Your Vault in Obsidian

1. Open **Obsidian** → **Open folder as vault** → select your TransFolio Vault folder.
2. Open **`START_HERE.md`** for a quick folder map or **`wiki/_index.md`** to browse published topics.

| Vault Folder | What Lives Here |
| --- | --- |
| `START_HERE.md` | Welcome guide and quick safety tips inside Obsidian |
| `sources/` | Original captured evidence with line numbers & timestamps |
| `library/` | Faithful reading digests and validation reports |
| `reviews/` | Pending review cards, side-by-side diffs, and verified quote tables |
| `wiki/` | Your approved, published wiki pages and `_index.md` |

> **Tip:** Avoid editing files inside `wiki/` directly in Obsidian — ask your AI Agent to revise and re-seal a proposal instead so every quote stays verified and traceable.

---

## Advanced & Developer Reference

<details>
<summary><strong>30-Second Local Demo & Human-Readable CLI (<code>--human</code>)</strong></summary>

Try TransFolio completely offline in 30 seconds — creates synthetic sources, a validated digest, a published topic, and a pending Dreaming proposal:

```bash
wiki demo --human
wiki --vault ./transfolio-demo-vault status --human
wiki --vault ./transfolio-demo-vault show local-inference --human
```

To watch fabricated-quote blocking (`QUOTE_NOT_FOUND` with `repair_hints.closest_lines`), Dreaming review, and read-only Q&A in a single four-act offline walkthrough:

```bash
python3 scripts/run_demo_walkthrough.py --fast
```

- **Auto Vault detection:** Once installed, commands automatically find your active Vault in this order: `--vault` > `TRANSFOLIO_VAULT` > `KW_VAULT` (backward-compatible alias) > current or parent Vault directory (works inside `wiki/`, `sources/`, etc.) > `./vault`. You only need `--vault <path>` when switching to another Vault (such as the demo Vault above).
- **Readable vs. JSON output:** By default, CLI commands output deterministic JSON (`ok`, `data`, `error_code`, `repair_hints`) for scripts and Agents. Pass `--human` (before or after the subcommand, e.g. `wiki status --human` or `wiki --human status`) for clean terminal formatting.
- **Live progress:** `wiki capture` and `wiki asr setup/start/restart` stream concise stage progress to `stderr` without polluting `stdout` JSON. Set `TRANSFOLIO_QUIET=1` to silence `stderr` progress.

</details>

<details>
<summary><strong>MCP Clients & Profiles (Claude Desktop, Cursor, Windsurf, Codex, Claude Code)</strong></summary>

TransFolio's zero-dependency local MCP stdio server (`io.github.tonylt/transfolio`) exposes profiled toolsets plus read-only Resources and Prompts:

| Profile | Default For | Measured Tool Footprint | Included Capabilities |
| --- | --- | --- | --- |
| `bridge` | `codex`, `claude-code`, `wiki agent` | 6 tools (~1,317 tokens) | Host-network tools (`wiki_capture`, `wiki_list_episodes`, `wiki_feed_*`, `wiki_asr_status`) while Skills + CLI handle local Vault work |
| `reader` | `claude-desktop`, `cursor`, `windsurf` | 7 tools (~1,109 tokens) | Read/capture tools (`wiki_topics`, `wiki_search`, `wiki_show`, `wiki_read_evidence`, `wiki_sources`, `wiki_status`, `wiki_capture`) + read-only Resources/Prompts |
| `full` | Direct `wiki mcp` | 24 tools (~3,953 tokens) | Full MCP tool surface (capture, feeds, schedule, digest validation, prepare, review, proposals, status, recover) |

To generate ready-to-paste client configs, run the commands below. Add `--uvx` only once TransFolio is available on PyPI.

```bash
wiki mcp --print-config claude-desktop --human
wiki mcp --print-config cursor --human
wiki mcp --print-config windsurf --human
wiki mcp --print-config codex --human
wiki mcp --print-config claude-code --human
```

During `./install.sh`, detected Codex and Claude Code installations are automatically registered with `--vault` bound to your initialized Vault.

</details>

<details>
<summary><strong>Local & Cloud ASR Configuration</strong></summary>

Three ways to transcribe podcasts or videos without publisher captions:

```bash
# Option A — Managed local Qwen3-ASR (Apple Silicon, isolated in .venv-asr/)
wiki asr setup --engine qwen3-asr --human
wiki asr start

# Option B — Managed local Whisper (mlx-whisper on Apple Silicon; faster-whisper on Linux/Intel)
wiki asr setup --engine whisper --human
wiki asr start

# Option C — Any OpenAI-compatible /v1/audio/transcriptions endpoint (stores env var name only, never plaintext keys)
wiki asr configure --endpoint https://api.example.com/v1/audio/transcriptions --model whisper-1 --api-key-env OPENAI_API_KEY
```

Lifecycle commands: `wiki asr status --human`, `wiki asr watch`, `wiki asr logs -f`, `wiki asr restart`, `wiki asr stop`, `wiki asr disable` (default scale-to-zero idle timeout: 900s).

> **First-run model download & HuggingFace mirror:** Managed local ASR weights (~1.6 GB for Whisper, ~2.0 GB for Qwen3-ASR) download on first transcription into `~/.cache/huggingface/hub` (or `$HF_HUB_CACHE`). If HuggingFace is slow or restricted, set `export HF_ENDPOINT="https://hf-mirror.com"` before running `wiki asr start` or `wiki capture`.

</details>

<details>
<summary><strong>CLI Command Reference, Automation &amp; Error Recovery</strong></summary>

All commands below auto-detect your active Vault (from current/parent Vault directory, `TRANSFOLIO_VAULT`, or `./vault`). Only pass `--vault <path>` when targeting a different Vault.

#### Common Workflow Commands

```bash
# Capture, import & validate digest
wiki capture https://arxiv.org/abs/2505.17612
wiki capture https://www.youtube.com/watch?v=dQw4w9WgXcQ
wiki capture https://www.xiaoyuzhoufm.com/episode/<eid> --asr qwen3-asr
wiki capture /path/to/local-paper.pdf
wiki import /path/to/local-paper.pdf --kind paper
wiki sources --human
wiki validate-digest "$SOURCE_ID" "$DIGEST_PATH" --version "$SOURCE_VERSION"

# Prepare, seal, review, publish & Dreaming
wiki prepare local-inference --source "$PAPER_ID" --source "$PODCAST_ID" --title "Local Inference"
wiki seal "$RUN_ID" library/draft.md --summary library/changes.md --model-id "$MODEL_ID"
wiki review "$PROPOSAL_ID" --human
wiki amend "$PROPOSAL_ID" --revision 1 library/revised.md --summary library/changes.md
wiki publish "$PROPOSAL_ID" --revision 2 --seal "$REVISION_2_SEAL"
wiki prepare local-inference --dream --source "$CHALLENGE_ID"

# Read-only queries & recovery
wiki status --human
wiki topics --human
wiki search "quantization batch" --limit 5 --human
wiki show local-inference --human
wiki revert "$PUBLISHED_COMMIT" --reason "Revert to pre-revision conclusion"
wiki recover
```

#### Automated Feed Sync & Scheduling

Subscriptions support `notify`, `capture`, and `digest` modes. Automatic LLM digesting is protected by a triple lock: global `enabled=false` default, subscription `mode=digest`, and explicit `--with-digest`. Auto-digest never publishes to `wiki/`.

```bash
# Zero-token overnight capture & local ASR (macOS launchd)
wiki feed policy "$SUB_ID" --mode capture --auto-since 2026-01-01
wiki feed sync "$SUB_ID" --dry-run --window 00:00-06:00 --include-backfill --ac-only --asr qwen3-asr
wiki feed schedule install --at 00:30 --window 00:00-06:00 --include-backfill --ac-only --prevent-sleep --asr qwen3-asr
wiki feed schedule status
wiki feed schedule uninstall

# Linux / WSL: read-only systemd user unit or crontab generator (writes zero host files)
wiki feed schedule print-config systemd --at 00:30 --window 00:00-06:00 --include-backfill --human
wiki feed schedule print-config cron --every 6h --human

# Optional cost-gated auto-digest (enable / disable globally)
wiki feed digest-config --enable --max-per-run 2 --max-per-day 5 --max-source-chars 60000
wiki feed digest-config --disable
```

#### CLI Quick Reference

| Command | Arguments / Role |
| --- | --- |
| `init` | `[vault] [--attachments <dir>]` (defaults to `./vault`) |
| `doctor` | `[--bin-dir <dir>] [--human]` — offline, read-only environment & active Vault ASR check |
| `update` | `[--check] [--remote <name>] [--branch <name>] [--skip-deps\|--sync-deps] [--bin-dir <dir>] [--human]` — check for or apply safe TransFolio updates |
| `capture` | `<url-or-pdf> [--asr <auto\|none\|qwen3-asr\|whisper>] [--asr-endpoint <url>] [--lang <tag>] [--download-media] [--episode <hint>]` |
| `import` | `<path> --kind <paper\|transcript\|article> [--title <title>] [--source-id <id>] [--url <url>] [--lang <tag>] [--public-safe]` |
| `sources` / `evidence` | List registered sources / read line-numbered `evidence.md` window (`--start-line`, `--max-lines`) |
| `episodes` | `<url> [--limit <n>]` — list recent channel/playlist/podcast episodes with capture status |
| `feed` | `add` / `policy` / `sync` / `digest-config` / `schedule {install,status,uninstall,print-config <systemd\|cron>}` / `list` / `check` / `remove` |
| `asr` | `setup` / `configure` / `start` / `restart` / `status` / `watch` / `logs` / `stop` / `disable` |
| `validate-digest` | `<source-id> <digest.md> [--version <version>]` |
| `prepare` | `<topic> [--title <title>] [--source <id>]... [--dream [--remove-source <id>]...]` |
| `seal` / `amend` | Seal a candidate (`<run-id> <candidate.md> --summary <summary.md>`) or revise a pending proposal |
| `review` / `proposals` | Inspect sealed `review_card` (`--human`) / list proposals (`--status pending\|published\|rejected\|superseded\|all`) |
| `publish` / `reject` / `revert` | Approve (`--revision <n> --seal <sha256>`), reject, or prepare a revert proposal |
| `recover` | Reconcile an interrupted publish transaction |
| `status` / `topics` / `search` / `show` | Strictly read-only Vault overview and published knowledge queries |
| `mcp` | Run local stdio MCP server; `--profile bridge\|reader\|full`, `--print-config <client>`, `--uvx` |
| `demo` | `[path] [--force] [--human]` — create a synthetic demo Vault |
| `agent` | `[--tool auto\|codex\|claude] [--mcp-profile bridge\|reader\|full] [--dry-run] [-- <args>...]` |

#### Common Error Codes & Recovery

| Error Code | Recovery |
| --- | --- |
| `VAULT_NOT_INITIALIZED` | Run inside your Vault folder, set `TRANSFOLIO_VAULT`, pass `--vault <path>`, or ask your Agent to initialize the Vault. |
| `GIT_AUTHOR_MISSING` | Ask your Agent to configure the Vault author identity (or re-run `./install.sh` to set it automatically). |
| `ADAPTER_UNSUPPORTED` / `FETCH_FAILED` | Check `stage` and `repair_hints`, verify the URL, or fall back to `wiki import`. |
| `ASR_UNAVAILABLE` / `ASR_FAILED` | Start local ASR (`wiki asr start`) or import an existing transcript with the same `--source-id`. |
| `MISSING_SEGMENT` / `BROKEN_LINK` / `OVER_COMPRESSED` / `UNTRANSLATED_DIGEST` | Ask your Agent to fix the flagged sections in `validation.json` / `repair_hints` and re-run `validate-digest`. |
| `QUOTE_NOT_FOUND` | Check `repair_hints.closest_lines` for exact source wording; revise or drop unsupported claims. |
| `STALE_BASELINE` / `SEAL_MISMATCH` | Re-run `prepare` on the latest baseline, re-seal, and approve the new revision. |
| `LOCK_TIMEOUT` | Wait for concurrent Vault writes to finish and retry. |
| `GIT_DIRTY_CONFLICT` | Run `wiki recover` (or ask your Agent to inspect and restore accidental direct edits under `wiki/`). |

</details>

<details>
<summary><strong>For Contributors: Offline Tests &amp; Benchmark v1</strong></summary>

Run the deterministic offline test suite and immutable Benchmark v1:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

[Benchmark v1](benchmarks/v1/manifest.json) verifies SHA-256 integrity of five public-safe synthetic fixtures and evaluates six deterministic tasks (digest coverage, verbatim sealing & fabricated quote blocking, Dreaming drift classification, read-only Q&A invariant, and revert). To evaluate model submissions:

```bash
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode submissions \
  --submissions /path/to/model-outputs --model-id qwen3.5-9b-4bit --out /tmp/scorecard.json
```

See [tasks](benchmarks/v1/tasks/), [reference](benchmarks/v1/reference/), and the [acceptance runbook](docs/acceptance-runbook.md) for details.

</details>

## Honest Boundaries & Known Limitations

The core uses POSIX `fcntl` file locks (including WSL on Windows); the built-in scheduler is macOS-first, while `feed sync` remains available cross-platform. Search over formal `wiki/` content is deterministic keyword search rather than opaque vector embeddings. See the [Benchmark v1 report](docs/benchmark-v1-report.md), [adapter guide](docs/writing-an-adapter.md), and [demo recording guide](docs/demo-recording-guide.md).

---

## License

Released under the [Apache License 2.0](./LICENSE). The core trust engine (`seal` verbatim verification, `Dreaming` drift detection, Git-atomic publish/revert, local MCP server, and Benchmark v1) will always remain open source.

---

*In memory of Chuan.*
