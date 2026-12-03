# TransFolio

[English](./README.md) | 中文

[![CI](https://github.com/tonylt/transfolio/actions/workflows/ci.yml/badge.svg)](https://github.com/tonylt/transfolio/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Website](https://img.shields.io/badge/Website-transfolio-blue)](https://tonylt.github.io/transfolio/)

> 本地优先、可核查引文的个人研究知识库（Obsidian Vault + 确定性引文封存 + Dreaming 证据演化 + Git 原子事务）。

TransFolio 将 arXiv 论文、YouTube 视频、播客、网页文章与本地 PDF 保存为内容寻址、可精确定位行号与时间戳的原始证据，在 Obsidian 中提供整理稿与审查笔记，并通过 Git 事务记录用户批准发布的主题页及其证据关系。

---

## 核心特性

### TransFolio 有何不同

| 能力 | TransFolio | 云端 AI 笔记（如 NotebookLM） | 向量数据库 RAG | Obsidian AI 插件 |
|---|---|---|---|---|
| 本地优先 / 文件即系统 | Vault 中的 Markdown、JSON 与 Git | 托管工作区 | 取决于部署方式 | 通常在 Vault 本地 |
| 确定性逐字引文门禁（`seal`） | 审阅前精确核验摘录 | 基于来源回答，无本地发布门禁 | 相似度检索 | 取决于插件 |
| 证据漂移检测（`Dreaming`） | 可审计的漂移提案 | 取决于平台刷新来源 | 取决于重新索引 | 取决于插件 |
| 人工门控 Git 发布与撤回 | 显式审批、原子 Git 历史 | 平台工作流 | 取决于应用 | 取决于插件 |
| Agent 易用性（`CLI + Skills` + 精简分层 MCP） | CLI、Skills、分层 MCP | Web 工作区 | 需自行集成 | 取决于插件 |

- **文件即系统、100% 本地隐私**：所有原始证据、整理稿、待审提案与正式主题页均为本地可读 Markdown / JSON，直接由 Obsidian 打开并由 Git 托管版本历史，无云端锁定。
- **确定性引文封存（`seal`）**：每条关键结论必须绑定具体来源版本与逐字摘录，由纯 Python 标准库引擎确定性核验并回填精确行号/时间戳；虚构或篡改的引文会触发 `QUOTE_NOT_FOUND` 被直接拦截。
- **活的知识演化（`Dreaming`）**：加入挑战性新资料或原文变动时，`prepare --dream` 自动检出移行（`ANCHOR_SHIFTED`）、摘录消失（`QUOTE_MISSING`）与来源移除（`SOURCE_REMOVED`），生成带新旧证据对照的修订提案。
- **人工审批、原子发布与可撤回**：待审稿隔离在 `reviews/`；签发后原子写入 `wiki/` 与 Git；支持 `revert` 撤回误判并完整保留历史；新会话只读问答严格不改动 Vault 与 Git HEAD。
- **开箱即用的本地 MCP 与托管 ASR**：内置零依赖 stdio MCP 服务（让 Codex / Claude Code 在离线沙盒中也能安全采集与检索）；支持 Apple Silicon 本地托管 **Qwen3-ASR (mlx-audio)** / **Whisper** 或任意 OpenAI 兼容 `/v1/audio/transcriptions` 接口。

---

## 交互式一键安装（推荐）

需要 Python 3.11+、Git，以及支持 `fcntl` 文件锁的 macOS、Linux 或 WSL 环境。**不依赖任何预装的宿主机外部工具（无需 Homebrew / Poppler / Node / 外部网页抓取 CLI）**：核心引擎与离线基准为纯 Python 标准库，PDF / 网页正文 / YouTube 音频所需的 3 个 Python 库（`pypdf`、`trafilatura`、`yt-dlp`）全部声明在 `pyproject.toml`，由 `./install.sh` 自动安装进项目内隔离的 `.venv/`。

直接运行交互式安装向导，可自动完成环境体检、安装全局 `wiki` 命令到 `~/.local/bin/wiki`（通过 `pip install -e .` 同时提供 `transfolio` 与 `wiki` 两个入口）、按需软链 Agent Skills（`capture` / `digest` / `llm-wiki`，不覆盖已有同名技能）、自动为已检测到的 Codex / Claude Code 注册本地 MCP 采集服务，并初始化个人研究 Vault：

```bash
./install.sh
```

无需克隆仓库时，可用 `uvx` 临时运行，或用 `pipx` 安装持久 CLI：

```bash
uvx transfolio demo
uvx transfolio mcp --profile reader
pipx install transfolio
```

从源码检出目录运行 `./install.sh`，可选配置本地 ASR 并创建 Agent Skills 软链。常用参数：
- `./install.sh --yes`：非交互一键按默认配置安装、注册 MCP 服务并自动新建/初始化当前目录下的 `./vault`（附件目录 `./attachments`）；
- `./install.sh --uninstall`：无损卸载本工具创建的 `wiki` 命令、Skill 软链接与 MCP 服务注册（**绝不删除任何 Vault 或笔记**）；
- `wiki doctor`：只读体检 Python、Git、Obsidian、本地 ASR、已安装 Skill 与 MCP 服务注册状态；
- `wiki agent [--tool auto|codex|claude]`：一键启动 Codex 或 Claude Code，自动挂载本地 `wiki mcp` 与当前 `./vault`（无需全局配置、无需手敲 `-c` 参数）；
- `wiki status` / `wiki proposals`：只读查看当前 Vault 的来源、正式主题与待审提案列表；
- `wiki mcp`：以零依赖标准库运行本地 stdio MCP 服务（暴露 `wiki_capture`、`wiki_import`、`wiki_read_evidence`、`wiki_validate_digest`、`wiki_sources`、`wiki_topics`、`wiki_search`、`wiki_show`、`wiki_prepare`、`wiki_review`、`wiki_proposals`、`wiki_status`、`wiki_recover` 等工具）。

### 30 秒演示

```bash
wiki demo
wiki --vault ./transfolio-demo-vault topics
wiki --vault ./transfolio-demo-vault show local-inference
```

### 看看虚构引文如何被拦截

```bash
python3 scripts/run_demo_walkthrough.py --fast
```

演示会故意把来源中的 `98.4 percent` 改为 `99.9 percent`；封存返回 `ok: false`、`error_code: "QUOTE_NOT_FOUND"`，并提供可操作的 `repair_hints.closest_lines`。

演示会创建合成的安全样例证据、发布一个主题、验证播客摘要，并留下待人工审阅的 Dreaming 提案。主要工作流是 CLI + 内置 Skills；MCP 是精简的分层桥接（`bridge`、`reader`、`full`），并提供只读 Resources 与 Prompts。Vault 路径优先级：`--vault` > `TRANSFOLIO_VAULT` > `KW_VAULT` > 当前 Vault 根目录 > `./vault`。

<details>
<summary>可直接复制的 MCP 客户端配置（5 个客户端 + Token 占用）</summary>

实测工具配置大小：`bridge` 6 个工具约 1,317 tokens，`reader` 7 个工具约 1,109 tokens，`full` 24 个工具约 3,953 tokens。

**Claude Desktop / Cursor / Windsurf / Claude Code（JSON，`reader` 配置）：**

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

**Codex CLI（`~/.codex/config.toml`，`bridge` 配置）：**

```toml
[mcp_servers.transfolio]
command = "uvx"
args = ["transfolio", "mcp", "--profile", "bridge"]
```

</details>

用以下命令生成可粘贴的客户端配置，将客户端替换为 `claude-desktop`、`cursor`、`windsurf`、`codex` 或 `claude-code`；`--uvx` 使用发布包命令。TransFolio 也通过 `server.json` 提供 Official MCP Registry 清单，名称为 `io.github.tonylt/transfolio`：

```bash
wiki mcp --print-config claude-desktop --uvx
wiki mcp --print-config cursor --uvx
wiki mcp --print-config windsurf --uvx
wiki mcp --print-config codex --uvx
wiki mcp --print-config claude-code --uvx
```

装完后在项目目录中直接运行即可自动识别 `./vault`（解析优先级：`--vault` > `TRANSFOLIO_VAULT` > `KW_VAULT` > 当前目录若为 Vault 根 > `./vault`）：

```bash
wiki init           # 默认初始化 ./vault（不存在时自动新建）
wiki topics         # 自动识别 ./vault
```

## 手动独立运行（无需安装）

如果不想安装全局命令，也可在目录中临时运行：

```bash
export KW_ROOT="$(pwd -P)"
export PYTHONPATH="$KW_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
wiki() { python3 -m knowledge_wiki "$@"; }
wiki --help
```

也可直接使用 `python3 -m knowledge_wiki`。CLI 在 Git 中记录作者身份。以下示例为新 Vault 单独配置作者，将路径和身份换成实际值。

```bash
export KW_VAULT="$HOME/research-wiki"
mkdir -p "$KW_VAULT"
git -C "$KW_VAULT" init -b main
git -C "$KW_VAULT" config user.name "Your Name"
git -C "$KW_VAULT" config user.email "you@example.com"
wiki init "$KW_VAULT"
```

`init` 接受空目录或仅包含 `.git/` 的目录。用 `--attachments /path/to/media` 可指定原始 PDF、音频存放位置，默认位于 Vault 的同级目录 `<vault-name>-attachments`。在 Obsidian 选择「打开文件夹作为仓库」，指定 `obsidian_open_path`，从 `wiki/_index.md` 浏览正式主题。

| Vault 路径 | 内容 |
| --- | --- |
| `sources/<source-id>/<version>/evidence.md` | 按内容版本保存的原始证据，播客证据附时间戳和段落编号 |
| `library/<source-id>/<version>/digest.md` | 整理稿及同目录的 `validation.json` |
| `reviews/<proposal-id>/<revision>/review.md` | 审查笔记、差异、逐字引文和签发命令 |
| `wiki/`、`.knowledge-wiki/topics/` | Git 跟踪的正式主题、索引和证据关系 |
| `.knowledge-wiki/` 下的 `sources/`、`runs/`、`transactions/` | 本地来源登记、快照和恢复日志 |

迁移或备份时带上整个 Vault（含 `.git/` 和 `.knowledge-wiki/`）及附件目录。若更换附件位置，检查 `.knowledge-wiki/config.json` 中的绝对路径。

## 接入 Agent Skills

在 Codex、Claude Code、Pi 或 OpenCode 中打开能访问本目录和 Vault 的会话。可直接把以下技能文件的绝对路径放进任务提示，请 Agent 读取并遵循对应 `SKILL.md`。如果运行时的子进程无法识别 shell 函数 `wiki`，将 `$KW_ROOT/src` 的绝对路径加入其 `PYTHONPATH`，并令它使用 `python3 -m knowledge_wiki`。

| 技能 | 用途 |
| --- | --- |
| [capture](skills/capture/SKILL.md) | 路由论文与播客，或导入本地证据 |
| [digest](skills/digest/SKILL.md) | 依据原文撰写整理稿，并运行覆盖率与链接校验 |
| [llm-wiki](skills/llm-wiki/SKILL.md) | 主题入库、审查、Dreaming、撤回和只读问答 |

可给 Agent 一条这样的指令，替换成自己的目录和资料：

> 读取三个 SKILL.md，使用指定的 Vault。采集链接后写入并校验整理稿。为所选主题生成带逐字引文的候选页和变更摘要，封存后给我 Obsidian 审查入口、修订号和 seal。等我批准该修订后再签发。

## 采集、整理与入库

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

支持的采集适配器（按路由优先级）：
- **arXiv 论文**：自动解析 Atom API / 官方 `/abs/` 元数据与 `/html/` 全文；
- **YouTube 视频与频道**：单条视频自动识别 `watch` / `youtu.be` / `live` / `shorts` 并优先拉取人工字幕；传入频道或播放列表（`/@handle`、`/channel/UC...`、`/playlist?list=...`）时不会误采为网页，而是列出最新视频供交互选集，并主动询问是否订阅持续跟踪；
- **播客与订阅追更**：支持公开 RSS/Atom（含主页 `<link rel="alternate">` 自动发现 RSS）、Apple Podcasts 与 **小宇宙（Xiaoyuzhou FM）**单集/节目主页；优先使用发布者转录，缺少转录时支持通过 `wiki asr` 一键托管本地 **Qwen3-ASR（mlx-audio）** / **Whisper（mlx-whisper / faster-whisper）**（独立 `.venv-asr/` 隔离）或接入任意 OpenAI 兼容 `/v1/audio/transcriptions` 接口；支持 `wiki episodes` 与 `wiki feed add/list/check/remove/policy/sync/digest-config/schedule` 统一追踪 **YouTube 频道、播客节目与 arXiv 研究主题**，提供跨平台订阅同步、夜间回补窗口与电源/防睡眠守卫（`--window 00:00-06:00 --include-backfill --ac-only --prevent-sleep`）、三重锁门控的无头自动精读（`wiki feed digest-config`，默认关闭）及 macOS `launchd` 定时调度；
- **本地 PDF**：支持 `wiki capture /path/to/file.pdf` 与 `wiki import /path/to/file.pdf --kind paper`，按 `## Page N` 分页输出可精确引用行号的 Markdown（通过项目内托管的 `pypdf` 解析，无 `.venv` 时回退标准库基础解析）；
- **普通网页文章与直链 PDF**：支持任意公开 `http(s)://` 网页文章（通过项目内托管的 `trafilatura` 提取 Markdown 正文，无 `.venv` 时回退纯标准库解析）与直链 `.pdf`；需要本地保存原始 PDF/音频时传入 `--download-media`。

### ASR 配置

ASR 有三种接入方式：

**方式 A：Apple Silicon 本机托管 Qwen3-ASR**。默认使用 `mlx-audio` 预设和 `mlx-community/Qwen3-ASR-1.7B-8bit` 模型，中英混合场景效果最佳；依赖安装在独立的 `.venv-asr/` 中，与项目环境隔离。

```bash
wiki asr setup --engine qwen3-asr
wiki asr start
```

**方式 B：本机托管 Whisper**。Apple Silicon 自动使用 `mlx-whisper` 和 `mlx-community/whisper-large-v3-turbo`；Linux / Intel 自动使用 `faster-whisper` 和 `large-v3-turbo`。

```bash
wiki asr setup --engine whisper
wiki asr start
```

**方式 C：接入 OpenAI 兼容接口**。可连接任意本地服务（如 vLLM、whisper.cpp、SenseVoice）或云端 `/v1/audio/transcriptions` 接口，无需安装本地 ASR。密钥只配置环境变量名，不会将明文密钥写入配置：

```bash
wiki asr configure --endpoint https://api.example.com/v1/audio/transcriptions --model whisper-1 --api-key-env OPENAI_API_KEY
```

常用管理命令：

```bash
wiki asr status
wiki asr watch                 # 实时状态仪表盘
wiki asr logs -f               # 实时跟踪服务日志
wiki asr restart
wiki asr stop
wiki asr disable
```

ASR 配置保存在 Vault 的 `.knowledge-wiki/config.json` 中。`wiki asr setup` 默认开启 `--auto-start`，采集时按需启动本机服务；可用 `--no-auto-start` 关闭，并可用 `--idle-timeout` 设置空闲释放时间（默认 900 秒，即 15 分钟；设为 `0` 可禁用）。长音频默认按 300 秒切片并拼接时间戳。切换托管服务的引擎或模型时会先优雅重启；停止操作会核验进程身份，避免 PID 复用时误杀其他服务。单次采集不需要转录时，传入 `--asr none`。

采集后从 JSON 取得 `source_id`、`version`、`evidence_path` 和 `suggested_digest_path`。把整理稿写到返回的 `suggested_digest_path`，其中 `DIGEST_PATH` 为该 Vault 相对路径。用 `[[sources/<source-id>/<version>/evidence|原始证据]]` 链回原文。转录整理稿按顺序覆盖所有非空段，保留说话人、数字、条件和时间戳或 `[SEG-0001]` 编号。看到 `valid: true` 后可在 Obsidian 打开整理稿和原文链接。

```bash
wiki --vault "$KW_VAULT" prepare local-inference --source "$PAPER_ID" --source "$PODCAST_ID" --title "本地推理"
wiki --vault "$KW_VAULT" seal "$RUN_ID" library/draft.md --summary library/changes.md --model-id "$MODEL_ID"
wiki --vault "$KW_VAULT" review "$PROPOSAL_ID" --revision 1
wiki --vault "$KW_VAULT" amend "$PROPOSAL_ID" --revision 1 library/revised.md --summary library/changes.md
wiki --vault "$KW_VAULT" review "$PROPOSAL_ID" --revision 2
wiki --vault "$KW_VAULT" publish "$PROPOSAL_ID" --revision 2 --seal "$REVISION_2_SEAL"
```

先把 `PAPER_ID` 和 `PODCAST_ID` 设为已登记来源 ID。用 `prepare` 返回的 `run_id` 和 `sources` 撰写 Vault 内的候选页、变更摘要，相对路径从 Vault 根目录解析。候选页需要 `title`、`summary` 和 `tags`。正文用 `[S1]` 表示引文，并在 `## 来源与引文` 或 `## Sources` 中定义它。

```markdown
---
title: 本地推理
summary: 量化实验结果及适用条件
tags: [quantization]
---

论文在指定批大小下报告了准确率结果 [S1]。

## 来源与引文

- [S1] `source-id` (`version`): "Exact excerpt from the bound evidence."
```

引用内容使用快照绑定的原文，每条最少八个非空白字符。省略括号中的版本时，CLI 会使用快照绑定版本。用 `seal` 返回的 `review_md_path` 打开审查笔记，逐条核对行号、时间戳、出处与差异，再用对应 `proposal_id`、`revision` 和 `seal_sha256` 签发。用户可直接批准 r1，也可要求 `amend` 后批准新修订，或执行 `reject`。发布时正式页、索引与来源关系写入同一个 Git 提交。

## Dreaming、只读查询与撤回

```bash
wiki --vault "$KW_VAULT" prepare local-inference --dream
wiki --vault "$KW_VAULT" prepare local-inference --dream --source "$CHALLENGE_ID"
wiki --vault "$KW_VAULT" prepare local-inference --dream --remove-source "$OBSOLETE_ID"
wiki --vault "$KW_VAULT" topics
wiki --vault "$KW_VAULT" search "量化 批大小" --limit 5
wiki --vault "$KW_VAULT" show local-inference
wiki --vault "$KW_VAULT" revert "$PUBLISHED_COMMIT" --reason "恢复到修订前的结论"
wiki --vault "$KW_VAULT" recover
```

Dreaming 会对照已发布引文与最新已登记证据。用 `source_diagnostics`、`citation_diagnostics` 和 `checked_sources` 判断变动，已有同基线待审稿时使用 `reused_pending_proposal` 指向的审查笔记。若返回 `revision_needed`，根据新快照修订并重新封存。若返回 `needs_review`，保留当前正式页，补齐证据后重试。若返回 `no_changes`，照原样封存会返回 `no_changes`，审查目录不会新增提案。

新会话先看 `wiki/_index.md` 或运行 `topics`，再 `search`、`show`。正式内容读取自 Git HEAD，索引缺失时可回退到已提交的主题页。回答时引用正式页与授权原文，说明推断和证据缺口。问答只读。

`revert` 为指定主题提交的父版本生成审查提案，首发提交的撤回会移除该主题。核对后用标准 `publish` 命令发布。撤回提交保留原提交及后续历史。

## 订阅自动采集、夜间空闲回补（00:00–06:00）与自动精读开关

订阅有三种模式：`notify` 只提示新内容，`capture` 采集符合条件的内容并可运行本地 ASR，`digest` 还会让内容具备自动精读资格。Feed sync 支持 macOS、Linux、Windows；内置定时器使用 macOS `launchd`，Linux 可由 `systemd` timer、Windows 可由任务计划程序（`schtasks`）调用同一 CLI。`--window 00:00-06:00` 按本地时间限制在午夜至早上 6 点运行，电脑白天从睡眠唤醒时不会补跑白天积压任务。加 `--ac-only` 可要求接通电源；macOS 加 `--prevent-sleep` 会通过 `caffeinate` 防止空闲休眠，等待本轮完成。

自动精读有三重独立费用硬闸门：全局开关必须显式启用（默认 `enabled=false`）、订阅必须设为 `mode=digest`、本轮同步或定时任务还必须传入 `--with-digest`。每日、单轮和单篇来源字数上限共同限制 LLM 工作量。关闭精读后，免费采集与本地 ASR 仍可继续。自动精读只生成本地、可审查的产物，绝不自动发布到正式 wiki。

### Agent 对话示例

以下请求可直接在已连接 TransFolio MCP 工具的 Codex / Claude Code 对话里发送：

1. **零 Token 夜间回补：**“用 `wiki_feed_policy` 把订阅 `<sub-id>` 设为 `capture`，从 `2026-01-01` 开始回补。用 `wiki_feed_sync` 只在本地 `00:00-06:00` 窗口运行，启用回补、要求接通 AC 电源，并且只用本地 ASR。用 `wiki_feed_schedule` 安装夜间计划。保持自动精读关闭，不调用任何 LLM。”
2. **开启限额精读：**“用 `wiki_feed_policy` 将 `<sub-id>` 设为 `digest`。用 `wiki_feed_digest_config` 开启自动精读，设为每轮最多 2 篇、每日最多 5 篇、单篇来源最多 60,000 字符。配置 `wiki_feed_sync` / `wiki_feed_schedule` 仅在 `00:00-06:00`、接通 AC 时回补，并显式启用 `with_digest=true`。汇报限制；不要发布到正式 wiki。”
3. **随时停止 Token 消耗：**“现在用 `wiki_feed_digest_config` 全局关闭自动精读；保持订阅配置不变，并继续允许免费的采集和本地 ASR。”
4. **预演与查看状态：**“针对 `<sub-id>` 用 `wiki_feed_sync` 设置 `dry_run=true`，预览符合条件的内容，不要实际采集或精读；然后用 `wiki_feed_schedule` 查看定时状态。”

### CLI 示例

```bash
# 免费夜间采集 + 本地 ASR，不启用精读开关。
wiki --vault "$KW_VAULT" feed policy "$SUB_ID" --mode capture --auto-since 2026-01-01
wiki --vault "$KW_VAULT" feed sync "$SUB_ID" --dry-run --window 00:00-06:00 --include-backfill --ac-only --asr qwen3-asr
wiki --vault "$KW_VAULT" feed schedule install --at 00:30 --window 00:00-06:00 --include-backfill --ac-only --prevent-sleep --asr qwen3-asr
wiki --vault "$KW_VAULT" feed schedule status
wiki --vault "$KW_VAULT" feed schedule uninstall

# 设置全局额度，再分别打开订阅和单轮闸门。
wiki --vault "$KW_VAULT" feed digest-config --enable --max-per-run 2 --max-per-day 5 --max-source-chars 60000
wiki --vault "$KW_VAULT" feed policy "$SUB_ID" --mode digest
wiki --vault "$KW_VAULT" feed sync "$SUB_ID" --window 00:00-06:00 --include-backfill --ac-only --prevent-sleep --with-digest --max-digests 2

# 停止 LLM 调用，仍可采集和本地转录。
wiki --vault "$KW_VAULT" feed digest-config --disable
```

## CLI 速查

除初始化外，以下命令均可在 Vault 根目录中运行，或在子命令前加 `--vault "$KW_VAULT"`。机器调用读取 stdout JSON 的 `ok`、`data` 或 `error_code`，并检查退出码。

| 子命令 | 参数 |
| --- | --- |
| `init` | `<vault> [--attachments <dir>]` |
| `capture` | `<url> [--asr <none|qwen3-asr>] [--asr-endpoint <url>] [--lang <tag>] [--download-media] [--episode <title-or-guid>]` |
| `import` | `<path> --kind <paper|transcript|article> [--title <title>] [--source-id <id>] [--url <url>] [--lang <tag>] [--public-safe]` |
| `sources` | 列出已登记来源及版本 |
| `evidence` | `<source-id> [--version <ver>] [--start-line <n>] [--max-lines <n>]`（只读分窗查看带行号的 `evidence.md`） |
| `episodes` | `<url> [--limit <n>]`（只读查看 YouTube 频道/播放列表或播客近期列表，标出已采与订阅状态） |
| `feed` | `add [<url>\|--topic <query>] [--mode notify\|capture\|digest] [--auto-since YYYY-MM-DD] [--min-duration <seconds>] [--exclude-keywords <csv>]` / `policy <sub-id> --mode notify\|capture\|digest` / `sync [sub-id] [--dry-run] [--window 00:00-06:00] [--include-backfill] [--ac-only] [--prevent-sleep] [--with-digest] [--max-digests <n>]` / `digest-config [--enable\|--disable] [--max-per-run <n>] [--max-per-day <n>] [--max-source-chars <n>]` / `schedule install [--every 6h\|--at 07:00] [--window <range>] [--include-backfill] [--ac-only] [--prevent-sleep] [--with-digest]`, `schedule status`, `schedule uninstall` / `list` / `check` / `remove` |
| `asr` | `setup [--engine qwen3-asr\|whisper] [--auto-start\|--no-auto-start] [--idle-timeout <seconds>]` / `configure --endpoint <url> --model <m> [--api-key-env <ENV>]` / `start [--idle-timeout <seconds>]` / `restart [--idle-timeout <seconds>]` / `status [--lines <n>]` / `watch [--interval <seconds>] [--lines <n>] [--once]` / `logs [--lines <n>] [-f\|--follow]` / `stop` / `disable` |
| `validate-digest` | `<source-id> <digest.md> [--version <version>]` |
| `prepare` | `<topic> [--title <title>] [--source <id>]… [--dream [--remove-source <id>]…]` |
| `seal` | `<run-id> <candidate.md> --summary <summary.md> [--model-id <id>]` |
| `review` | `<proposal-id> [--revision <n>]`（附带可直接渲染的 `review_card` 交互摘要） |
| `proposals` | `[--status pending|published|rejected|superseded|all] [--topic <id>]`（只读列出提案） |
| `status` | 只读总览来源、已发布主题与待审提案 |
| `amend` | `<proposal-id> --revision <n> <candidate.md> --summary <summary.md> [--model-id <id>]` |
| `publish` | `<proposal-id> --revision <n> --seal <sha256>` |
| `reject` | `<proposal-id> --revision <n> [--reason <text>]` |
| `revert` | `<commit> [--reason <text>]` |
| `recover` | 恢复中断的发布事务 |
| `topics` | 列出已发布主题 |
| `search` | `<query> [--limit <n>]` |
| `show` | `<topic>` |
| `mcp` | 启动本地 stdio MCP 服务；`--profile bridge\|reader\|full`、`--print-config <client>`、`--uvx` |
| `demo` | `[path] [--force]`（创建合成演示 Vault） |
| `agent` | `[--tool auto\|codex\|claude] [--mcp-profile bridge\|reader\|full] [--dry-run] [-- <args>...]` |

## 常见失败与恢复

| 情况 | 处理 |
| --- | --- |
| `GIT_AUTHOR_MISSING` | 在 Vault Git 仓库内设置 `user.name`、`user.email`，重试初始化或发布。 |
| `ADAPTER_UNSUPPORTED`、`FETCH_FAILED` | 查看 `stage` 和 `repair_hints`，核对 URL 或转用 `import`。 |
| `ASR_UNAVAILABLE`、`ASR_FAILED` | 查看 `partial_artifacts` 和可复用音频。启动 ASR 重试，或用相同 `--source-id` 导入现有转录。 |
| `MISSING_SEGMENT`、`BROKEN_LINK` | 补齐 `validation.json` 列出的段落和链接，再运行 `validate-digest`。 |
| `OVER_COMPRESSED` | 按 `repair_hints`（`under_detailed_blocks`、`coarse_blocks`、保留率下限）把过粗时间块拆分为 3–5 分钟小节并补写被过度压缩的正文，再运行 `validate-digest`。 |
| `UNTRANSLATED_DIGEST` | 外语转录整理稿正文中文占比过低（疑似直接粘贴英文原文）；请将按时间整理的正文忠实翻译并润色为中文后再运行 `validate-digest`。 |
| `QUOTE_NOT_FOUND` | 从 `repair_hints.closest_lines` 回查逐字引文。证据消失时修订或撤下对应论断。 |
| `STALE_BASELINE`、`SEAL_MISMATCH` | 核对 `review` 当前版本与 `stale_reasons`。基线变动时重新 prepare、封存并审批。 |
| `LOCK_TIMEOUT` | 等待该 Vault 的其他写操作完成后重试。 |
| 发布中断 | 运行 `recover`，检查 `finalized` 和 `rolled_back`。已提交的事务会补齐状态，未提交的事务会回滚。再次给出相同修订和 seal 可取得已发布回执。 |
| `GIT_DIRTY_CONFLICT` | 查看报错中的路径和事务 ID，保留并检查手动改动，用 `git status` 和 `git diff` 核对现场，再重试恢复。 |

## 测试、基准与真实试用

在本目录运行以下离线验证：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

[Benchmark v1](benchmarks/v1/manifest.json) 在临时 Vault 中运行。每次先核验五份公开安全的合成来源 fixture 的 SHA-256，再执行六个任务。评分与门控结果可复现，`evaluated_at` 记录实际执行时间。真实资料与模型试用见[验收手册](docs/acceptance-runbook.md)。

```bash
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode submissions \
  --submissions /path/to/model-outputs --model-id qwen3.5-9b-4bit --out /tmp/scorecard.json
```

提交目录平铺各 [task JSON](benchmarks/v1/tasks/) 的 `artifacts` 所列文件，可用 [reference](benchmarks/v1/reference/) 查看格式。成绩单包含基准版本、模型标签、完整性、总分及每个任务的指标、错误码和失败门控；全通过退出 0，fixture 校验或任务失败退出 1，参数或成绩单写入错误退出 2。

## 诚实边界与已知限制

核心使用 POSIX `fcntl` 文件锁（包括 Windows 上的 WSL）；内置调度器优先支持 macOS，而 `feed sync` CLI 可跨平台运行。正式 `wiki/` 内容使用确定性关键词检索，不采用不透明的向量嵌入。参见 [Benchmark v1 报告](docs/benchmark-v1-report.md)、[适配器开发指南](docs/writing-an-adapter.md) 和[演示录制指南](docs/demo-recording-guide.md)。

## 开源许可

本项目以 [Apache License 2.0](./LICENSE) 开源发布。核心可信引擎（引文硬校验 `seal`、Dreaming 演化检测、Git 原子发布/撤回、本地 MCP 与离线 Benchmark）永久保持开源。

---

*谨以此项目纪念 Chuan。*
