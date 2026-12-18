<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/brand/logo-horizontal-dark.svg">
    <img src="./assets/brand/logo-horizontal-light.svg" alt="TransFolio" width="360">
  </picture>
</h1>

<!-- mcp-name: io.github.torchuan-lab/transfolio -->

English | [中文](./README.zh-CN.md)

[![CI](https://github.com/torchuan-lab/transfolio/actions/workflows/ci.yml/badge.svg)](https://github.com/torchuan-lab/transfolio/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/transfolio)](https://pypi.org/project/transfolio/)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Offline tests and 6 benchmark tasks](https://img.shields.io/badge/tests-offline%20%2B%206%20benchmark%20tasks-brightgreen)](#advanced--developer-reference)
[![OKF v0.3 compatible](https://img.shields.io/badge/OKF-v0.3%20Compatible-blueviolet)](#browse-your-vault-obsidian-notion-logseq-or-any-markdown-editor)
[![TransFolio website](https://img.shields.io/badge/Website-transfolio-blue)](https://torchuan-lab.github.io/transfolio/)

> **The 100% offline, note-app-agnostic NotebookLM & LLM Wiki engine. Turn confidential PDFs, podcasts, papers, earnings calls, and videos into a zero-lock-in research wiki with verifiable quotes.**

> **Prefer a zero-config native Mac App?** **TransFolio for Mac** (Apple Silicon offline NotebookLM + bot-free meeting capture & Voice Memos + overnight Morning Briefings) enters **Free Public Beta in Jan 2027**. [Join the waitlist & lock the $49 Founding License →](https://tally.so/r/laNxAX) *(no payment today)*

TransFolio keeps your Vault in plain Markdown + Git and uses **Open Knowledge Format (OKF v0.3)**-compatible metadata for digests and wiki pages. Read the files in **Obsidian**, **Logseq**, or any Markdown editor, or import the Markdown into **Notion**. Give your AI agent a link, a PDF, or just a paper or podcast title. TransFolio captures evidence locally with line or timestamp anchors, and your agent drafts a digest in your preferred language. `seal` checks each listed quote word-for-word before you review and approve publication.

<p align="center">
  <img src="docs/assets/transfolio-demo.gif" alt="TransFolio four-act terminal demo: demo Vault, deterministic hallucination blocking (QUOTE_NOT_FOUND), Dreaming drift review, and read-only Q&A" width="860" />
</p>
<p align="center">
  <sub>Recorded offline from real <code>folio</code> CLI output — reproduce locally with <code>folio demo --human</code> or <code>python3 scripts/run_demo_walkthrough.py --fast</code>.</sub>
</p>

---

## Why TransFolio?

- **Host-Agent-First — Zero Local LLM Required** — Works out of the box with **Claude Code**, **Codex**, **OpenCode**, and **Pi** via the unified `folio` CLI, 4 bundled Skills, and 3-profile stdio MCP server. Your Host Agent handles reading, filtering, and synthesis; `folio` handles deterministic capture, citation sealing, drift checks, Git transactions, and briefings (local LLMs remain strictly optional for air-gapped `local_only` automation, while optional Apple Silicon local ASR transcribes captionless podcasts/videos).
- **Dual-Track High-Quality Paper Discovery (`folio discover`)** — Combines high-citation landmark papers (OpenAlex) with title/abstract-scoped frontier preprints (arXiv) using zero API keys. Automatically surfaces peer-reviewed venues, open code links, citation counts, and filters out arXiv `withdrawn` / `text_overlap` admin flags; persist Host-Agent scores via `folio triage <id> --record <json>` with no local LLM.
- **Zero Lock-In & OKF v0.3 Compatible** — Your Vault holds captured evidence, digests, briefings, review cards, and published pages in plain Markdown + Git. Digests and published pages use OKF v0.3-compatible frontmatter and standard relative links by default, with optional Obsidian `[[wikilinks]]`.
- **Deterministic Verbatim Citation Gate (`seal`)** — Before any wiki page can be published, a pure Python standard-library verifier checks every quoted excerpt verbatim against exact source line numbers or audio timestamps. Even a one-digit hallucination (`98.4%` → `99.4%`) is blocked (`QUOTE_NOT_FOUND`) with `closest_lines` repair hints.
- **Evidence Drift & Wiki Health (`Dreaming` + `folio lint`)** — `Dreaming` flags shifted or broken citations for review. When new evidence changes a conclusion, you can review a draft that dates and preserves the superseded claim. Read-only `folio lint` flags orphan pages, broken links, expired `stale_after` dates, and oversized indexes.
- **Human-Gated Publishing & Strictly Read-Only Q&A** — Review cards offer `1/2/3` to approve, request changes, or reject a draft. Publishing creates an atomic Git commit. `folio revert` prepares a rollback for your review, and Q&A over published pages is strictly read-only.

<details>
<summary><strong>How TransFolio Compares (vs. Cloud Notebooks, Vector RAG &amp; Note-App AI Plugins)</strong></summary>

| Capability | TransFolio | Cloud AI Notebooks (e.g. NotebookLM) | Vector-DB RAG | Note-App AI Plugins |
|---|---|---|---|---|
| Local-first & Note-App Agnostic | Plain Markdown and Git, with OKF v0.3-compatible pages | Hosted cloud workspace | Deployment-dependent | Locked to one note app |
| Deterministic Verbatim Citation Gate (`seal`) | Exact line/timestamp excerpt gate before review | Source-grounded answers, no local publish gate | Retrieval similarity only | Plugin-dependent |
| Evidence Drift & Wiki Health (`Dreaming` + `lint`) | Auditable drift diffs, `stale_after`, read-only `lint` | Manual source refresh | Re-indexing only | Plugin-dependent |
| Human-Gated Git Publish & Revert | Isolated review inbox, `1/2/3` approval, atomic Git history | Platform workflow | Application-dependent | Plugin-dependent |
| Agent Ergonomics (`CLI + Skills` + Profiled MCP) | Unified `folio` CLI, 4 Skills, 3-profile stdio MCP | Web workspace | Custom integration | App-bound UI |

</details>

---

## Who It's For: 3 Core Workflows

### 1. AI & Technical Researchers — *Discover High-Signal Papers & Synthesize with Verifiable Citations*
- **Discover & Filter Before Reading**: Run `folio discover "JEPA" --categories cs.CV,cs.LG,cs.AI,cs.RO --sort hybrid --human` to surface both foundational landmarks (e.g. I-JEPA, V-JEPA 2, LeJEPA) and peer-reviewed frontier preprints while filtering out off-domain noise and arXiv `text_overlap`/`withdrawn` flags. Persist Host-Agent triage verdicts (`folio triage <id> --record <json>`), then read with `skim` (Keshav 5Cs) or `deep` (QALMRI + exact numbers, limitations, and line anchors).
- **Compile & Evolve**: Synthesize multiple sources into `synthesis` or `concept` pages and verify the quotes with `seal`. When a replication study narrows a claim, review the original and proposed wording side by side before publishing the revision to Git.

### 2. U.S. Equity & Tech Investors (e.g. NVIDIA, Tesla) — *Track Earnings & Guidance Across Quarters*
- **Trace Every Figure**: Capture quarterly earnings calls and 10-K/10-Q PDFs locally. Digests separate **Prepared Remarks** from **Analyst Q&A**, preserve GAAP/Non-GAAP and YoY/QoQ qualifiers, and use `.knowledge-wiki/glossary.json` to correct names such as `Blackwell`, `FSD`, and `Megapack`.
- **Auditable Entity Pages**: Maintain dated `entity` pages with `stale_after` set to the next earnings season. Use `Dreaming` to compare new results and guidance with earlier commitments. Date superseded figures to keep the history traceable.

### 3. Tech Creators & Heavy Podcast Listeners — *Cross-Language Tracking & Unslop Verified Drafts*
- **Effortless Discovery & Overnight Sync**: Ask your Agent to find a podcast or paper by title (no URL needed), pick full-length episodes from a 10-episode discovery card (YouTube Shorts & `<= 3 min` clips filtered out by default; pass `--include-shorts` if needed), and schedule zero-token overnight backfill using local Apple Silicon **Qwen3-ASR** or **Whisper**.
- **Verifiable Material for Writing**: Keep the original-language evidence and read **Unslop** digests in your preferred language — including a 6-section podcast/video deep digest template with speaker-attributed first-person refined transcripts. Query your published wiki in strictly read-only mode to pull verbatim quotes and data points with line or timestamp citations for X threads, newsletters, Xiaohongshu, or Zhihu.

---

## 1-Minute Setup with Your AI Agent (Recommended)

Works on **macOS, Linux, and Windows (WSL)** with **Python 3.11+**. You do **not** need to know terminal or Git commands.

Open **Claude Code**, **Codex**, **OpenCode**, or **Pi**, and paste this prompt directly:

> Please help me install and set up TransFolio on this computer:
> 1. Install `transfolio` from PyPI using `uv tool install transfolio` (or `pipx install transfolio`; fall back to cloning `https://github.com/torchuan-lab/transfolio.git` and running `./install.sh` if neither tool is installed), then run `folio setup --yes` so the `folio` CLI, all 4 bundled Agent Skills, local MCP server, and a personal TransFolio Vault are configured automatically.
> 2. Run `folio doctor --human` to confirm everything is healthy.
> 3. Tell me the exact Vault folder path I can open in Obsidian (or my Markdown editor), and ask if I'd like to create a 30-second sample demo Vault first.

<details>
<summary><strong>Manual Terminal Installation (Official PyPI Install, Zero-Install Demo &amp; Source Checkout)</strong></summary>

No Homebrew, Poppler, Node, or external web-scraping binaries are required. The PyPI wheel bundles the core engine, capture dependencies (`pypdf`, `trafilatura`, `yt-dlp`), and all 4 Agent Skills (`capture`, `briefing`, `digest`, `llm-wiki`) — no `git clone` required.

```bash
# Official installation (recommended — zero git clone, includes CLI + all 4 Skills + MCP + Vault)
uv tool install transfolio   # or: pipx install transfolio
folio setup                  # 6-step interactive wizard with backtracking, language & optional ASR (or: folio setup --yes)

# 30-second zero-install trial via uvx
uvx --from transfolio folio demo --human
uvx --from transfolio folio discover "JEPA" --sort hybrid --limit 10 --human

# Optional: source checkout install (for contributors / developers)
git clone https://github.com/torchuan-lab/transfolio.git && cd transfolio
./install.sh          # creates isolated .venv + runs folio setup
```

The Web UI, `folio ask`, and the updated import, publishing, briefing, and model privacy behavior described below apply to the unreleased source checkout. See the [changelog](CHANGELOG.md) for the 0.1.4 release notes.

- `folio ui` — launch the local Companion Web UI (`http://127.0.0.1:7842`) with Morning Paper / Midnight Study themes, drag-and-drop capture, Dreaming, and grounded Q&A with clickable verified citations.
- `folio ask "<question>" --mode qa|x_thread|wechat|xiaohongshu|memo --human` — read-only Q&A and drafting based on published topics and their bound evidence by default. Add `--include-sources` or select **本次纳入相关补充资料** in the Web UI to include related source material for that request. For the Web API, pass the JSON boolean `include_sources: true`. The same model privacy rules apply to the expanded scope. If the selected scope has no relevant evidence, the command returns without calling a model. To be marked as a verbatim match, a quote needs a unique ID referenced in the answer and a match within one continuous excerpt sent from that source version. The Web UI and terminal show verbatim matches apart from unverified quotes and provide the source version and line location for each match.
- `folio dream scan --human` / `folio dream run --human` — preview candidates or run Dreaming and seal proposals for approval.
- `folio --version` (or `folio -V`) — print installed TransFolio version.
- `folio doctor --human` — offline, read-only health check (Python, Obsidian, active Vault ASR config, Skills, MCP clients).
- `folio update --human` (or `folio update --check --human`) — check for or apply updates to a PyPI (`uv tool` / `pipx`) install or Git checkout while preserving Vaults and `.venv-asr`.
- `folio agent` — one-click launch of Codex or Claude Code with local MCP, Vault write access, and local loopback access (for local ASR / oMLX) pre-configured.
- `folio setup --uninstall` (then `uv tool uninstall transfolio` or `pipx uninstall transfolio`; or `./install.sh --uninstall` for source installs) — removes managed skill symlinks and MCP registration while preserving Vaults and notes.

After updating an older source checkout, rerun `./install.sh` if `folio` is missing. Once `folio` is ready, source setup and updates remove the legacy `wiki` and `transfolio` launchers managed by that checkout. Generate an updated MCP configuration with `folio mcp --print-config <client>`.

</details>

<details>
<summary><strong>Install the Codex or Claude Code plugin (optional)</strong></summary>

The plugin installs the `capture`, `briefing`, `digest`, and `llm-wiki` skills. The skills use your existing `folio` installation and Vault, and can reuse your MCP configuration when needed. Follow the setup above if you still need to install `folio` or initialize a Vault.

From the root of the cloned repository, run the commands for your client.

```bash
# Codex
codex plugin marketplace add .
codex plugin add transfolio@transfolio

# Claude Code
claude plugin marketplace add ./
claude plugin install transfolio@transfolio
```

</details>

---

## How to Use TransFolio in Your AI Agent

Talk naturally to **Claude Code, Codex, OpenCode, or Pi** (or launch directly via `folio agent`). Behind the scenes, the bundled Skills ([capture](skills/capture/SKILL.md), [briefing](skills/briefing/SKILL.md), [digest](skills/digest/SKILL.md), [llm-wiki](skills/llm-wiki/SKILL.md)), local stdio MCP server, and `folio` CLI coordinate fetching, validation, sealing, and Vault updates automatically.

### Everyday Prompts You Can Copy & Paste

1. **Discover & Filter High-Quality Topic Papers (Zero Local LLM Required)**
   > Discover high-quality **JEPA** world-model papers in `cs.CV,cs.LG,cs.AI,cs.RO` using `folio discover "JEPA" --sort hybrid --exclude ultrasound,equities,plasma,sketch`. Show me a shortlist combining landmark high-citation papers and recent peer-reviewed frontier work with clear keep/drop reasons; after I confirm, capture my picks, record your triage scores via `folio triage --record`, and build today's briefing.

2. **Find, Capture & Skim/Deep-Read Any Source (Even Without a URL)**
   > Find the latest episode of *Dwarkesh Podcast* (or capture `https://arxiv.org/abs/2505.17612`), confirm the URL with me first, then capture it and give me a `skim` digest in my preferred language so I can decide whether to upgrade it to `deep`.

3. **Compile and Review a Verified Topic or Company Entity Page**
   > Synthesize my latest earnings call and 10-Q sources into the `nvidia` entity page (set `stale_after` to the next earnings date in `YYYY-MM-DD`). Seal the draft, then show me the review card and a three-line summary so I can approve the local write.

4. **Evolve Notes When New Evidence Arrives (`Dreaming`) — or Undo**
   > I just added a new replication study. Run a TransFolio Dreaming check on `local-inference` and apply *Close, Don't Delete*. Show me any conflicting claims on the review card. Ask before writing to the local wiki and before refreshing today's briefing.
   >
   > *(To undo any published update)*: Prepare a revert proposal for the last update to `local-inference` so I can confirm and roll it back safely.

5. **Read-Only Q&A & Unslop Creator Material Extraction**
   > Search my published TransFolio wiki (read-only) and pull the key verified metrics, caveats, and verbatim quotes with line/timestamp anchors on 4-bit quantization so I can write a concise X thread without any AI fluff.

6. **Audit Wiki Health (`folio lint`) & Follow Channels Overnight**
   > Run `folio lint` on my Vault to check for orphan pages, broken links, expired `stale_after` pages, or index bloat.
   >
   > *(Zero-token overnight sync)*: Show the latest 10 episodes of this YouTube channel / podcast (flagging Shorts), subscribe in `capture` mode, and schedule overnight `00:00–06:00` AC-only local ASR backfill without enabling auto-digest.

### Supported Sources

- **arXiv papers & topic discovery (`folio discover`)** — stateless dual-track topic discovery combining OpenAlex citations/venues with title/abstract-scoped arXiv search (open code links + automatic `withdrawn`/`text_overlap` filtering), plus full-text line-numbered paper capture.
- **YouTube videos & channels** — single videos (`watch`, `youtu.be`, `live`, `shorts`) with manual captions preferred; channel/playlist discovery and subscription updates filter out Shorts and short clips (`<= 3 min`) by default (pass `--include-shorts` to include them) and render a numbered episode card so you pick only what matters.
- **Bilibili videos** support public `BV`, `av`, and `b23.tv` links with `folio capture`. It captures part 1 by default and accepts `?p=N` to select another part. Clips up to 90 seconds are marked as Shorts. When public JSON or SRT subtitles are unavailable or require login, configured ASR can transcribe public audio. To resume a `partial_asr` capture, retry the same part after setting up ASR or run `folio import "<file>" --kind transcript --source-id "<source-id>"` with the returned ID.
- **Podcasts & recurring feeds** — public RSS/Atom feeds, Apple Podcasts (with automatic Apple iTunes directory fallback when publisher RSS such as Xiaoyuzhou `feed.xyzfm.space` is blocked), and Xiaoyuzhou FM (小宇宙), with unified subscription tracking for YouTube, podcasts, and arXiv topics.
- **Company earnings & investor relations (IR)** — [follow public RSS/Atom feeds](#follow-company-investor-relations-feeds) and capture earnings calls, releases, and filings from supported video, audio, web, or PDF sources.
- **Web articles, local PDFs & restricted-platform fallback** — clean Markdown extraction for web pages (following safe `<meta http-equiv="refresh">` redirects automatically), page-anchored (`## Page N`) PDF extraction, and platform-specific `folio import` fallback guidance for paywalled pages, WeChat, X, or scanned PDFs (never storing plaintext credentials).
- Use `folio capture <url> --local-only` or `folio import <file> --kind <kind> --local-only` to mark sensitive material local-only. Adding it to a published public topic requires `folio prepare <topic> --source <id> --promote-topic-local-only`; MCP redacts local-only items by default (`privacy.mcp_expose_local_only = false`).

**Local file imports (unreleased source checkout).** `folio import`, MCP `wiki_import`, and Web uploads default to `local_only`. The CLI `--url` flag and MCP `url` field record provenance only. To allow configured external models to process the file from this import, use `--public-safe`, pass the JSON boolean `public_safe: true` to MCP or the Web API, or confirm permission under **Options (选项)** next to **Import file (导入文件)**. Publication requires separate authorization.

Combining `--public-safe` and `--local-only` is an error. JSON privacy fields require booleans and reject conflicting `true` values. `local_only: false` on its own keeps the local-only default. Reimporting preserves any existing local-only restriction on the source or version. `folio capture <url>` uses the link capture privacy rules.

New imports with non-ASCII filenames receive distinct automatic IDs. Reimports can reuse their existing IDs. Upgrading preserves existing IDs, source groupings, and privacy flags.

#### Check older Web uploads

Earlier Web previews could mark uploads `public` by default. The released 0.1.4 package can also mark a local import with an HTTP or HTTPS provenance URL as public. Use `folio import ... --local-only` for private files on 0.1.4. Upgrading leaves existing flags in place. Before reviewing a Vault with older uploads, pause tasks that can send Vault data to external models.

<details>
<summary>Run the local upload audit</summary>

Replace `/path/to/vault` with the Vault folder and run this in a local terminal with Python 3.11 or newer.

```bash
python3 - "/path/to/vault" <<'PYTHON'
import json
import sys
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

vault = Path(sys.argv[1]).expanduser().resolve()
registry = vault / ".knowledge-wiki" / "sources"
web_uploads, other_imports = [], []
incomplete = False
read_errors = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError)

def read_record(path):
    if path.resolve() != path:
        raise ValueError
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError
    return record

try:
    if registry.resolve() != registry:
        raise ValueError
    source_files = sorted(path for path in registry.iterdir() if path.suffix == ".json")
except read_errors:
    sys.exit("Audit incomplete. Check that the Vault registry is readable locally.")

for source_file in source_files:
    try:
        source = read_record(source_file)
        if source.get("privacy_scope") == "local_only":
            continue
        versions = source["versions"]
        if not isinstance(versions, list):
            raise ValueError
    except read_errors:
        incomplete = True
        continue
    for version in versions:
        try:
            path = vault / version["metadata_path"]
            if (path.parent.parent != vault / "sources" / source_file.stem
                    or path.parent.name != version["version"] or path.name != "metadata.json"):
                raise ValueError
            meta = read_record(path)
            scope = meta.get("privacy_scope")
            if scope == "local_only":
                continue
            if scope != "public":
                incomplete = True
                if source.get("privacy_scope") != "public" and meta.get("public_safe") is not True:
                    continue
            urls = [urlsplit(meta.get(key) or "") for key in ("original_url", "canonical_url")]
            file_urls = [url for url in urls if url.scheme == "file"]
            candidate = {"source_id": source_file.stem, "version": path.parent.name}
            if any(PurePosixPath(unquote(url.path)).parent.name.startswith("transfolio-upload-")
                   for url in file_urls):
                web_uploads.append(candidate)
            elif file_urls or meta.get("details", {}).get("imported_filename"):
                other_imports.append(candidate)
        except read_errors:
            incomplete = True

for candidate in web_uploads + other_imports:
    print(json.dumps(candidate))
if incomplete:
    sys.exit("Audit incomplete. Some records could not be checked. Review them locally.")
PYTHON
```

The read-only scan prints candidate source IDs and versions, with the old Web upload path pattern listed first even after temporary files have been removed. It also lists other public imports and skips sources already marked local-only. If the scan reports incomplete results, review the remaining records locally. Check each candidate's origin and permission locally, and verify any publication or transfer separately.

Keep the list and its source material out of cloud chats and external agents, including via MCP. Until you finish reviewing, read the material locally or use a verified on-device model. After backing up the Vault, mark each confirmed private source as local-only by reimporting the original under the same source ID. For example, run `folio --vault "/path/to/vault" import "<file>" --kind article --source-id "<source-id>" --local-only` and select the kind that matches the file (`article`, `paper`, or `transcript`). Confirm `privacy_scope: local_only` in the result. This preserves prior versions and can add a new one. If the original is unavailable, keep the source out of external processing.

</details>

---

## Browse Your Vault (Obsidian, Notion, Logseq, or Any Markdown Editor)

Digests and published wiki pages use OKF v0.3-compatible frontmatter and standard Markdown relative links by default. Import the Markdown into **Notion** for reading. Use the local Vault for YAML metadata and precise evidence anchors.

1. Open your Vault folder in **Obsidian**, **Logseq**, or your preferred Markdown editor.
2. Start at **`START_HERE.md`** for the folder map or **`wiki/_index.md`** to browse published topics.

| Vault Path | Role |
| --- | --- |
| `START_HERE.md` | Welcome guide and safety quick-reference |
| `sources/` | Immutable captured evidence with line numbers, timestamps & metadata |
| `library/` | OKF-compatible `skim` / `deep` reading digests, translations, polished transcripts, triage verdicts & `_index.md` |
| `briefings/` | Rendered daily (`daily/YYYY-MM-DD.md`) and weekly (`weekly/YYYY-Www.md`) issues & `_index.md` archive |
| `reviews/` | Isolated pending review cards, side-by-side diffs, and verified quote tables |
| `wiki/` | Approved published pages (`synthesis`, `concept`, `entity`, `comparison`, `overview`), hot index `_index.md`, and timeline `_log.md` |

> **Tip:** Avoid editing files inside `wiki/` directly — ask your AI Agent to revise and re-seal a proposal instead so every quote, index entry, and Git commit stays verified and traceable.

---

## Advanced & Developer Reference

<details>
<summary><strong>30-Second Local Demo &amp; Human-Readable CLI (<code>--human</code>)</strong></summary>

Try TransFolio completely offline in 30 seconds — creates synthetic sources, a validated digest, a published topic, and a pending Dreaming proposal:

```bash
folio demo --human
folio --vault ./transfolio-demo-vault status --human
folio --vault ./transfolio-demo-vault show local-inference --human
```

`folio demo --force` moves the existing demo Vault and companion attachments to separate sibling directories named `<name>.backup-*` before rebuilding. The command reports backup paths in `--human` output or JSON `data.backup_paths`. To restore the old demo, move the new directories aside and return the backups to their original paths together.

To watch fabricated-quote blocking (`QUOTE_NOT_FOUND` with `repair_hints.closest_lines`), Dreaming review, and read-only Q&A in a single four-act offline walkthrough:

```bash
python3 scripts/run_demo_walkthrough.py --fast
```

- **Auto Vault detection:** Once installed, commands automatically find your active Vault in this order: `--vault` > `TRANSFOLIO_VAULT` > `KW_VAULT` (backward-compatible alias) > current or parent Vault directory (works inside `wiki/`, `sources/`, etc.) > initialized `./vault` > saved default Vault (`~/.config/transfolio/config.json`) > `~/.transfolio/vault` > `./vault`. You only need `--vault <path>` when switching to another Vault (such as the demo Vault above).
- **Readable vs. JSON output:** By default, CLI commands output deterministic JSON (`ok`, `data`, `error_code`, `repair_hints`) for scripts and Agents. Pass `--human` (before or after the subcommand, e.g. `folio status --human` or `folio --human status`) for clean terminal formatting.
- **Live progress:** `folio capture` and `folio asr setup/start/restart` stream concise stage progress to `stderr` without polluting `stdout` JSON. Set `TRANSFOLIO_QUIET=1` to silence `stderr` progress.

</details>

<details>
<summary><strong>MCP Clients &amp; Profiles (Claude Desktop, Cursor, Windsurf, Codex, Claude Code)</strong></summary>

TransFolio's zero-dependency local MCP stdio server (`io.github.torchuan-lab/transfolio`) exposes profiled toolsets plus read-only Resources and Prompts:

MCP redacts local-only sources and topics by default. Set `privacy.mcp_expose_local_only = true` in the Vault config only for a trusted local MCP client. This setting grants that client access to local data. Remote inference and external sharing require separate authorization, and TransFolio keeps local-only model requests on loopback.

In the `bridge` profile, `wiki_feed_sync` rejects `with_digest`, `digest_backend`, and `max_digests`. MCP also blocks configuring or invoking the custom `command` auto-digest backend; configure and run it with the local `folio` CLI instead.

| Profile | Default For | Tools | Included Capabilities |
| --- | --- | --- | --- |
| `bridge` | `codex`, `claude-code`, `folio agent` | 7 | Host-network tools (`wiki_capture`, `wiki_discover_papers`, `wiki_list_episodes`, `wiki_feed_*`, `wiki_asr_status`) while Skills + CLI handle local Vault work |
| `reader` | `claude-desktop`, `cursor`, `windsurf` | 9 | `wiki_topics`, `wiki_search`, `wiki_show`, `wiki_read_evidence`, `wiki_sources`, `wiki_status`, `wiki_lint`, `wiki_discover_papers`, and `wiki_capture`, plus read-only Resources and Prompts. Of these tools, only `wiki_capture` writes to the Vault. |
| `full` | Direct `folio mcp` | 27 | Paper discovery, capture, feeds, schedule, digest and translation validation, prepare, review, proposals, status, lint, and recovery |

To generate ready-to-paste client configs, run the commands below. Add `--uvx` to launch directly from PyPI without a local checkout:

```bash
folio mcp --print-config claude-desktop --human
folio mcp --print-config cursor --human
folio mcp --print-config windsurf --human
folio mcp --print-config codex --human
folio mcp --print-config claude-code --human
```

During `./install.sh`, detected Codex and Claude Code installations are automatically registered with `--vault` bound to your initialized Vault.

</details>

<details>
<summary><strong>Local &amp; Cloud ASR Configuration</strong></summary>

Three ways to transcribe podcasts or videos without publisher captions:

```bash
# Option A — Managed local Qwen3-ASR (Apple Silicon, isolated in .venv-asr/)
folio asr setup --engine qwen3-asr --human
folio asr start

# Option B — Managed local Whisper (mlx-whisper on Apple Silicon; faster-whisper on Linux/Intel)
folio asr setup --engine whisper --human
folio asr start

# Option C — Any OpenAI-compatible /v1/audio/transcriptions endpoint (stores env var name only, never plaintext keys)
folio asr configure --endpoint https://api.example.com/v1/audio/transcriptions --model whisper-1 --api-key-env OPENAI_API_KEY
```

Lifecycle commands: `folio asr status --human`, `folio asr watch`, `folio asr logs -f`, `folio asr restart`, `folio asr stop`, `folio asr disable` (default scale-to-zero idle timeout: 900s).

> **First-run model download & HuggingFace mirror:** Managed local ASR weights (~1.6 GB for Whisper, ~2.0 GB for Qwen3-ASR) download on first transcription into `~/.cache/huggingface/hub` (or `$HF_HUB_CACHE`). If HuggingFace is slow or restricted, set `export HF_ENDPOINT="https://hf-mirror.com"` before running `folio asr start` or `folio capture`.

</details>

<details>
<summary><strong>Briefings &amp; Optional Local Cognitive Operators</strong></summary>

Use `folio briefing [show]` or Web `GET /api/briefing` to read an issue without changing the Vault in either autonomy mode. Web GET stays read-only even with the legacy `auto_build=1` parameter. To build a missing issue, explicitly use `folio briefing show --auto-build`, `folio briefing build`, or the Web build button. Pass `--period daily|weekly`, `--date YYYY-MM-DD`, or `--week YYYY-Www` to select the issue, `--show-skipped` to see skipped items when reading, and `--human` for terminal output. Briefings can list recent wiki commits and flag `needs_review` for follow-up.

Run `folio briefing build` to generate `briefings/daily/YYYY-MM-DD.md` or `briefings/weekly/YYYY-Www.md` (with archive at `briefings/_index.md`). **No local LLM is required**: builds automatically include sources with Host-Agent triage verdicts (`folio triage <id> --record <json>`), curated `digest.md` / `polished.md` artifacts, or local `skim` cards. Pass `--include-captured` to also include newly captured raw sources, `--force` to recompute, or `--rerender-only` to re-render the pinned local snapshot deterministically.

**Optional local cognitive operators** (for strict `local_only` / air-gapped batch processing when a local loopback model is configured):
- `folio skim <source_id> [--local] [--force] [--refresh] [--stale-model]` — concise structured card (`card.json` + `skim.md`)
- `folio translate <source_id> [--mode full|bilingual] [--local] [--force]` — standalone full or bilingual translation
- `folio polish <source_id> [--version <ver>] [--mode full|bilingual] [--force] [--human]` — per-segment evidence-anchored transcript polish (`polished.md` + `polish_validation.json`, preserving manual edits and regenerating only failed passages)
- `folio digest <source_id> [--depth deep|skim] [--local] [--backend auto|local|codex|claude|command] [--force]` — layered digest
- `folio triage <source_id> [source_id ...] [--version <ver>] [--force] [--record <json|->] [--model-id <id>] [--human]` — bounded relevance scoring via local model, or direct Host-Agent verdict persistence via `--record`

</details>

<details>
<summary><strong>Optional Local Model Runtime (for strict <code>local_only</code> automation)</strong></summary>

```bash
folio model detect --human
folio model setup --preset auto --human
folio model configure --slot chat --endpoint http://127.0.0.1:8000/v1 --model MODEL
folio model status --human
```

Detection is read-only unless `--apply` is supplied. Setup never downloads model weights; API keys are referenced by environment variable name with `--api-key-env`.

</details>

<details>
<summary><strong>CLI Command Reference, Automation &amp; Error Recovery</strong></summary>

All commands below auto-detect your active Vault (from current/parent Vault directory, `TRANSFOLIO_VAULT`, saved default `~/.config/transfolio/config.json`, or `./vault`). Only pass `--vault <path>` when targeting a different Vault.

#### Common Workflow Commands

```bash
# Discover & filter high-quality topic papers (stateless, zero API keys)
folio discover "JEPA" --categories cs.CV,cs.LG,cs.AI,cs.RO --sort hybrid --exclude ultrasound,equities,plasma,sketch --human
folio discover "JEPA" --sort citations --since 2023 --min-citations 200 --human

# Capture, import, record Host-Agent triage & validate manuscripts
folio capture https://arxiv.org/abs/2301.08243
folio capture 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
folio capture 'https://www.xiaoyuzhoufm.com/episode/EPISODE_ID' --asr qwen3-asr # Replace EPISODE_ID
folio capture /path/to/local-paper.pdf
folio import /path/to/local-paper.pdf --kind paper
folio triage "$SOURCE_ID" --record verdict.json --human
folio briefing build --include-captured --human
folio sources --human
folio validate-digest "$SOURCE_ID" "$DIGEST_PATH" --version "$SOURCE_VERSION"
folio validate-translation "$SOURCE_ID" "library/$SOURCE_ID/$SOURCE_VERSION/translation.md" --version "$SOURCE_VERSION"

# Prepare, seal, review, publish & Dreaming
folio prepare local-inference --source "$PAPER_ID" --source "$PODCAST_ID" --title "Local Inference"
folio seal "$RUN_ID" library/draft.md --summary library/changes.md --model-id "$MODEL_ID"
folio review "$PROPOSAL_ID" --human
folio amend "$PROPOSAL_ID" --revision 1 library/revised.md --summary library/changes.md
folio publish "$PROPOSAL_ID" --revision 2 --seal "$REVISION_2_SEAL"
folio prepare local-inference --dream --source "$CHALLENGE_ID"
folio dream scan --human
folio dream run --dry-run --human

# Read-only queries, lint & recovery
folio status --human
folio topics --human
folio search "quantization batch" --limit 5 --human
folio show local-inference --human
folio lint
folio revert "$PUBLISHED_COMMIT" --reason "Revert to pre-revision conclusion"
folio recover
```

`folio lint` checks committed pages for link and freshness issues, relative dates, page bloat, and index size (200-line / 25 KB hot-index budget). It returns diagnostics with repair hints and leaves the Vault untouched. MCP clients can use `wiki_lint` with the `reader` or `full` profile and `folio lint` with `bridge`.

`folio validate-digest` and the full MCP profile's `wiki_validate_digest` read `depth` from the digest's YAML frontmatter and default to `deep`. Use `--depth skim` on the CLI or `"depth": "skim"` in MCP arguments to check frontmatter, evidence link, summary, and navigation. Use `deep` for full source-specific checks.

For a complete translation of pinned evidence, draft `translation.md` next to the digest. Use `translation_mode: full` for target-language prose or `translation_mode: bilingual` for paired originals and translations. `folio validate-translation` reads the mode from frontmatter, with optional `--mode full` or `--mode bilingual`. The full MCP profile offers `wiki_validate_translation`, and `bridge` and `reader` can use the CLI fallback. The validator writes `translation_validation.json` alongside the translation. See the [digest skill](skills/digest/SKILL.md#write-and-validate-a-standalone-translation) for formatting and repair guidance.

Digests use standard relative Markdown links by default. To prefer Obsidian links, set `"link_style": "obsidian_wikilink"` in the Vault's `.knowledge-wiki/config.json`. Validation accepts both formats. An optional `.knowledge-wiki/glossary.json` can supply spelling corrections and terms to preserve during translation, for example `{"terms": {"Black well": "Blackwell"}, "whitelist": ["Blackwell"]}`.

In the unreleased source checkout, automated deep digests sent to external runners leave the Vault glossary on your machine. Each attempt runs in its own temporary workspace. TransFolio filters text fields that reference local files and blocks external execution if the evidence to be sent still contains such references. Validation retries use the same restricted inputs for the selected source version. On 0.1.4, keep deep reading local when the glossary contains private terms.

In the unreleased source checkout, `folio digest <source-id> --backend auto` uses a local model for `local_only` sources. Skim, translation, and deep reading of private sources require a loopback endpoint, as does explicit `--local` or `--backend local` processing. If the local model is unavailable, use `folio evidence <source-id>` to read the original or `folio model detect --apply` to configure a local model. These operations have no cloud fallback.

In the unreleased source checkout, synthesis, Dreaming, and Q&A limit model requests to the relevant topic context and necessary source versions, fields, or excerpts. TransFolio checks the full request before sending it. Any included local-only material limits the entire request to a loopback model, including when it comes from an older bound version or topic history. If a local model is unavailable, you can still inspect the evidence locally.

#### Approve Local Wiki Writes (Unreleased Source Checkout)

New Vaults and Vaults without an autonomy setting use `supervised`. Existing mode settings are preserved. `folio seal`, `folio amend`, `folio synthesize`, and `folio dream run` leave verified proposals pending by default. In `autonomous` mode, pass `--publish` or use the Web publish option to authorize that run to write to the local `wiki/` and Git. `synthesize` and `dream run` still accept `--no-publish` to keep proposals pending.

Capture and import save source material. Model execution uses the selected backend and external inference may incur charges. A local Wiki commit and sharing on the internet each require separate authorization. A pending proposal waits for approval in the review queue. A result marked `needs_review` with a commit has already been written and needs follow-up. Review the version to restore and approve the proposal from `folio revert` to record a reversing commit.

#### Preview and Run Dreaming (Unreleased Source Checkout)

`folio dream scan` and `folio dream run --dry-run` preview rule candidates without model calls or Vault writes. Add `--ai-router` for a read-only semantic preview. The router compares metadata for up to 40 published topics and 30 recent sources, including titles, tags, summaries, and source bindings. Set `--backend` to `auto`, `pi`, `api`, or `local`. External inference may incur charges.

A live `folio dream run` follows the saved semantic routing setting, enabled by default. Set it with `folio dream config --ai-router` or `folio dream config --no-ai-router`, or override it for one run. With `--no-ai-router`, Dreaming uses rule candidates and may still call a model to synthesize them. To refresh today's briefing after a successful Wiki write, separately pass `--build-briefing` or select the dedicated Web checkbox for that run.

`folio dream run --force` skips the daily topic cap and topic cooldowns. It still respects the per-run cap, the enabled setting, privacy rules, and Vault write and concurrency checks. In the Web UI, both the ordinary run and a single-topic run respect the configured budgets and cooldowns. Live Dreaming rechecks execution limits just before each model request, including protocol fallbacks and retries.

#### Follow Company Investor Relations Feeds

From your configured Vault, subscribe to a public company RSS/Atom feed and browse its latest items. NVIDIA Newsroom is one example.

```bash
IR_FEED='https://nvidianews.nvidia.com/cats/press_release.xml'
folio feed add "$IR_FEED"
folio episodes "$IR_FEED"
```

Pick an item from `data.items`. For an item with `episode_hint`, pass the returned hint to `folio capture "$IR_FEED" --episode "<episode-hint>"`. For a release or filing with a direct `url`, use `folio capture "<item-url>"`.

When available, `earnings_context` in the preview and capture result includes details such as the company, ticker, fiscal period, event type, and publication date. Captured sources keep that context in `metadata.json`.

Use `data.subscription.sub_id` from `feed add` with `folio feed check "<sub-id>"` to review new items. Add `--mark-seen` after reviewing them to record the batch as seen.

For same-title RSS episodes, use the entry's full `guid` from `feed check` as `--episode "<guid>"` with its feed URL. This also lets you manually capture an episode an older sync marked seen without saving.

#### Automated Feed Sync & Scheduling

Use a Bilibili space URL to subscribe to public uploads. Set a public RSS mirror with `--rss-fallback`. During sync, when native discovery returns a platform restriction, that subscription pauses native requests for 30 minutes and can read the configured RSS mirror. The default auto-capture duration threshold is 300 seconds.

For Apple Podcasts, `--region CC` sets the fallback storefront. Lookup tries the country in the URL, the configured region, then `us` when a result is empty. After resolving the show, sync reads its public RSS feed directly — and automatically falls back to the Apple iTunes episode directory if the publisher RSS host blocks requests (e.g. HTTP 403). Both options can be changed with `folio feed policy <sub-id>`.

```bash
folio feed add "https://space.bilibili.com/<mid>" --rss-fallback "$PUBLIC_RSS_URL"
folio feed add "$APPLE_PODCAST_URL" --region jp
```

Set the same `--show-group ID` on a YouTube or Bilibili channel and its podcast with `folio feed add` or `folio feed policy`. Same-name suggestions leave the association up to you. Sync reuses an existing capture and can use the matching podcast RSS if video captions are unavailable.

In `skim` and `digest` modes, research topics screen complete arXiv Atom abstracts with the local model before fetching selected papers in full. Use `capture` for direct evidence capture.

Save Markdown or HTML exports in `notes/clippings/`. An unscoped `folio feed sync` also imports new clippings as local-only evidence. `folio feed sync --clippings-only` imports them offline and leaves the original files in place. Identical bytes are imported once, including across renames. Add `--dry-run` to preview the import without writing to the Vault.

`notify` records discoveries, `capture` saves evidence, and `skim` adds loopback-only triage and validated skims. `digest` adds deep reading for `recommend_deep` sources when the global switch is enabled, the subscription is in `digest` mode, and the run includes `--with-digest`. Local-only evidence stays on loopback. Formal `wiki/` publication requires review.

In the unreleased source checkout, `folio feed sync --dream --dry-run` can check subscriptions over the network. It previews Dreaming with rules and makes no model calls or Vault writes. A live sync with `--dream` can send topic content and evidence to a model to synthesize rule candidates. The `--dream-ai-router` option requires `--dream` on a subscription sync and also sends topic and source metadata to the backend selected by `--dream-backend`. This extra inference can incur charges even on a dry run.

CLI sync collects direct evidence before batching ASR, then batches triage and skim. Pending work survives feed rotation and local model downtime. Runs respect the 15 GB disk guard, ASR minutes, and the local task limit in `runtime.max_local_llm_tasks_per_run` (default 30). The CLI keeps 14 days of run history in `sync-state.json`. `folio doctor` reports repeated failures and stale subscriptions.

Use `--build-briefing` to update the daily issue and due weekly issues in local time. It uses saved evidence and metadata, runs without inference, and can finish after the window closes. Set `briefing.weekly_day` to a weekday name (default `sunday`). Existing `inbox/feed-updates.md` remains readable, and MCP sync continues to write its legacy report.

Auto-digest runs in a temporary workspace containing the captured source version. For custom command backends, the working directory and `{vault}` refer to that workspace. Only the validated digest and its report are copied back to `library/`, with one repair attempt available.

```bash
# Zero-token overnight capture & local ASR (macOS launchd)
folio feed policy "$SUB_ID" --mode skim --auto-since 2026-01-01
folio feed sync "$SUB_ID" --dry-run --build-briefing --window 00:00-06:00 --include-backfill --ac-only --asr qwen3-asr
folio feed schedule install --at 00:30 --window 00:00-06:00 --include-backfill --ac-only --prevent-sleep --asr qwen3-asr
folio feed schedule status
folio feed schedule uninstall

# Linux / WSL: read-only systemd user unit or crontab generator (writes zero host files)
folio feed schedule print-config systemd --at 00:30 --window 00:00-06:00 --include-backfill --human
folio feed schedule print-config cron --every 6h --human

# Optional cost-gated auto-digest (enable / disable globally)
folio feed digest-config --enable --max-per-run 2 --max-per-day 5 --max-source-chars 60000
folio feed digest-config --disable
```

#### CLI Quick Reference

Existing Vaults without a saved preference use the system language. Run `folio --vault ./vault config --preferred-language zh-CN` to save a preference.

| Command | Arguments / Role |
| --- | --- |
| `--version` / `-V` | Print installed `folio` CLI version |
| `init` | `[vault] [--attachments <dir>] [--preferred-language <lang>] [--autonomy autonomous\|supervised]` (defaults to `./vault`, system language, and `supervised` in the unreleased checkout) |
| `setup` | `[--yes] [--uninstall] [--preferred-language <lang>]` — 6-step interactive wizard (backtracking, Agent skills + MCP, Vault init & default persistence, language, optional ASR) |
| `config` | `[--preferred-language <lang>] [--autonomy autonomous\|supervised]` reads or updates Vault preferences |
| `doctor` | `[--bin-dir <dir>] [--human]` — offline, read-only environment & active Vault ASR check |
| `update` | `[--check] [--remote <name>] [--branch <name>] [--skip-deps\|--sync-deps] [--bin-dir <dir>] [--human]` — check for or apply safe TransFolio updates |
| `discover` | `<query> [--sort hybrid\|citations\|recent\|relevance] [--categories ...] [--since YYYY] [--min-citations N] [--venue-only] [--with-code] [--exclude ...] [--include-flagged] [--limit N] [--human]` — read-only high-quality topic paper discovery & filtering |
| `capture` | `<url-or-pdf> [--asr <auto\|none\|qwen3-asr\|whisper>] [--asr-endpoint <url>] [--lang <tag>] [--download-media] [--episode <hint>]` |
| `import` | `<path> --kind <paper\|transcript\|article> [--title <title>] [--source-id <id>] [--url <url>] [--lang <tag>] [--public-safe\|--local-only]` |
| `sources` / `evidence` | List registered sources / read line-numbered `evidence.md` window (`--start-line`, `--max-lines`) |
| `episodes` | `<url> [--limit <n>] [--include-shorts]` — list recent channel, playlist, podcast, or company IR feed items (YouTube Shorts & `<= 3 min` clips filtered out by default) with capture status and earnings context |
| `triage` | `<source-id>... [--record <json\|->] [--model-id <id>] [--version <ver>] [--force] [--human]` — persist Host-Agent triage scores (no local LLM) or run local-model scoring |
| `briefing` | `[show\|build] [--period daily\|weekly] [--date YYYY-MM-DD] [--week YYYY-Www] [--auto-build] [--show-skipped] [--include-captured] [--force\|--rerender-only] [--human]` |
| `feed` | `add` / `policy` / `sync [--dry-run] [--dream [--dream-ai-router] [--dream-backend <backend>]] [--with-digest] [--build-briefing]` / `digest-config` / `schedule {install,status,uninstall,print-config <systemd\|cron>}` / `list` / `check` / `remove` |
| `asr` | `setup` / `configure` / `start` / `restart` / `status` / `watch` / `logs` / `stop` / `disable` |
| `validate-digest` | `<source-id> <digest.md> [--version <version>] [--depth skim\|deep]` |
| `validate-translation` | `<source-id> <translation.md> [--version <version>] [--mode full\|bilingual]` |
| `skim` / `translate` / `digest` / `polish` | Optional local-first processing operators (`--mode`, `--depth`, `--force`, `--human`, and `--local` for skim, translation, and digest) |
| `model` | `detect` / `setup` / `configure [--provider openai_compatible\|anthropic\|gemini]` / `status` — local oMLX/Ollama + cloud LLM slot configuration |
| `dream` | `scan [--ai-router]` / `run [--dry-run] [--ai-router\|--no-ai-router] [--publish\|--no-publish] [--build-briefing]` / `config` |
| `synthesize` | `<topic> --source <id>... --title <title> [--backend auto\|pi\|api\|local] [--publish\|--no-publish]` — draft and verify a topic page |
| `prepare` | `<topic> [--title <title>] [--source <id>]... [--dream [--remove-source <id>]...]` |
| `seal` / `amend` | Seal a candidate (`<run-id> <candidate.md> --summary <summary.md> [--publish]`) or revise a pending proposal. In `autonomous` mode, `--publish` authorizes a local commit for that invocation after quote verification. |
| `review` / `proposals` | Inspect sealed `review_card` (`--human`) / list proposals (`--status pending\|published\|rejected\|superseded\|all`) |
| `publish` / `reject` / `revert` | Approve (`--revision <n> --seal <sha256>`), reject, or prepare a revert proposal |
| `recover` | Reconcile an interrupted publish transaction |
| `status` / `topics` / `search` / `show` / `lint` | Strictly read-only Vault overview, published knowledge queries, and health audit |
| `mcp` | Run local stdio MCP server; `--profile bridge\|reader\|full`, `--print-config <client>`, `--uvx` |
| `demo` | `[path] [--force] [--human]` — create a synthetic demo Vault |
| `agent` | `[--tool auto\|codex\|claude] [--mcp-profile bridge\|reader\|full] [--dry-run] [-- <args>...]` |

#### Common Error Codes & Recovery

| Error Code | Recovery |
| --- | --- |
| `VAULT_NOT_INITIALIZED` | Run inside your Vault folder, set `TRANSFOLIO_VAULT`, pass `--vault <path>`, or ask your Agent to initialize the Vault. |
| `UNSUPPORTED_VAULT_VERSION` | This Vault uses a newer on-disk format than your installed CLI supports; run `folio update` (or upgrade `transfolio`) before retrying. |
| `GIT_AUTHOR_MISSING` | Ask your Agent to configure the Vault author identity (or re-run `./install.sh` to set it automatically). |
| `ADAPTER_UNSUPPORTED` / `FETCH_FAILED` | Check `stage`, `failure_category`, and `repair_hints`, verify the URL, or fall back to `folio import`. |
| `ASR_UNAVAILABLE` / `ASR_FAILED` | Start local ASR (`folio asr start`) or import an existing transcript with the same `--source-id`. |
| `MODEL_UNAVAILABLE` / `MODEL_FAILED` | Check the configured endpoint and model; run `folio model detect --human` and configure a reachable model slot. |
| `PRIVACY_BLOCKED` | Keep local-only sources on a loopback model endpoint; use `--promote-topic-local-only` before adding one to a published public topic. |
| `RESOURCE_GUARD_BLOCKED` | Free disk space or reduce the oMLX cache before local multimodal work. |
| `MISSING_SEGMENT` / `BROKEN_LINK` / `OVER_COMPRESSED` / `UNTRANSLATED_DIGEST` | Fix the flagged sections using `repair_hints` in `validation.json` or `translation_validation.json`. Rerun `validate-digest` or `validate-translation` for the corresponding manuscript. |
| `QUOTE_NOT_FOUND` | Check `repair_hints.closest_lines` for exact source wording; revise or drop unsupported claims. |
| `STALE_BASELINE` / `SEAL_MISMATCH` | Re-run `prepare` on the latest baseline, re-seal, and approve the new revision. |
| `LOCK_TIMEOUT` | Wait for concurrent Vault writes to finish and retry. |
| `GIT_DIRTY_CONFLICT` | Run `folio recover` (or ask your Agent to inspect and restore accidental direct edits under `wiki/`). |

</details>

<details>
<summary><strong>For Contributors: Offline Tests &amp; Benchmark v1</strong></summary>

Run the deterministic offline test suite (**547** unit tests, zero external API calls) and all **6 tasks** in the immutable Benchmark v1.

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

[Benchmark v1](benchmarks/v1/manifest.json) verifies SHA-256 integrity of five public-safe synthetic fixtures and evaluates six deterministic tasks (digest coverage, verbatim sealing & fabricated quote blocking, Dreaming boundary/drift/no-op checks, and read-only Q&A invariant; `revert` is verified in the offline unit test suite). To evaluate model submissions:

```bash
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode submissions \
  --submissions /path/to/model-outputs --model-id qwen3.5-9b-4bit --out /tmp/scorecard.json
```

See [tasks](benchmarks/v1/tasks/), [reference](benchmarks/v1/reference/), [CONTRIBUTING.md](./CONTRIBUTING.md), and the [acceptance runbook](docs/acceptance-runbook.md) for details.

</details>

## Honest Boundaries & Known Limitations

`seal` deterministically checks listed quotes against exact source text, versions, and line/timestamp anchors; human reviewers remain responsible for judging inference quality, scope, and unquoted omissions. Vault files and local ASR stay on your machine by default, while external cloud LLM hosts (such as Codex or Claude) or user-configured remote ASR endpoints receive the text or audio you explicitly route to them. The core uses POSIX `fcntl` file locks (including WSL on Windows); the built-in scheduler is macOS-first, while `feed sync` remains available cross-platform. Search over formal `wiki/` content is deterministic keyword & CJK-aware search rather than opaque vector embeddings. See the [Benchmark v1 report](docs/benchmark-v1-report.md), [adapter guide](docs/writing-an-adapter.md), and [demo recording guide](docs/demo-recording-guide.md).

---

## License

Released under the [Apache License 2.0](./LICENSE). The core trust engine (`seal` verbatim verification, `Dreaming` drift detection, `folio lint`, Git-atomic publish/revert, local MCP server, and Benchmark v1) will always remain open source.

---

*In memory of Chuan.*
