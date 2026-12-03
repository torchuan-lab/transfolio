---
name: capture
contract_version: "1.0"
description: Capture an arXiv paper, YouTube video, podcast (RSS / Apple Podcasts / Xiaoyuzhou), web article, or local PDF into a Knowledge Wiki Vault and prepare its evidence entry.
trigger: User pastes an arXiv URL, YouTube URL, podcast URL (RSS / Apple Podcasts / Xiaoyuzhou), web article URL, or local PDF/transcript path to ingest into the Vault.
---

# Skill: capture (v1.0)

## Role

Route user-provided URLs or local files into the Vault's content-addressed `sources/<source-id>/<version>/` directory using Knowledge Wiki's deterministic MCP tool or `folio` CLI, then hand off to the `digest` skill for writing the readable manuscript in `library/`.

## Execution Priority (Avoid Offline Sandbox Failures)

1. **Preferred — Local MCP Tool (`wiki_capture` / `wiki_import`)**:
   - If the `knowledge-wiki` MCP server tools (`wiki_capture`, `wiki_import`) are available in your tool list, **always call `wiki_capture` first** (passing `url` and explicit `vault` path).
   - Why: Coding Agents (Codex CLI, Claude Code, etc.) run shell commands in a network-disabled sandbox by default, whereas the user-registered local MCP server runs with host network access while keeping the shell sandbox locked down.

2. **Fallback — Deterministic CLI (`folio capture`)**:
   Always pass `--vault <vault-path>` unless running from the Vault root. Parse stdout as JSON.
   ```bash
   folio --vault "<vault>" capture "<url>"
   ```
   - Supported targets for `folio capture` / `wiki_capture`:
     - **arXiv papers**: `https://arxiv.org/abs/...`, `/pdf/...`, `/html/...`, or `arxiv:<id>`
     - **YouTube videos / video podcasts**: `youtube.com/watch?v=...`, `youtu.be/...`, `/live/...`, `/shorts/...` (prefers manual subtitles over auto-captions; supports `--asr qwen3-asr` when captions are absent)
     - **Podcasts**: public RSS/Atom feeds (plus HTML show pages with RSS auto-discovery), Apple Podcasts (`podcasts.apple.com/...`), and Xiaoyuzhou (`xiaoyuzhoufm.com/episode/...`)
     - **Web articles & direct web PDFs**: any public `http(s)://` blog post, technical doc, or `.pdf` link
     - **Local PDFs**: `/path/to/paper.pdf` or `file:///path/to/paper.pdf` (also supported via `folio import <file.pdf> --kind paper`)
   - If a podcast/video has no captions or publisher transcript:
     - When Vault ASR is already configured (`folio asr setup` or `folio asr configure`), `--asr auto` (default) uses it automatically.
     - Otherwise check `folio asr status` / MCP `wiki_asr_status` and clearly guide the user to either:
       1. Install & start a local preset once (`folio asr setup` for Qwen3-ASR or `folio asr setup --engine whisper`, then `folio asr start`),
       2. Connect any existing local/cloud OpenAI-compatible `/v1/audio/transcriptions` endpoint (`folio asr configure --endpoint <url> --model <name> [--api-key-env <ENV>]`), or
       3. Import an existing transcript via `folio import`.
   - When checking ASR progress or diagnosing slow podcast/video transcription, ALWAYS prefer MCP `wiki_asr_status` (it runs on the host outside sandbox loopback limits). Report the exact `live_status` (`stage`, `current_job` chunk progress, and `queued_jobs`) and `log_tail` to the user; do not guess whether the delay is ASR or network latency. Users can run `folio asr watch` in a separate terminal for live progress.
   - If the user wants raw PDF/audio saved in `attachments_dir`, pass `--download-media`.
   - When capturing a multi-episode RSS feed, pass `--episode "<title-or-guid>"` if the user specified an episode.

3. **Automatic Recovery on Sandbox Network Restriction**:
   - If shell `folio capture` returns `ok: false` with `error_code: "FETCH_FAILED"` and `repair_hints.network_restricted: true` (DNS or outbound network blocked inside the shell sandbox):
     - If your runtime supports requesting user approval for escalated/unsandboxed command execution (for example Codex `sandbox_permissions: "require_escalated"`), **immediately request approval to re-run `folio --vault "<vault>" capture "<url>"` with network access** instead of stopping on the first sandbox error.
     - Only if neither MCP nor approval escalation is available, report the error and show the user the one-time setup command (`folio setup` / `codex mcp add knowledge-wiki -- folio mcp`) or host terminal fallback command.

4. **Channel / Podcast Show / Research Topic Subscriptions (Mandatory Interactive Prompt)**:
   - **YouTube Channel / Playlist URLs** (`/@handle`, `/channel/UC...`, `/playlist?list=...`):
     - Use MCP `wiki_list_episodes` or CLI `folio --vault "<vault>" episodes "<url>"` (or if `folio capture` returns `stage: "select_episode"` with `recent_episodes`).
     - **Never blindly capture an entire channel.** Render a **Channel Discovery Card** with the latest **10 episodes** by default (show all if fewer than 10; never truncate to 5). Always use a Markdown table with exactly five columns: `编号 | 标题 | 发布日期 | 时长 | 采集状态`. Use `duration_display` for duration (`-` when unavailable). Map `capture_status` explicitly: `captured` → `已采集`, `partial` → `已缓存待转录`, `uncaptured` → `未采集`.
     - Numbering belongs only to episode selection: replies `1` or `1,3` always select those table episodes. In `👉 快捷操作`, never use numeric `1/2/3` labels. Use letter commands for non-episode actions: `S` subscribe and track this channel/show (show only when not already subscribed); `A` check/configure local ASR transcription (show when publisher subtitles are unavailable); `M` mark this subscription update batch as read (show only for `feed check`).
     - Ask which episode number(s) to capture and digest now, and explicitly ask whether to subscribe when `ask_subscribe: true`.
   - **Podcast RSS / Apple Podcasts Show URLs**:
     - If the user wants to pick from recent episodes first, use `folio episodes "<url>"`.
     - Whenever `folio capture` or `folio episodes` returns `feed_discovery.ask_subscribe: true` (or `ask_subscribe: true`), **explicitly ask the user whether they want to subscribe and track this podcast show** via `folio feed add` / `wiki_feed_add`.
   - **Research Topic Subscriptions**:
     - When the user asks to track a research topic (e.g. `"帮我订阅/跟踪 agent distillation 最新论文"`), run `folio --vault "<vault>" feed add --topic "<query>" [--categories cs.AI,cs.CL] [--link-topic <topic-id>]` (or MCP `wiki_feed_add`), then present the preview card of recent matching papers so the user can choose which ones to capture.
   - **Automated Subscription Sync**:
     - `notify`（默认）只生成发现卡；`capture` 自动采集并在后台使用本地 ASR；`digest` 支持三重锁门控的无头自动精读（需同时满足：全局 `folio feed digest-config --enable`、订阅 `mode=digest`、以及同步/定时命令显式传 `--with-digest`；全局默认 `enabled=false`，且只生成本地可审查整理稿，绝不自动发布到正式 `wiki/`）。
     - 用户要求自动采集/转录频道或播客的后续更新时，调用 MCP `wiki_feed_policy`（或 CLI `folio feed policy <sub_id> --mode capture`），并告知可运行 `folio feed sync`；macOS 可安装 `folio feed schedule install --every 6h`（或 `--at 07:00`），launchd 会在睡眠后补跑；Linux/Windows 提供跨平台 sync，调度适配器暂为设计接口。
   - **Checking Updates**:
     - When the user asks `"看看订阅有没有更新"` / `"检查最新视频和论文"`, run `folio --vault "<vault>" feed check` (or MCP `wiki_feed_check`), display a clean card of **new uncaptured items** per subscription, and let the user pick numbers to capture (only pass `--mark-seen` once reviewed).

   - **Discovery Card Example**:
     ```markdown
     ### 节目名称｜最近节目

     | 编号 | 标题 | 发布日期 | 时长 | 采集状态 |
     |---:|---|---|---|---|
     | 1 | 示例节目 A | 2026-12-01 | 68 分钟 | 已采集 |
     | 2 | 示例节目 B | 2026-11-28 | - | 已缓存待转录 |
     | 3 | 示例节目 C | 2026-11-25 | 42 分钟 | 未采集 |

     👉 快捷操作：回复期数编号采集（如 `1` 或 `1,3`）；`S` 订阅并持续跟踪（仅未订阅时显示）；`A` 检查/配置本地 ASR（无发布方字幕时显示）；`M` 标记本批订阅更新为已读（仅 feed check 时显示）。
     ```

5. **Manual Import Fallback (when a platform fails or returns `ADAPTER_UNSUPPORTED` / `ASR_UNAVAILABLE`)**:
   Use MCP `wiki_import` or CLI:
   ```bash
   folio --vault "<vault>" import "<local-file>" --kind <paper|transcript|article> [--source-id <id>]
   ```

## Rules

- Never fabricate transcripts, metadata, or paper text when capture fails.
- Report the exact `stage`, `error_code`, `partial_artifacts`, and `repair_hints` returned by the tool/CLI when capture still cannot proceed.
- On success (`ok: true`), return `evidence_path`, `source_id`, `version`, `reused`, and proceed to the `digest` skill to write `suggested_digest_path`.
- **Always end with Recommended Next Actions**: After listing channel/podcast episodes, subscribing, checking feeds, or completing capture without digest, always close with a concise 2–3 item `👉 推荐下一步` numbered menu tailored to the current state (e.g. picking episode numbers to capture, subscribing if `ask_subscribe: true`, marking checked items seen, or proceeding to digest/ingest) so the user never hits a dead end.
# 夜间空闲自动回补与自动精读

可将定时同步限制在夜间并启用回补、电源和防睡眠守卫：

```bash
folio feed sync --window 00:00-06:00 --include-backfill --ac-only --prevent-sleep
```

自动精读使用三重锁：订阅必须为 `mode=digest`、单次同步必须传 `--with-digest`，并且全局 `wiki_feed_digest_config` 必须显式启用（默认 `enabled=false`）。全局配置还限制每日和每次运行的数量；未启用时不会调用任何模型 runner。`wiki_feed_schedule` MCP 工具可查看或管理系统计划任务。安装/卸载系统计划任务或启用可能产生费用的自动精读前，务必先向用户确认。
