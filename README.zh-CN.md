# TransFolio

[English](./README.md) | 中文

[![CI](https://github.com/tonylt/transfolio/actions/workflows/ci.yml/badge.svg)](https://github.com/tonylt/transfolio/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Website](https://img.shields.io/badge/Website-transfolio-blue)](https://tonylt.github.io/transfolio/)

> **本地优先、逐字核验引文的个人研究知识库（Obsidian Vault）** — 把论文、视频、播客、网页文章和本地 PDF 沉淀为可溯源、不编造引文的长期笔记。

只需把链接或 PDF 发给你的 AI 助手（**Codex**、**Claude Code**、**OpenCode**、**Pi** 等）。TransFolio 会把原始资料带行号和时间戳保存在本地，由 AI 帮你撰写阅读整理稿和主题页，并在发布前**逐字核对每一条引文**，经你确认后再写入 Obsidian 知识库。

<p align="center">
  <img src="docs/assets/transfolio-demo.gif" alt="TransFolio 四幕终端演示：离线演示库、逐字引文防幻觉拦截（QUOTE_NOT_FOUND）、Dreaming 漂移审阅与严格只读问答" width="860" />
</p>
<p align="center">
  <sub>基于真实 <code>folio</code> CLI 离线录制 — 本地运行 <code>folio demo --human</code> 或 <code>python3 scripts/run_demo_walkthrough.py --fast</code> 即可复现。</sub>
</p>

---

## 核心亮点

- **本地优先存储，文件永远属于你**：所有原始资料、整理稿、审阅卡片和正式主题页默认都以本地 Markdown 文件保存在你的 Obsidian Vault，无云端锁定，没有黑盒数据库。
- **逐字核验引文，拦截编造原话**：每条引用的原文摘录都会由本地确定性引擎逐字核对并回填精确行号或播客时间戳，编造或篡改的引文会被直接拦截；推论逻辑与适用条件则交由你在审稿单中把关。
- **新资料驱动知识演化（`Dreaming`）**：当新论文或新播客挑战了旧结论时，自动比对哪条证据发生了变化，生成新旧对照的修订卡片，而不是悄悄覆盖你的旧笔记。
- **人工确认再发布，随时可撤回**：待审草稿与正式知识库完全隔离，等你点头确认后才正式入库，并保留完整可撤回的历史记录；日常问答严格只读，绝不乱改笔记。

<details>
<summary><strong>对比：TransFolio 与云端 AI 笔记、向量 RAG、Obsidian 插件的区别</strong></summary>

| 能力 | TransFolio | 云端 AI 笔记（如 NotebookLM） | 向量数据库 RAG | Obsidian AI 插件 |
|---|---|---|---|---|
| 本地优先 / 文件即系统 | Vault 中的 Markdown、JSON 与 Git | 托管工作区 | 取决于部署方式 | 通常在 Vault 本地 |
| 确定性逐字引文门禁（`seal`） | 审阅前精确核验摘录 | 基于来源回答，无本地发布门禁 | 相似度检索 | 取决于插件 |
| 证据漂移检测（`Dreaming`） | 可审计的漂移提案 | 取决于平台刷新来源 | 取决于重新索引 | 取决于插件 |
| 人工门控 Git 发布与撤回 | 显式审批、原子 Git 历史 | 平台工作流 | 取决于应用 | 取决于插件 |
| Agent 易用性（`CLI + Skills` + 精简分层 MCP） | CLI、Skills、分层 MCP | Web 工作区 | 需自行集成 | 取决于插件 |

</details>

---

## 1 分钟自动安装（推荐：直接交给 AI 助手）

支持 **macOS、Linux 和 Windows (WSL)**，需要 **Python 3.11+**（推荐配合 Obsidian 浏览笔记）。**你不需要懂终端或 Git 命令**。

打开 **Codex**、**Claude Code**、**OpenCode** 或 **Pi**，直接复制粘贴下面这段话即可：

> 请帮我在这台电脑上安装并配置 TransFolio（`https://github.com/tonylt/transfolio.git`）：
> 1. 将仓库下载到本地合适目录并运行 `./install.sh`（自动安装 `folio` 命令、接入 Agent Skills、注册本地 MCP 服务并初始化我的个人 Vault；如缺少本地前置配置请自动帮我处理，不要让我手动敲 Git 命令）。
> 2. 运行 `folio doctor --human` 确认环境正常。
> 3. 告诉我可以在 Obsidian 中直接打开的 Vault 文件夹路径，并询问我是否先创建一个 30 秒离线演示库体验一下。

<details>
<summary><strong>进阶：手动终端安装（可选，适合开发者）</strong></summary>

不依赖 Homebrew、Poppler、Node 或外部网页抓取工具；核心引擎仅使用 Python 标准库，解析 PDF / 网页 / YouTube 所需的 3 个 Python 库（`pypdf`、`trafilatura`、`yt-dlp`）会由 `./install.sh` 自动安装进项目内隔离的 `.venv/`。

```bash
git clone https://github.com/tonylt/transfolio.git && cd transfolio
./install.sh          # 交互式安装向导（或使用 ./install.sh --yes 一键按默认配置安装）
```

对于 PyPI 上已发布的版本，可使用 `pipx install transfolio` 安装 CLI，或使用 `uvx --from transfolio folio` 临时运行。

现在可以在已克隆的仓库根目录运行 `pipx install .` 安装 CLI。如果你的 GitHub SSH 密钥有权访问该仓库，也可以直接安装。

```bash
pipx install 'git+ssh://git@github.com/tonylt/transfolio.git'
```

如果需要自动初始化 Vault、安装 Agent Skills 和注册 MCP，请运行上面的 `./install.sh`。

常用维护命令：
- `folio doctor --human`：只读离线体检（检查 Python、Obsidian、当前 Vault 的 ASR 配置、Skills 与 MCP 状态）。
- `folio update --human`（或 `folio update --check --human`）：检查或更新 Git 检出目录或从 PyPI 安装的发行包，保留 Vault 和 `.venv-asr`。
- `folio agent`：一键启动 Codex 或 Claude Code，自动挂载本地 MCP 与当前 Vault。
- `./install.sh --uninstall`：移除本工具管理的启动器、Skill 软链接与 MCP 注册，保留 Vault 和笔记。

更新旧版源码后，如果还找不到 `folio`，请重新运行 `./install.sh`。`folio` 就绪后，源码安装和更新会移除当前检出目录所管理的 `wiki` 和 `transfolio` 启动器。仍在使用旧启动器的脚本或 MCP 配置需改用 `folio`。可运行 `folio mcp --print-config <client>` 生成新配置。

</details>

---

## 日常使用：直接与 AI 助手对话

TransFolio 的核心使用方式是在 **Codex、Claude Code、OpenCode 或 Pi** 中用自然语言对话（也可以用 `folio agent` 一键启动并自动挂载本地 MCP）。内置的 3 个技能（[capture](skills/capture/SKILL.md) / [digest](skills/digest/SKILL.md) / [llm-wiki](skills/llm-wiki/SKILL.md)）、本地 MCP 与 CLI 会在后台自动配合完成抓取、核验与入库。

### 可直接复制使用的对话示例

1. **采集并精读一份资料（论文、视频、播客、网页或 PDF）**
   > 用 TransFolio 采集 `https://arxiv.org/abs/2505.17612`，生成一份忠实于原文并链回原始证据的中文阅读整理稿，完成校验后给我总结核心要点。

2. **沉淀为可核查主题页（先审阅再发布）**
   > 基于我刚采集的资料，在 TransFolio 中起草或更新 `local-inference` 主题页，附带逐字引文并封存，把审阅卡片和 Obsidian 差异链接发给我。等我明确同意后再发布。

3. **加入反例或新证据后复核旧结论（`Dreaming`），或安全撤回**
   > 我刚导入了一篇新的复现研究。请用 TransFolio 对 `local-inference` 运行一次 Dreaming 复核，告诉我哪些旧结论或引文受影响，并生成修订卡片供我确认。
   >
   > *（需要撤回时）*：请为 `local-inference` 的上一次发布准备一个撤回提案，我核对后再回滚。

4. **基于正式知识库提问（严格只读、带精确出处）**
   > 检索我的 TransFolio 知识库回答：“4-bit 量化在哪些批大小条件下能保持准确率？”请严格依据已发布主题和原文引文作答，指出证据缺口，不要改动 Vault。

5. **自动追踪播客、YouTube 频道与研究主题**
   > 用 TransFolio 订阅这个播客 / YouTube 频道（或 arXiv 研究主题 `agent distillation`），并列出最近还没采集的单集。
   >
   > *（零 Token 夜间自动采集）*：把这个订阅设为 `capture`，从 `2026-01-01` 开始回补，配置为仅在每天 `00:00–06:00` 接通电源时用本地 ASR 自动采集（保持自动 LLM 精读关闭）。
   >
   > *（可选限额自动精读）*：开启自动精读，限制每轮最多 2 篇、每天最多 5 篇、单篇最多 60,000 字；自动精读绝不自动发布到正式知识库。

6. **开启本地语音转录（播客 / 无字幕视频，可选）**
   > 帮我在 TransFolio 里配置本地语音转录（Apple Silicon 用 Qwen3-ASR，Intel / Linux 用 Whisper），或帮我接入一个 OpenAI 兼容语音转写接口（不要保存明文密钥）。

### 支持的资料来源

- **arXiv 论文**：自动获取元数据与全文，附精确行号。
- **YouTube 视频与频道**：支持单条视频（`watch` / `youtu.be` / `live` / `shorts`，优先拉取人工字幕）；发频道或播放列表链接时会自动列出近期视频供选集或订阅。
- **播客与持续追更**：支持公开 RSS/Atom、Apple Podcasts 与**小宇宙（Xiaoyuzhou FM）**，统一追踪 YouTube 频道、播客与 arXiv 研究主题。
- **网页文章与本地 PDF**：自动提取干净的 Markdown 正文；本地 PDF 与直链 PDF 按 `## Page N` 分页保存，方便逐行引用。

---

## 在 Obsidian 中浏览你的知识库

1. 打开 **Obsidian** → 选择「**打开文件夹作为仓库**」→ 选中你的 TransFolio Vault 文件夹。
2. 从 **`START_HERE.md`**（新手导览）或 **`wiki/_index.md`**（正式主题索引）开始浏览。

| Vault 目录 | 用途 |
| --- | --- |
| `START_HERE.md` | Obsidian 内的欢迎指南与目录说明 |
| `sources/` | 带行号与时间戳的原始证据快照 |
| `library/` | 忠实于原文的阅读整理稿与校验报告 |
| `reviews/` | 待审阅卡片、新旧差异对比与逐字引文核对表 |
| `wiki/` | 经你批准发布的正式主题页与总索引 |

> **小提示**：不要在 Obsidian 里直接手动修改 `wiki/` 下的正式页面；如需调整内容，直接告诉 AI 助手修改并重新封存审阅卡片即可，确保每一条引文始终可追溯。

---

## 进阶与开发者参考

<details>
<summary><strong>30 秒本地离线演示与终端友好模式（<code>--human</code>）</strong></summary>

无需联网、无需配置 Agent，30 秒体验完整流程（自动生成论文、播客、校验整理稿、已发布主题与待审 Dreaming 提案）：

```bash
folio demo --human
folio --vault ./transfolio-demo-vault status --human
folio --vault ./transfolio-demo-vault show local-inference --human
```

如需一键观看四幕离线演示（含故意篡改数字触发 `QUOTE_NOT_FOUND` 与 `closest_lines` 修复提示、Dreaming 漂移审阅与只读问答）：

```bash
python3 scripts/run_demo_walkthrough.py --fast
```

- **Vault 自动识别**：配置完成后，命令会按 `--vault` > `TRANSFOLIO_VAULT` > `KW_VAULT`（向后兼容别名） > 当前目录或上级 Vault 根目录（在 `wiki/`、`sources/` 等子目录里运行也生效） > `./vault` 自动定位知识库；只有临时切换到其他 Vault（如上面的演示库）时才需要传 `--vault`。
- **人类可读 vs. JSON 输出**：CLI 默认在 `stdout` 输出结构化 JSON（`ok`、`data`、`error_code`、`repair_hints`），便于脚本和 Agent 解析；人工在终端查看时可在子命令前或后加上 `--human`（如 `folio status --human` 或 `folio --human status`）。
- **实时阶段进度**：`folio capture` 与 `folio asr setup/start/restart` 会在 `stderr` 输出简洁阶段进度，不污染 `stdout` JSON；设置 `TRANSFOLIO_QUIET=1` 可静默进度输出。

</details>

<details>
<summary><strong>MCP 客户端接入与 Profile 说明（Claude Desktop / Cursor / Windsurf / Codex / Claude Code）</strong></summary>

TransFolio 内置零依赖本地 stdio MCP 服务（`io.github.tonylt/transfolio`），支持按场景分层的 Profile 及只读 Resources / Prompts：

| Profile | 默认适用客户端 | 工具数 | 包含能力 |
| --- | --- | --- | --- |
| `bridge` | `codex`、`claude-code`、`folio agent` | 6 | 宿主机联网桥接工具（`wiki_capture`、`wiki_list_episodes`、`wiki_feed_*`、`wiki_asr_status`），本地 Vault 工作流交由 Skills + CLI 执行 |
| `reader` | `claude-desktop`、`cursor`、`windsurf` | 8 | `wiki_topics`、`wiki_search`、`wiki_show`、`wiki_read_evidence`、`wiki_sources`、`wiki_status`、`wiki_lint`、`wiki_capture`，以及只读 Resources 和 Prompts。其中只有 `wiki_capture` 会写入 Vault。 |
| `full` | 直接运行 `folio mcp` | 25 | 采集、订阅、定时同步、整理稿校验、准备、审阅、提案、状态、体检与恢复 |

运行以下命令生成可直接粘贴的客户端配置。等 TransFolio 发布到 PyPI 后，可追加 `--uvx`。

```bash
folio mcp --print-config claude-desktop --human
folio mcp --print-config cursor --human
folio mcp --print-config windsurf --human
folio mcp --print-config codex --human
folio mcp --print-config claude-code --human
```

运行 `./install.sh` 时，已检测到的 Codex / Claude Code 会自动完成 MCP 注册并绑定 `--vault` 到你初始化的 Vault。

</details>

<details>
<summary><strong>本地语音转录（ASR）与云端兼容接口配置</strong></summary>

当播客或视频缺少官方字幕时，支持三种转录方式：

```bash
# 方式 A：Apple Silicon 本机托管 Qwen3-ASR（隔离在 .venv-asr/，中英混合效果佳）
folio asr setup --engine qwen3-asr --human
folio asr start

# 方式 B：本机托管 Whisper（Apple Silicon 用 mlx-whisper；Linux / Intel 用 faster-whisper）
folio asr setup --engine whisper --human
folio asr start

# 方式 C：任意 OpenAI 兼容 /v1/audio/transcriptions 接口（仅保存环境变量名，绝不落盘明文密钥）
folio asr configure --endpoint https://api.example.com/v1/audio/transcriptions --model whisper-1 --api-key-env OPENAI_API_KEY
```

生命周期管理：`folio asr status --human`、`folio asr watch`、`folio asr logs -f`、`folio asr restart`、`folio asr stop`、`folio asr disable`（默认空闲 900 秒自动休眠释放内存）。

> **首次模型权重下载与国内镜像提示**：托管本地 ASR 权重（Whisper 约 1.6 GB，Qwen3-ASR 约 2.0 GB）会在首次转录时下载至 `~/.cache/huggingface/hub`（或 `$HF_HUB_CACHE`）。如 HuggingFace 下载较慢或受限，可在运行 `folio asr start` 或 `folio capture` 前设置：`export HF_ENDPOINT="https://hf-mirror.com"`。

</details>

<details>
<summary><strong>CLI 速查、自动化调度与常见错误处理</strong></summary>

以下命令均会自动识别当前 Vault（来自当前/上级 Vault 目录、`TRANSFOLIO_VAULT` 或 `./vault`），日常无需重复写 `--vault`；只有切换到其他 Vault 时才需要传入 `--vault <path>`。

#### 常用工作流命令

```bash
# 采集、导入与整理稿校验
folio capture https://arxiv.org/abs/2505.17612
folio capture https://www.youtube.com/watch?v=dQw4w9WgXcQ
folio capture https://www.xiaoyuzhoufm.com/episode/<eid> --asr qwen3-asr
folio capture /path/to/local-paper.pdf
folio import /path/to/local-paper.pdf --kind paper
folio sources --human
folio validate-digest "$SOURCE_ID" "$DIGEST_PATH" --version "$SOURCE_VERSION"

# 准备、封存、审阅、发布与 Dreaming
folio prepare local-inference --source "$PAPER_ID" --source "$PODCAST_ID" --title "本地推理"
folio seal "$RUN_ID" library/draft.md --summary library/changes.md --model-id "$MODEL_ID"
folio review "$PROPOSAL_ID" --human
folio amend "$PROPOSAL_ID" --revision 1 library/revised.md --summary library/changes.md
folio publish "$PROPOSAL_ID" --revision 2 --seal "$REVISION_2_SEAL"
folio prepare local-inference --dream --source "$CHALLENGE_ID"

# 只读查询与恢复
folio status --human
folio topics --human
folio search "量化 批大小" --limit 5 --human
folio show local-inference --human
folio lint
folio revert "$PUBLISHED_COMMIT" --reason "恢复到修订前的结论"
folio recover
```

`folio lint` 只读检查已提交的 wiki 页面，找出链接问题、过期内容、相对日期、页面膨胀和索引超限，并给出修复建议。MCP 的 `reader` 和 `full` Profile 支持 `wiki_lint`，`bridge` 可通过 `folio lint` 执行相同检查。

`folio validate-digest` 和 `full` MCP profile 的 `wiki_validate_digest` 会读取整理稿 YAML frontmatter 中的 `depth`，缺省使用 `deep`。CLI 可用 `--depth skim`，MCP 参数可用 `"depth": "skim"`，校验 frontmatter、原文链接、摘要和导航。`deep` 会按来源类型执行完整校验。当前 MCP profile 未启用校验工具时，可用 `folio validate-digest`。

整理稿默认使用标准 Markdown 相对链接。偏好 Obsidian 双链时，在 Vault 的 `.knowledge-wiki/config.json` 中设置 `"link_style": "obsidian_wikilink"`。校验器兼容两种链接。可在 `.knowledge-wiki/glossary.json` 中提供拼写纠正和翻译时保留的术语，例如 `{"terms": {"Black well": "Blackwell"}, "whitelist": ["Blackwell"]}`。

#### 订阅自动同步与定时调度

订阅支持 `notify`、`capture`、`digest` 三种模式。自动精读受三重独立费用闸门保护（全局默认 `enabled=false` + 订阅设为 `mode=digest` + 本轮显式传 `--with-digest`），且绝不自动发布到正式 `wiki/`。

自动精读在包含该来源版本的临时工作区中运行。自定义命令的工作目录和 `{vault}` 均指向该工作区。校验失败后可修复一次，通过的精读稿及校验报告会写回 `library/`。

```bash
# 免费夜间采集 + 本地 ASR（macOS launchd）
folio feed policy "$SUB_ID" --mode capture --auto-since 2026-01-01
folio feed sync "$SUB_ID" --dry-run --window 00:00-06:00 --include-backfill --ac-only --asr qwen3-asr
folio feed schedule install --at 00:30 --window 00:00-06:00 --include-backfill --ac-only --prevent-sleep --asr qwen3-asr
folio feed schedule status
folio feed schedule uninstall

# Linux / WSL：只读生成可直接粘贴的 systemd user unit 或 crontab 配置（绝不写入宿主机文件）
folio feed schedule print-config systemd --at 00:30 --window 00:00-06:00 --include-backfill --human
folio feed schedule print-config cron --every 6h --human

# 可选限额自动精读（全局开启 / 随时关闭）
folio feed digest-config --enable --max-per-run 2 --max-per-day 5 --max-source-chars 60000
folio feed digest-config --disable
```

#### CLI 子命令一览

未设置常用语言的旧 Vault 使用系统语言。运行 `folio --vault ./vault config --preferred-language zh-CN` 可保存偏好。

| 子命令 | 参数 / 作用 |
| --- | --- |
| `init` | `[vault] [--attachments <dir>] [--preferred-language <lang>]`（默认 `./vault` 和系统语言） |
| `setup` | `[--preferred-language <lang>]`（初始化新 Vault 时指定语言） |
| `config` | `[--preferred-language <lang>]`（查看或修改 Vault 常用语言） |
| `doctor` | `[--bin-dir <dir>] [--human]`（只读离线体检与当前 Vault ASR 状态检查） |
| `update` | `[--check] [--remote <name>] [--branch <name>] [--skip-deps\|--sync-deps] [--bin-dir <dir>] [--human]`（安全检查或更新 TransFolio） |
| `capture` | `<url-or-pdf> [--asr <auto\|none\|qwen3-asr\|whisper>] [--asr-endpoint <url>] [--lang <tag>] [--download-media] [--episode <hint>]` |
| `import` | `<path> --kind <paper\|transcript\|article> [--title <title>] [--source-id <id>] [--url <url>] [--lang <tag>] [--public-safe]` |
| `sources` / `evidence` | 列出已登记来源 / 分窗查看带行号的 `evidence.md`（`--start-line`、`--max-lines`） |
| `episodes` | `<url> [--limit <n>]`（只读查看 YouTube 频道/播放列表或播客近期列表） |
| `feed` | `add` / `policy` / `sync` / `digest-config` / `schedule {install,status,uninstall,print-config <systemd\|cron>}` / `list` / `check` / `remove` |
| `asr` | `setup` / `configure` / `start` / `restart` / `status` / `watch` / `logs` / `stop` / `disable` |
| `validate-digest` | `<source-id> <digest.md> [--version <version>] [--depth skim\|deep]` |
| `prepare` | `<topic> [--title <title>] [--source <id>]… [--dream [--remove-source <id>]…]` |
| `seal` / `amend` | 封存候选页（`<run-id> <candidate.md> --summary <summary.md>`）或修订待审提案 |
| `review` / `proposals` | 查看审阅卡片（`--human`）/ 列出提案（`--status pending\|published\|rejected\|superseded\|all`） |
| `publish` / `reject` / `revert` | 批准发布（`--revision <n> --seal <sha256>`）、拒绝或创建撤回提案 |
| `recover` | 自动恢复中断的发布事务 |
| `status` / `topics` / `search` / `show` | 严格只读的 Vault 总览与正式知识查询 |
| `mcp` | 运行本地 stdio MCP 服务；`--profile bridge\|reader\|full`、`--print-config <client>`、`--uvx` |
| `demo` | `[path] [--force] [--human]`（创建合成演示 Vault） |
| `agent` | `[--tool auto\|codex\|claude] [--mcp-profile bridge\|reader\|full] [--dry-run] [-- <args>...]` |

#### 常见错误码与处理

| 错误码 | 处理方式 |
| --- | --- |
| `VAULT_NOT_INITIALIZED` | 进入 Vault 目录运行、设置 `TRANSFOLIO_VAULT`、传入 `--vault <path>`，或让 AI 助手帮你初始化 Vault。 |
| `GIT_AUTHOR_MISSING` | 让 AI 助手自动配置 Vault 提交作者信息（或重新运行 `./install.sh` 引导设置）。 |
| `ADAPTER_UNSUPPORTED` / `FETCH_FAILED` | 查看 `stage` 和 `repair_hints`，核对链接或改用 `folio import` 导入本地文件。 |
| `ASR_UNAVAILABLE` / `ASR_FAILED` | 启动本地 ASR（`folio asr start`）或用相同 `--source-id` 导入已有转录文本。 |
| `MISSING_SEGMENT` / `BROKEN_LINK` / `OVER_COMPRESSED` / `UNTRANSLATED_DIGEST` | 让 AI 助手按 `validation.json` / `repair_hints` 补齐缺失段落、拆分过粗时间块或完成翻译后重新校验。 |
| `QUOTE_NOT_FOUND` | 从 `repair_hints.closest_lines` 回查原文精确措辞；证据消失时修订或撤下对应论断。 |
| `STALE_BASELINE` / `SEAL_MISMATCH` | 基于最新基线重新 `prepare`、封存并审批新修订。 |
| `LOCK_TIMEOUT` | 等待当前 Vault 的其他写操作完成后重试。 |
| `GIT_DIRTY_CONFLICT` | 运行 `folio recover`（或让 AI 助手检查并恢复 `wiki/` 下误手动编辑的文件）。 |

</details>

<details>
<summary><strong>贡献者指南：离线测试与 Benchmark v1</strong></summary>

运行完整离线单元测试与不可变离线基准测试：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

[Benchmark v1](benchmarks/v1/manifest.json) 会校验五份公开安全合成 fixture 的 SHA-256 完整性并执行六个确定性任务（整理稿覆盖率、逐字封存与虚构引文拦截、Dreaming 边界/漂移/无变更检测与只读问答不变量；撤回流程由离线单元测试覆盖）。评测模型输出：

```bash
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode submissions \
  --submissions /path/to/model-outputs --model-id qwen3.5-9b-4bit --out /tmp/scorecard.json
```

格式详见 [tasks](benchmarks/v1/tasks/)、[reference](benchmarks/v1/reference/) 与 [验收手册](docs/acceptance-runbook.md)。

</details>

---

## 诚实边界与已知限制

`seal` 确定性核验已列引文的原文匹配、来源版本与行号/时间戳锚点；论断推论是否成立、适用条件是否完整仍由人工在审稿单中把关。Vault 文件与本地托管 ASR 默认全部留在本地；仅当你主动连接外部云端模型宿主（如 Codex / Claude）或远端兼容 ASR 接口时，对应文本或音频才会发往你指定的服务。核心使用 POSIX `fcntl` 文件锁（包括 Windows 上的 WSL）；内置调度器优先支持 macOS，而 `feed sync` CLI 可跨平台运行。正式 `wiki/` 内容使用确定性关键词检索，不采用不透明的向量嵌入。参见 [Benchmark v1 报告](docs/benchmark-v1-report.md)、[适配器开发指南](docs/writing-an-adapter.md) 和[演示录制指南](docs/demo-recording-guide.md)。

## 开源许可

本项目以 [Apache License 2.0](./LICENSE) 开源发布。核心可信引擎（引文硬校验 `seal`、Dreaming 演化检测、Git 原子发布/撤回、本地 MCP 与离线 Benchmark）永久保持开源。

---

*谨以此项目纪念 Chuan。*
