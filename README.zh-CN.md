<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/brand/logo-horizontal-dark.svg">
    <img src="./assets/brand/logo-horizontal-light.svg" alt="TransFolio" width="360">
  </picture>
</h1>

[English](./README.md) | 中文

[![CI](https://github.com/torchuan-lab/transfolio/actions/workflows/ci.yml/badge.svg)](https://github.com/torchuan-lab/transfolio/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/transfolio)](https://pypi.org/project/transfolio/)
[![许可证 Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![离线单测与 6 项基准任务](https://img.shields.io/badge/tests-%E7%A6%BB%E7%BA%BF%E5%8D%95%E6%B5%8B%20%2B%206%20%E9%A1%B9%E5%9F%BA%E5%87%86%E4%BB%BB%E5%8A%A1-brightgreen)](#进阶与开发者参考)
[![兼容 OKF v0.3](https://img.shields.io/badge/OKF-v0.3%20%E5%85%BC%E5%AE%B9-blueviolet)](#浏览你的知识库支持-obsidiannotionlogseq-与任意-markdown-工具)
[![TransFolio 官网](https://img.shields.io/badge/Website-transfolio-blue)](https://torchuan-lab.github.io/transfolio/)

> **100% 本地优先、零锁定的离线版 NotebookLM 与 LLM Wiki 引擎。把保密 PDF、论文、播客、财报电话会和视频整理成引文可核查的长期知识库，自由选择笔记工具。**

> **不想折腾命令行或环境配置？** **TransFolio Mac 原生桌面版**（Apple Silicon 离线隐私版 NotebookLM + 无机器人会议录音与语音备忘录同步 + 夜间本地晨间简报）将于 **2027 年 1 月开启免费公测**。[立即预约公测并锁定 $49 / ¥299 早鸟买断名额 →](https://tally.so/r/laNxAX) *（当前无需付款）*

TransFolio 用标准 Markdown + Git 保存本地 Vault，整理稿和正式知识页采用 **Open Knowledge Format（OKF v0.3）** 兼容元数据。你可以在 **Obsidian**、**Logseq** 或任意 Markdown 编辑器中阅读，也可以将 Markdown 导入 **Notion**。把链接、PDF、节目名或论文标题交给 AI 助手。TransFolio 在本地保存带行号或时间戳的原始证据，助手按你的常用语言起草整理稿。`seal` 逐字核对草稿列出的引文，由你审阅并决定是否发布。

<p align="center">
  <img src="docs/assets/transfolio-demo.gif" alt="TransFolio 四幕终端演示：离线演示库、逐字引文防幻觉拦截（QUOTE_NOT_FOUND）、Dreaming 漂移审阅与严格只读问答" width="860" />
</p>
<p align="center">
  <sub>基于真实 <code>folio</code> CLI 离线录制 — 本地运行 <code>folio demo --human</code> 或 <code>python3 scripts/run_demo_walkthrough.py --fast</code> 即可复现。</sub>
</p>

---

## 为什么选择 TransFolio？

- **宿主 Agent 优先、零本地 LLM 门槛** — 直接在 **Claude Code**、**Codex**、**OpenCode** 或 **Pi** 中通过统一 `folio` CLI、4 个内置 Skills 与三档 stdio MCP 使用。宿主 Agent 负责阅读理解、质量筛选与写作，`folio` 负责确定性采集、引文核验、漂移检测、Git 原子事务与简报成刊（本地小模型仅作为严格 `local_only` 离线批处理的独立可选项；可选 Apple Silicon 本地 ASR 负责无字幕播客/视频转录）。
- **双轨高质量主题论文发现与过滤（`folio discover`）** — 零 API Key 融合 OpenAlex 高引奠基轨与 arXiv 标题/摘要限定前沿轨，自动识别顶会/期刊录用、开源代码链接、引用增速，并默认剔除 arXiv `withdrawn` / `text_overlap` 异常标记论文；宿主 Agent 可用 `folio triage <id> --record <json>` 直接落盘评分（无需本地 LLM）。
- **零锁定，兼容 OKF v0.3** — Vault 用纯 Markdown + Git 保存原始证据、整理稿、简报、审阅卡片和正式知识页。整理稿和正式知识页采用 OKF v0.3 兼容 frontmatter，默认使用标准 Markdown 相对链接，也可选用 Obsidian `[[双链]]`。
- **确定性逐字引文门禁（`seal`）** — 发布前由纯 Python 标准库引擎逐字核验每条引文与行号/音频时间戳锚点——哪怕 AI 把 `98.4%` 改错成 `99.4%`，也会在审阅前当场拦截（`QUOTE_NOT_FOUND`）并给出 `closest_lines` 修复定位。
- **证据漂移与知识库体检（`Dreaming` + `folio lint`）** — `Dreaming` 标出引文移位或失效的位置，供你审阅。新证据改变结论时，可以审阅标明日期并保留旧结论的修订稿。只读的 `folio lint` 会标出孤立页、失效链接、超过 `stale_after` 的页面和超限索引。
- **人工确认再发布，问答严格只读** — 在审阅卡片中回复 `1/2/3`，即可批准、提出修改意见或拒绝。发布生成一笔原子 Git 提交，`folio revert` 生成待确认的撤回提案，正式知识页问答严格只读。

<details>
<summary><strong>对比：TransFolio 与云端 AI 笔记、向量 RAG、单软件插件的区别</strong></summary>

| 能力 | TransFolio | 云端 AI 笔记（如 NotebookLM） | 向量数据库 RAG | 单笔记软件 AI 插件 |
|---|---|---|---|---|
| 本地优先与零锁定 | 标准 Markdown 和 Git，知识页兼容 OKF v0.3 | 托管云端工作区 | 取决于部署方式 | 绑定单一笔记软件 |
| 确定性逐字引文门禁（`seal`） | 审阅前逐字核验行号/时间戳摘录 | 基于来源回答，无本地发布门禁 | 仅相似度检索 | 取决于插件 |
| 证据漂移与全库体检（`Dreaming` + `lint`） | 可审计漂移 Diff、`stale_after`、只读 `lint` | 依赖手动刷新来源 | 仅重新索引 | 取决于插件 |
| 人工门控 Git 发布与撤回 | 隔离审阅箱、`1/2/3` 审批、原子 Git 历史 | 平台工作流 | 取决于应用 | 取决于插件 |
| Agent 工程体验（`CLI + Skills` + 分层 MCP） | 统一 `folio` CLI、4 个 Skills、三档 stdio MCP | Web 工作区 | 需自行集成 | 受限于应用内 UI |

</details>

---

## 为谁而建：三大核心使用场景

### 1. AI 与技术研究者 —— *高质量筛读主题论文，用可核查引文沉淀专题*
- **先搜集过滤，再深读**：用 `folio discover "JEPA" --categories cs.CV,cs.LG,cs.AI,cs.RO --sort hybrid --human` 一次拉齐奠基高引（如 I-JEPA、V-JEPA 2、LeJEPA）与顶会前沿预印本，自动剔除跨域噪音和 arXiv `text_overlap`/`withdrawn` 异常标记论文；由宿主 Agent 通过 `folio triage <id> --record <json>` 落盘评分，再按需生成 `skim`（Keshav 5Cs）或 `deep`（QALMRI + 实验前提、精确数字与行号锚点）。
- **综合证据与更新结论**。把多份证据写入 `synthesis` 或 `concept` 主题页，用 `seal` 逐字核验引文。当复现研究收窄旧结论时，审阅新旧表述对照，再将修订发布到 Git。

### 2. 美股与科技投研（如长期跟踪 NVIDIA、Tesla）—— *跨季度追踪财报与指引*
- **逐项回查财务数据**。在本地采集季度财报电话会和 10-K/10-Q PDF。精读稿分开呈现**管理层陈述（Prepared Remarks）**与**分析师问答（Q&A）**，保留 GAAP/Non-GAAP 与 YoY/QoQ 口径，并通过 `.knowledge-wiki/glossary.json` 订正转写中的专名，如 `Blackwell`、`FSD` 和 `Megapack`。
- **可审计的公司实体页**。用绝对日期维护 `entity` 实体页，将 `stale_after` 设为下个财报季的复核日期。新财报发布后，用 `Dreaming` 对照实际业绩、新指引和此前的承诺，并按日期保留被替代的数据。

### 3. 技术自媒体创作者与播客重度听众 —— *硅谷前沿追踪与去 AI 味可核查底稿*
- **无 URL 找源与夜间零 Token 回补**：手头没链接也没关系，直接说节目名或论文标题让 Agent 先检索确认再采集；贴入频道主页先看 10 期长节目发现卡（YouTube 默认过滤 Shorts 及 `<= 3 分钟` 短视频，需要时加 `--include-shorts`），挑号批量采集，并可配置夜间插电用 Apple Silicon 本地 **Qwen3-ASR / Whisper** 零 Token 自动回补转写。
- **跨语言 Unslop 创作素材**。保留原始语种的证据，用常用语言阅读精读稿（播客/视频支持 6 段式深度精读报告模板，含上下文自动识别说话人的第一人称逐字精炼稿）。通过严格只读的问答，从已发布的知识页提取带行号或时间戳的数据与逐字引文，用于 X、公众号、小红书或知乎创作。

---

## 1 分钟自动安装（推荐：直接交给 AI 助手）

支持 **macOS、Linux 和 Windows (WSL)**，需要 **Python 3.11+**。**你不需要懂终端或 Git 命令**。

打开 **Claude Code**、**Codex**、**OpenCode** 或 **Pi**，直接复制粘贴下面这段话即可：

> 请帮我在这台电脑上安装并配置 TransFolio：
> 1. 优先用 `uv tool install transfolio`（或 `pipx install transfolio`；若均未安装则克隆 `https://github.com/torchuan-lab/transfolio.git` 并运行 `./install.sh`）从 PyPI 安装，然后执行 `folio setup --yes`（自动配置 `folio` 命令、内置 4 个 Agent Skills、本地 MCP 服务并初始化我的个人 Vault；如缺少本地前置配置请自动处理）。
> 2. 运行 `folio doctor --human` 确认环境正常。
> 3. 告诉我可以在 Obsidian（或其他 Markdown 工具）中直接打开的 Vault 文件夹路径，并询问我是否先创建一个 30 秒离线演示库体验一下。

<details>
<summary><strong>进阶：手动终端安装（PyPI 正式安装 / 零安装体验 / 源码安装）</strong></summary>

不依赖 Homebrew、Poppler、Node 或外部网页抓取工具。PyPI 发行包已内置核心引擎、抓取依赖（`pypdf`、`trafilatura`、`yt-dlp`）及全部 4 个 Agent Skills（`capture`、`briefing`、`digest`、`llm-wiki`），**无需 `git clone`**。

```bash
# 正式安装（推荐：免 git clone，一次装齐 CLI + 全部 4 个 Skills + MCP + Vault）
uv tool install transfolio   # 或：pipx install transfolio
folio setup                  # 6 步交互式向导（支持回退、常用语言与可选 ASR，或 folio setup --yes 一键默认配置）

# 30 秒零安装体验（uvx）
uvx --from transfolio folio demo --human
uvx --from transfolio folio discover "JEPA" --sort hybrid --limit 10 --human

# 可选：源码仓库安装（适合开发者 / 贡献者）
git clone https://github.com/torchuan-lab/transfolio.git && cd transfolio
./install.sh          # 创建隔离 .venv 并运行 folio setup
```

下文的 Web 界面、`folio ask`，以及更新后的导入、发布、简报和模型隐私规则适用于未发布源码。正式包 0.1.4 见[变更记录](CHANGELOG.md)。

- `folio ui`：启动本机 Companion Web UI（`http://127.0.0.1:7842`），可切换「晨报纸感 / 深夜书房」主题、拖入文件或链接采集、运行 Dreaming 和研究问答，点击通过核验的引文查看原文。
- `folio ask "<问题>" --mode qa|x_thread|wechat|xiaohongshu|memo --human` 以只读方式回答问题和起草内容，默认只使用已发布专题和绑定的证据。传入 `--include-sources`，或在 Web 界面勾选「本次纳入相关补充资料」，可以为本次问答加入相关资料。调用 Web API 时可传 JSON 布尔值 `include_sources: true`。扩展范围后仍遵守模型隐私规则。所选范围内缺少相关证据时不调用模型。通过核验的引文须有正文引用的唯一编号，并在本次送达的固定版本的单个连续片段内逐字匹配。Web 和终端分别列出「逐字匹配」与「未核验」，并为通过项提供对应的原文版本与行号。
- `folio dream scan --human` / `folio dream run --human` 预览候选，或执行 Dreaming 并封存提案以供批准。
- `folio --version`（或 `folio -V`）：查看已安装的 TransFolio 版本号。
- `folio doctor --human`：只读离线体检（检查 Python、Obsidian、当前 Vault 的 ASR 配置、Skills 与 MCP 状态）。
- `folio update --human`（或 `folio update --check --human`）：检查或更新 PyPI（`uv tool` / `pipx`）发行包或 Git 检出目录，保留 Vault 和 `.venv-asr`。
- `folio agent`：一键启动 Codex 或 Claude Code，自动挂载本地 MCP、授予当前 Vault 写入权限，并开启本机回环网络访问（便于直连本地 ASR / oMLX）。
- `folio setup --uninstall`（随后按需运行 `uv tool uninstall transfolio` / `pipx uninstall transfolio`，源码安装用 `./install.sh --uninstall`）：移除本工具管理的 Skill 软链接与 MCP 注册，保留 Vault 和笔记。

更新旧版源码后，如果还找不到 `folio`，请重新运行 `./install.sh`。`folio` 就绪后，源码安装和更新会移除当前检出目录所管理的旧版 `wiki` 和 `transfolio` 启动器。可运行 `folio mcp --print-config <client>` 生成最新 MCP 配置。

</details>

<details>
<summary><strong>安装 Codex 或 Claude Code 插件（可选）</strong></summary>

插件提供 `capture`、`briefing`、`digest` 和 `llm-wiki` 四个技能。技能使用已有的 `folio` 和 Vault，需要 MCP 时可复用现有配置。如果还没安装 `folio` 或初始化 Vault，请先按上面的安装步骤操作。

在已克隆的仓库根目录运行对应客户端的命令。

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

## 日常使用：直接与 AI 助手对话

在 **Claude Code、Codex、OpenCode 或 Pi** 中用自然语言对话即可（也可以用 `folio agent` 一键启动并自动挂载本地 MCP）。内置的 4 个技能（[capture](skills/capture/SKILL.md) / [briefing](skills/briefing/SKILL.md) / [digest](skills/digest/SKILL.md) / [llm-wiki](skills/llm-wiki/SKILL.md)）、本地 MCP 与 `folio` CLI 会在后台自动配合完成抓取、校验、封存与入库。

### 可直接复制使用的对话示例

1. **搜集并过滤高质量主题论文（以 JEPA 为例，零本地 LLM）**
   > 请用 `folio discover "JEPA" --categories cs.CV,cs.LG,cs.AI,cs.RO --sort hybrid --exclude ultrasound,equities,plasma,sketch` 搜集并过滤高质量的 **JEPA** 世界模型论文。给我一份兼顾高引奠基作和近期顶会前沿的精选清单并说明入选/排除理由；等我确认后采集入库，用 `folio triage --record` 落盘你的评分并生成今日简报。

2. **无 URL 找源 / 采集并先出 `skim` 速览（自动跨语言翻译）**
   > 帮我找一下 *Dwarkesh Podcast* 最新一期（或直接采集 `https://arxiv.org/abs/2505.17612`），先发候选链接让我确认，采集后按我的常用语言先出一份 `skim` 速览稿，我看了再决定要不要升级成 `deep` 深度精读。

3. **起草并审阅专题页或公司 `entity` 实体页**
   > 基于我刚采集的财报电话会和 10-Q 资料，在 TransFolio 中起草或更新 `nvidia` 公司实体页，把下一次财报日期按 `YYYY-MM-DD` 填入 `stale_after`。逐字核验后封存草稿，给我审阅卡和三行变更摘要，由我确认写入本地 Wiki。

4. **新证据到来后做 `Dreaming` 自主演进，或安全撤回**
   > 我刚导入了一篇新的复现研究。请用 TransFolio 对 `local-inference` 运行一次 Dreaming 复核，按「Close, Don't Delete」起草更新，把冲突的结论列在审阅卡上。写入本地 Wiki 和刷新今日简报分别向我确认。
   >
   > *（需要撤回任意一次发布时）*：请为 `local-inference` 的上一次发布准备一个撤回提案，我核对后再回滚。

5. **严格只读问答与自媒体 Unslop 素材提取**
   > 只读检索我的 TransFolio 正式知识库，提取关于 4-bit 量化的关键实验数据、适用前提和带行号/时间戳的逐字原话，帮我整理成去 AI 味的创作素材（适合写 X 长推或小红书），不要改动 Vault。

6. **全库只读体检（`folio lint`）与夜间零 Token 追更**
   > 对我的 Vault 跑一次 `folio lint`，检查有没有孤立页、悬空链、超过 `stale_after` 的过期页或索引超限。
   >
   > *（零 Token 夜间回补）*：列出这个 YouTube 频道 / 播客最近 10 期（标出 Shorts），设为 `capture` 模式订阅，配置仅在每天 `00:00–06:00` 接通电源时用本地 ASR 自动采集（保持自动 LLM 精读关闭）。

### 支持的资料来源

- **arXiv 论文与双轨主题发现（`folio discover`）**：无状态融合 OpenAlex 引用/顶会信号与 arXiv 标题/摘要限定检索（自动识别开源代码链接、默认过滤 `withdrawn`/`text_overlap` 异常标记），并支持带精确行号的全文采集。
- **YouTube 视频与频道**：支持单条视频（`watch` / `youtu.be` / `live` / `shorts`，优先人工字幕）；发频道链接或追更订阅时默认过滤 Shorts 和 `<= 3 分钟` 短视频（如需保留可传 `--include-shorts`），展示编号长节目发现卡，回复序号即可批量选集或订阅。
- **B 站视频**支持用 `folio capture` 采集公开的 `BV`、`av` 和 `b23.tv` 链接。默认采集第一 P，可用 `?p=N` 指定分 P。90 秒以内（含 90 秒）标为短视频。优先采集公开的 JSON 或 SRT 字幕。字幕缺失或需要登录时，可用已配置的 ASR 转录公开音频。若采集停在 `partial_asr`，可配置 ASR 后重试同一分 P，或用返回的 `source_id` 执行 `folio import "<file>" --kind transcript --source-id "<source-id>"`。
- **播客与持续追更**：支持公开 RSS/Atom、Apple Podcasts（当源站 RSS 如小宇宙 `feed.xyzfm.space` 返回 403 拦截时自动回退至 Apple iTunes 节目目录）与**小宇宙（Xiaoyuzhou FM）**，统一追踪 YouTube 频道、播客与 arXiv 研究主题。
- **公司财报与投资者关系（IR）**支持[订阅公开 RSS/Atom](#订阅公司投资者关系源)，并从受支持的视频、音频、网页或 PDF 采集财报电话会、业绩公告和申报文件。
- **网页文章、本地 PDF 与受限平台专属降级**：自动跟跳安全 `<meta http-equiv="refresh">` 重定向并提取干净 Markdown 正文与 `## Page N` 分页 PDF；遇到微信公众号、X、登录墙或扫描 PDF 时给出平台专属的一步 `folio import` 降级指引（绝不保存明文登录凭证）。
- 敏感资料可用 `folio capture <url> --local-only` 或 `folio import <file> --kind <kind> --local-only` 标记为本地专属。将其加入已发布的公开主题需运行 `folio prepare <topic> --source <id> --promote-topic-local-only`；MCP 默认隐藏本地专属内容（`privacy.mcp_expose_local_only = false`）。

**本地文件导入（未发布源码）。** `folio import`、MCP `wiki_import` 和网页上传默认标记为 `local_only`。CLI 的 `--url` 和 MCP 的 `url` 仅记录资料出处。如允许已配置的外部模型后续处理本次导入的文件，可传入 `--public-safe`，向 MCP 或 Web API 传入 JSON 布尔值 `public_safe: true`，或点击「导入文件」旁的「选项」并确认授权。发布仍需单独授权。

`--public-safe` 与 `--local-only` 不能同时使用。JSON 隐私字段只接受布尔值，两个字段同时为 `true` 时会拒绝请求。仅传 `local_only: false` 仍按仅本地处理。重新导入时保留来源或版本已有的仅本地限制。`folio capture <url>` 仍按链接采集的隐私规则处理。

使用非 ASCII 文件名的新导入会获得不同的自动来源 ID。重新导入可沿用已有 ID。升级会保留已有 ID、资料归属和隐私标记。

#### 检查旧版网页上传

此前的网页源码预览版可能将上传默认标记为 `public`。正式版 0.1.4 也可能将带 HTTP 或 HTTPS 出处链接的本地导入标为公开。在 0.1.4 中，请用 `folio import ... --local-only` 导入私密文件。升级会保留已有标记。先暂停可能把库内资料发给外部模型的任务。[前往英文说明并展开「Run the local upload audit」](./README.md#check-older-web-uploads)。将命令中的 `/path/to/vault` 换成自己的 Vault 目录，再在本机终端用 Python 3.11 或更新版本运行。

只读命令只输出候选来源 ID 和版本，优先列出符合旧网页上传路径特征的记录，即使临时文件已删除。它也列出其他公开导入，跳过已标记为仅本地的来源。请将清单及资料留在本机核对来源、授权及是否曾经外传。如提示扫描不完整，请另行检查未能读取的记录。复核前只在本机查阅，或使用已确认在本机运行的模型。

先备份 Vault，再按原 ID 逐条重新导入确认应仅本地处理的原文件。例如运行 `folio --vault "/path/to/vault" import "<file>" --kind article --source-id "<source-id>" --local-only`，按文件选择 `article`、`paper` 或 `transcript`，并确认返回的 `privacy_scope` 为 `local_only`。此操作保留旧版本，也可能新增版本。找不到原件时，继续将该来源排除在外部处理之外。

---

## 浏览你的知识库（支持 Obsidian、Notion、Logseq 与任意 Markdown 工具）

整理稿与正式知识页使用 OKF v0.3 兼容的 frontmatter，默认采用标准 Markdown 相对链接。你可以把 Markdown 导入 **Notion** 阅读。查看 YAML 元数据和精确证据锚点时，使用本地 Vault。

1. 在 **Obsidian**、**Logseq** 或你常用的 Markdown 编辑器中打开 Vault 文件夹。
2. 从 **`START_HERE.md`**（新手导览）或 **`wiki/_index.md`**（正式主题索引）开始浏览。

| Vault 目录 | 用途 |
| --- | --- |
| `START_HERE.md` | 欢迎指南与目录安全说明 |
| `sources/` | 带行号、时间戳与辅助上下文的不可变原始证据快照 |
| `library/` | 兼容 OKF 的 `skim` / `deep` 阅读整理稿、译文、精炼稿、初筛评分与 `_index.md` 索引 |
| `briefings/` | 生成的日报（`daily/YYYY-MM-DD.md`）、周报（`weekly/YYYY-Www.md`）与 `_index.md` 归档 |
| `reviews/` | 隔离待审阅卡片、新旧差异对比与逐字引文核对表 |
| `wiki/` | 经批准发布的正式页面（`synthesis`/`concept`/`entity`/`comparison`/`overview`）、热索引 `_index.md` 与时间线 `_log.md` |

> **小提示**：不要直接手动修改 `wiki/` 下的正式页面；如需调整内容，直接告诉 AI 助手修改并重新封存审阅卡片即可，确保每一条引文、索引与 Git 记录始终可追溯。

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

`folio demo --force` 会在重建前将旧演示 Vault 和配套附件分别移到同级的 `<原名>.backup-*` 目录。备份路径会显示在 `--human` 输出或 JSON 的 `data.backup_paths` 中。恢复旧演示库时，先移开新建的目录，再将两个备份一同移回原路径。

如需一键观看四幕离线演示（含故意篡改数字触发 `QUOTE_NOT_FOUND` 与 `closest_lines` 修复提示、Dreaming 漂移审阅与只读问答）：

```bash
python3 scripts/run_demo_walkthrough.py --fast
```

- **Vault 自动识别**：配置完成后，命令会按 `--vault` > `TRANSFOLIO_VAULT` > `KW_VAULT`（向后兼容别名） > 当前目录或上级 Vault 根目录（在 `wiki/`、`sources/` 等子目录里运行也生效） > 已初始化的 `./vault` > 全局默认 Vault（`~/.config/transfolio/config.json`） > `~/.transfolio/vault` > `./vault` 自动定位知识库；只有临时切换到其他 Vault（如上面的演示库）时才需要传 `--vault`。
- **人类可读 vs. JSON 输出**：CLI 默认在 `stdout` 输出结构化 JSON（`ok`、`data`、`error_code`、`repair_hints`），便于脚本和 Agent 解析；人工在终端查看时可在子命令前或后加上 `--human`（如 `folio status --human` 或 `folio --human status`）。
- **实时阶段进度**：`folio capture` 与 `folio asr setup/start/restart` 会在 `stderr` 输出简洁阶段进度，不污染 `stdout` JSON；设置 `TRANSFOLIO_QUIET=1` 可静默进度输出。

</details>

<details>
<summary><strong>MCP 客户端接入与 Profile 说明（Claude Desktop / Cursor / Windsurf / Codex / Claude Code）</strong></summary>

TransFolio 内置零依赖本地 stdio MCP 服务（`io.github.torchuan-lab/transfolio`），支持按场景分层的 Profile 及只读 Resources / Prompts：

MCP 默认隐藏本地专属来源和主题。仅在信任本地 MCP 客户端时，才在 Vault 配置中设置 `privacy.mcp_expose_local_only = true`，允许该客户端读取本地资料。使用远端模型或对外分享需要独立授权，TransFolio 仍将仅本地的模型请求限制在本机回环端点。

在 `bridge` Profile 中，`wiki_feed_sync` 会拒绝 `with_digest`、`digest_backend` 和 `max_digests`。MCP 也会阻止配置或调用自定义 `command` 自动整理稿后端；请改用本地 `folio` CLI 配置和运行。

| Profile | 默认适用客户端 | 工具数 | 包含能力 |
| --- | --- | --- | --- |
| `bridge` | `codex`、`claude-code`、`folio agent` | 7 | 宿主机联网桥接工具（`wiki_capture`、`wiki_discover_papers`、`wiki_list_episodes`、`wiki_feed_*`、`wiki_asr_status`），本地 Vault 工作流交由 Skills + CLI 执行 |
| `reader` | `claude-desktop`、`cursor`、`windsurf` | 9 | `wiki_topics`、`wiki_search`、`wiki_show`、`wiki_read_evidence`、`wiki_sources`、`wiki_status`、`wiki_lint`、`wiki_discover_papers`、`wiki_capture`，以及只读 Resources 和 Prompts。其中只有 `wiki_capture` 会写入 Vault。 |
| `full` | 直接运行 `folio mcp` | 27 | 论文发现、采集、订阅、定时同步、整理稿和译文校验、准备、审阅、提案、状态、体检与恢复 |

运行以下命令生成可直接粘贴的客户端配置；追加 `--uvx` 可直接通过 PyPI 启动而无需本地克隆仓库：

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
<summary><strong>每日/每周简报与可选本地认知加工算子</strong></summary>

两种自主模式下，`folio briefing [show]` 和 Web 的 `GET /api/briefing` 都默认只读。Web GET 即使收到旧参数 `auto_build=1` 也只读。缺刊时可显式执行 `folio briefing show --auto-build`、`folio briefing build`，或点击 Web 的构建按钮。用 `--period daily|weekly`、`--date YYYY-MM-DD` 或 `--week YYYY-Www` 选刊，查看时可用 `--show-skipped` 显示跳过条目，或用 `--human` 在终端阅读。简报可汇总最近的 Wiki 提交并标出 `needs_review` 项。

运行 `folio briefing build` 生成指定期数，日报写入 `briefings/daily/YYYY-MM-DD.md`，周报写入 `briefings/weekly/YYYY-Www.md`（往期归档见 `briefings/_index.md`）。**全程无需本地 LLM**：成刊会自动收录带有宿主 Agent 评分（`folio triage <id> --record <json>`）、已产出 `digest.md` / `polished.md` 整理稿或本地 `skim` 卡片的来源；传入 `--include-captured` 还可将当日刚采集尚未初筛的原文一并纳入。`--force` 用于重算，`--rerender-only` 从本地固定快照直接确定性重排。

**可选本地认知加工算子**（仅在严格 `local_only` / 离线批处理且配置了本机回环模型时使用）：
- `folio skim <source_id> [--local] [--force] [--refresh] [--stale-model]`：生成结构化速览卡片（`card.json` + `skim.md`）
- `folio translate <source_id> [--mode full|bilingual] [--local] [--force]`：生成独立全文或双语对照译文
- `folio polish <source_id> [--version <ver>] [--mode full|bilingual] [--force] [--human]`：按段锚定时间戳与说话人生成精炼稿（`polished.md` + `polish_validation.json`，保留人工编辑并仅重跑未通过段落）
- `folio digest <source_id> [--depth deep|skim] [--local] [--backend auto|local|codex|claude|command] [--force]`：生成分层深读稿
- `folio triage <source_id> [source_id ...] [--version <ver>] [--force] [--record <json|->] [--model-id <id>] [--human]`：本地模型评分，或通过 `--record` 直接落盘宿主 Agent 评分

</details>

<details>
<summary><strong>可选本地模型运行时（严格 <code>local_only</code> 离线自动化时启用）</strong></summary>

```bash
folio model detect --human
folio model setup --preset auto --human
folio model configure --slot chat --endpoint http://127.0.0.1:8000/v1 --model MODEL
folio model status --human
```

探测默认只读，只有传入 `--apply` 才会写入配置。setup 不会下载模型权重；API 密钥通过 `--api-key-env` 指定环境变量名。

</details>

<details>
<summary><strong>CLI 速查、自动化调度与常见错误处理</strong></summary>

以下命令均会自动识别当前 Vault（来自当前/上级 Vault 目录、`TRANSFOLIO_VAULT`、全局默认 `~/.config/transfolio/config.json` 或 `./vault`），日常无需重复写 `--vault`；只有切换到其他 Vault 时才需要传入 `--vault <path>`。

#### 常用工作流命令

```bash
# 无状态搜集并过滤高质量主题论文（零 API Key）
folio discover "JEPA" --categories cs.CV,cs.LG,cs.AI,cs.RO --sort hybrid --exclude ultrasound,equities,plasma,sketch --human
folio discover "JEPA" --sort citations --since 2023 --min-citations 200 --human

# 采集、导入、落盘宿主 Agent 评分与稿件校验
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

# 准备、封存、审阅、发布与 Dreaming
folio prepare local-inference --source "$PAPER_ID" --source "$PODCAST_ID" --title "本地推理"
folio seal "$RUN_ID" library/draft.md --summary library/changes.md --model-id "$MODEL_ID"
folio review "$PROPOSAL_ID" --human
folio amend "$PROPOSAL_ID" --revision 1 library/revised.md --summary library/changes.md
folio publish "$PROPOSAL_ID" --revision 2 --seal "$REVISION_2_SEAL"
folio prepare local-inference --dream --source "$CHALLENGE_ID"
folio dream scan --human
folio dream run --dry-run --human

# 只读查询、体检与恢复
folio status --human
folio topics --human
folio search "量化 批大小" --limit 5 --human
folio show local-inference --human
folio lint
folio revert "$PUBLISHED_COMMIT" --reason "恢复到修订前的结论"
folio recover
```

`folio lint` 只读检查已提交的 wiki 页面，找出链接问题、过期内容、相对日期、页面膨胀和索引超限（200 行 / 25 KB 热索引预算），并给出修复建议。MCP 的 `reader` 和 `full` Profile 支持 `wiki_lint`，`bridge` 可通过 `folio lint` 执行相同检查。

`folio validate-digest` 和 `full` MCP profile 的 `wiki_validate_digest` 会读取整理稿 YAML frontmatter 中的 `depth`，缺省使用 `deep`。CLI 可用 `--depth skim`，MCP 参数可用 `"depth": "skim"`，校验 frontmatter、原文链接、摘要和导航；`deep` 会按来源类型执行完整校验。

对固定来源版本做完整翻译时，在整理稿旁撰写 `translation.md`。用 `translation_mode: full` 撰写完整目标语言译文，或用 `translation_mode: bilingual` 逐段对照原文与译文。`folio validate-translation` 从 frontmatter 读取模式，也可传 `--mode full` 或 `--mode bilingual`。`full` MCP profile 提供 `wiki_validate_translation`，`bridge` 和 `reader` 可使用 CLI。校验报告 `translation_validation.json` 与译文同目录。排版与修复步骤见 [digest 技能说明](skills/digest/SKILL.md#write-and-validate-a-standalone-translation)。

整理稿默认使用标准 Markdown 相对链接。偏好 Obsidian 双链时，在 Vault 的 `.knowledge-wiki/config.json` 中设置 `"link_style": "obsidian_wikilink"`。校验器兼容两种链接。可在 `.knowledge-wiki/glossary.json` 中提供拼写纠正和翻译时保留的术语，例如 `{"terms": {"Black well": "Blackwell"}, "whitelist": ["Blackwell"]}`。

在未发布源码中，自动精读交给外部执行器时，Vault 的全局词表留在本机。每次生成使用独立的临时工作区。TransFolio 会过滤含本机文件引用的文本字段，待发送的证据若仍含此类引用，则阻止外部执行。校验重试沿用该来源版本的同一套受限输入。使用 0.1.4 时，如果词表含私密术语，请仅在本机精读。

在未发布源码中，仅本地来源使用 `folio digest <source-id> --backend auto` 时走本机模型。私密资料的速览、翻译和深读仅使用本机回环端点，显式指定 `--local` 或 `--backend local` 同样如此。本机模型不可用时不会回落到云端，可用 `folio evidence <source-id>` 查看原文，或用 `folio model detect --apply` 配置本机模型。

在未发布源码中，专题综合、Dreaming 和问答仅向模型提供相关专题上下文和所需的来源版本、字段或片段。TransFolio 在发送前核查整份请求。只要纳入的材料含有仅本地内容，包括旧绑定版本或专题历史，整份请求就限定在本机回环模型。本机模型不可用时，仍可在本地查阅证据。

#### 确认写入本地 Wiki（未发布源码）

新建 Vault 和缺少自主模式设置的 Vault 默认采用 `supervised`，现有模式设置照旧。`folio seal`、`folio amend`、`folio synthesize` 和 `folio dream run` 产生的已核验提案默认等待批准。`autonomous` 模式下，使用 `--publish` 或 Web 的写入选项，授权当次写入本地 `wiki/` 与 Git。`synthesize` 和 `dream run` 仍支持 `--no-publish`，将提案留待批准。

采集与导入会保存资料。模型调用使用所选后端，外部推理可能产生费用。写入本地 Wiki 与公开上网分别需要授权。待批准提案留在审阅队列。带 Git 提交且标记为 `needs_review` 的更新已写入，需要复核。撤回时先核对将恢复的版本，再批准 `folio revert` 生成的提案，记录一笔反向提交。

#### 预览与执行 Dreaming（未发布源码）

`folio dream scan` 和 `folio dream run --dry-run` 默认按规则预览候选，零模型调用、零 Vault 写入。加上 `--ai-router` 可进行只读语义预览，模型比较最多 40 个已发布专题和 30 个近期来源的元数据，包括标题、标签、摘要和来源绑定。用 `--backend` 选择 `auto`、`pi`、`api` 或 `local`，外部推理可能产生费用。

实际执行 `folio dream run` 时使用已保存的语义路由设置，默认开启。可用 `folio dream config --ai-router` 或 `folio dream config --no-ai-router` 修改，也可为单次运行覆盖。传入 `--no-ai-router` 后按规则选出候选，生成内容仍可能调用模型。若要在成功写入 Wiki 后刷新今日简报，请为当次运行另加 `--build-briefing` 或勾选 Web 的简报选项。

CLI 的 `folio dream run --force` 跳过每日专题上限和专题冷却期，仍受单次上限、启用开关、隐私规则、Vault 写入检查和并发限制约束。Web 界面的普通执行与单专题执行均遵守配置的预算和冷却期。实际执行 Dreaming 时，每次发送模型请求前都会重查执行限制，包括协议回退与重试时的请求。

#### 订阅公司投资者关系源

在已配置的 Vault 中订阅公司的公开 RSS/Atom 源并浏览近期条目。以下以 NVIDIA Newsroom 为例。

```bash
IR_FEED='https://nvidianews.nvidia.com/cats/press_release.xml'
folio feed add "$IR_FEED"
folio episodes "$IR_FEED"
```

从 `data.items` 选择条目。带有 `episode_hint` 的条目，用返回的值执行 `folio capture "$IR_FEED" --episode "<episode-hint>"`。如果业绩公告或申报文件提供直达 `url`，用该地址执行 `folio capture "<item-url>"`。

预览和采集结果里的 `earnings_context` 会在有据可查时提供公司、股票代码、财务期间、事件类型和发布日期等信息。采集后，这些信息也会保存在来源的 `metadata.json` 中。

用 `feed add` 返回的 `data.subscription.sub_id` 执行 `folio feed check "<sub-id>"` 查看新条目。核对后可加上 `--mark-seen`，将本批条目标记为已读。

要区分 RSS 同名节目，可将 `feed check` 返回的完整 `guid` 作为 `--episode "<guid>"` 的参数，与该条目的 Feed 地址一起使用。如果旧版同步把某期标成已读却没有保存，也可以用这个方法手动补采。

#### 订阅自动同步与定时调度

可用 B 站空间 URL 订阅公开投稿，并用 `--rss-fallback` 设置公开 RSS 镜像。同步时若原生发现遇平台限制，当前订阅暂停原生请求 30 分钟，期间可读取已配置的 RSS 镜像。自动采集的默认时长门槛是 300 秒。

Apple Podcasts 可用 `--region CC` 设置回退地区。查询按 URL 地区码、配置地区、`us` 的顺序处理空结果。解析成功后，同步优先读取节目的公开 RSS；若托管源站 RSS 拦截请求（例如返回 HTTP 403），会自动回退到 Apple iTunes 节目目录。两个选项均可用 `folio feed policy <sub-id>` 修改。

```bash
folio feed add "https://space.bilibili.com/<mid>" --rss-fallback "$PUBLIC_RSS_URL"
folio feed add "$APPLE_PODCAST_URL" --region jp
```

通过 `folio feed add` 或 `folio feed policy` 为同一节目的 YouTube 或 B 站频道和播客设置相同的 `--show-group ID`。同名订阅会提示关联，确认后再设置。同步时优先复用已有证据，视频字幕不可用时可回落到匹配的播客 RSS。

`skim` 和 `digest` 订阅会先用本地模型筛选完整的 arXiv Atom 摘要，再采集入围论文的全文。`capture` 可直接采集原文。

将 Markdown 或 HTML 导出文件保存到 `notes/clippings/`。未指定订阅的 `folio feed sync` 会一并导入新剪藏，标记为仅本地证据。运行 `folio feed sync --clippings-only` 可离线导入，原件保留在原处。相同内容改名后仍只导入一次。追加 `--dry-run` 可预览，Vault 文件保持原样。

`notify` 记录发现，`capture` 保存原文，`skim` 额外通过本机回环端点执行初筛和经校验的速览。`digest` 仅在全局已启用、订阅为 `digest`、本轮显式传入 `--with-digest` 且初筛推荐精读时生成深读稿。仅本地证据只发往本机回环端点，正式 `wiki/` 发布需人工审阅。

在未发布源码中，`folio feed sync --dream --dry-run` 可联网查询订阅，Dreaming 按规则预览，全程零模型调用、零 Vault 写入。实际同步时，`--dream` 可将专题内容和证据交给模型，为规则候选生成内容。`--dream-ai-router` 需要在订阅同步时搭配 `--dream`，会额外将专题和来源元数据发往 `--dream-backend` 选定的后端。试运行启用该选项时，推理也可能产生费用。

CLI 同步先采集可直接获取的证据，再批量转录，随后集中初筛和速览。源站条目滚出或本地模型离线时，待办保留供下次恢复。同步执行 15 GB 磁盘守卫、ASR 分钟限额和 `runtime.max_local_llm_tasks_per_run`（默认 30）。运行记录在 `sync-state.json` 保留 14 天，`folio doctor` 会提示连败或长期未成功的订阅。

传入 `--build-briefing` 可用既有证据和元数据更新日刊以及到期周刊，无需模型。时间窗关闭后，已完成条目仍可成刊。`briefing.weekly_day` 使用英文星期名，默认 `sunday`。既有 `inbox/feed-updates.md` 仍可阅读，MCP 同步继续生成旧式报告。

自动精读在包含该来源版本的临时工作区中运行。自定义命令的工作目录和 `{vault}` 均指向该工作区。校验失败后可修复一次，通过的精读稿及校验报告会写回 `library/`。

```bash
# 免费夜间采集 + 本地 ASR（macOS launchd）
folio feed policy "$SUB_ID" --mode skim --auto-since 2026-01-01
folio feed sync "$SUB_ID" --dry-run --build-briefing --window 00:00-06:00 --include-backfill --ac-only --asr qwen3-asr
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
| `--version` / `-V` | 输出当前 `folio` CLI 版本号 |
| `init` | `[vault] [--attachments <dir>] [--preferred-language <lang>] [--autonomy autonomous\|supervised]`（默认 `./vault` 和系统语言，未发布源码默认采用 `supervised`） |
| `setup` | `[--yes] [--uninstall] [--preferred-language <lang>]`（6 步交互式向导：支持回退、Agent Skills + MCP、Vault 初始化与默认路径持久化、语言与可选 ASR） |
| `config` | `[--preferred-language <lang>] [--autonomy autonomous\|supervised]`（查看或修改 Vault 常用语言与自主权模式） |
| `doctor` | `[--bin-dir <dir>] [--human]`（只读离线体检与当前 Vault ASR 状态检查） |
| `update` | `[--check] [--remote <name>] [--branch <name>] [--skip-deps\|--sync-deps] [--bin-dir <dir>] [--human]`（安全检查或更新 TransFolio） |
| `discover` | `<query> [--sort hybrid\|citations\|recent\|relevance] [--categories ...] [--since YYYY] [--min-citations N] [--venue-only] [--with-code] [--exclude ...] [--include-flagged] [--limit N] [--human]`（只读双轨主题论文发现与质量过滤） |
| `capture` | `<url-or-pdf> [--asr <auto\|none\|qwen3-asr\|whisper>] [--asr-endpoint <url>] [--lang <tag>] [--download-media] [--episode <hint>]` |
| `import` | `<path> --kind <paper\|transcript\|article> [--title <title>] [--source-id <id>] [--url <url>] [--lang <tag>] [--public-safe\|--local-only]` |
| `sources` / `evidence` | 列出已登记来源 / 分窗查看带行号的 `evidence.md`（`--start-line`、`--max-lines`） |
| `episodes` | `<url> [--limit <n>] [--include-shorts]`（只读查看频道、播放列表、播客或公司 IR 源的近期条目，YouTube 默认过滤 Shorts 与 `<= 3 分钟` 短视频，含采集状态与财报上下文） |
| `triage` | `<source-id>… [--record <json\|->] [--model-id <id>] [--version <ver>] [--force] [--human]`（零本地 LLM 落盘宿主 Agent 评分，或执行本地模型评分） |
| `briefing` | `[show\|build] [--period daily\|weekly] [--date YYYY-MM-DD] [--week YYYY-Www] [--auto-build] [--show-skipped] [--include-captured] [--force\|--rerender-only] [--human]` |
| `feed` | `add` / `policy` / `sync [--dry-run] [--dream [--dream-ai-router] [--dream-backend <后端>]] [--with-digest] [--build-briefing]` / `digest-config` / `schedule {install,status,uninstall,print-config <systemd\|cron>}` / `list` / `check` / `remove` |
| `asr` | `setup` / `configure` / `start` / `restart` / `status` / `watch` / `logs` / `stop` / `disable` |
| `validate-digest` | `<source-id> <digest.md> [--version <version>] [--depth skim\|deep]` |
| `validate-translation` | `<source-id> <translation.md> [--version <version>] [--mode full\|bilingual]` |
| `skim` / `translate` / `digest` / `polish` | 可选本地加工算子（`--mode`、`--depth`、`--force`、`--human`，速览、翻译和深读支持 `--local`） |
| `model` | `detect` / `setup` / `configure [--provider openai_compatible\|anthropic\|gemini]` / `status`（本地 oMLX/Ollama 与云端强模型槽位配置） |
| `dream` | `scan [--ai-router]` / `run [--dry-run] [--ai-router\|--no-ai-router] [--publish\|--no-publish] [--build-briefing]` / `config` |
| `synthesize` | `<topic> --source <id>… --title <title> [--backend auto\|pi\|api\|local] [--publish\|--no-publish]`（起草并核验专题页） |
| `prepare` | `<topic> [--title <title>] [--source <id>]… [--dream [--remove-source <id>]…]` |
| `seal` / `amend` | 封存候选页（`<run-id> <candidate.md> --summary <summary.md> [--publish]`）或修订待审提案。在 `autonomous` 模式下，`--publish` 授权本次在引文核验通过后写入本地 Wiki 并提交 Git。 |
| `review` / `proposals` | 查看审阅卡片（`--human`）/ 列出提案（`--status pending\|published\|rejected\|superseded\|all`） |
| `publish` / `reject` / `revert` | 批准发布（`--revision <n> --seal <sha256>`）、拒绝或创建撤回提案 |
| `recover` | 自动恢复中断的发布事务 |
| `status` / `topics` / `search` / `show` / `lint` | 严格只读的 Vault 总览、正式知识查询与全库体检 |
| `mcp` | 运行本地 stdio MCP 服务；`--profile bridge\|reader\|full`、`--print-config <client>`、`--uvx` |
| `demo` | `[path] [--force] [--human]`（创建合成演示 Vault） |
| `agent` | `[--tool auto\|codex\|claude] [--mcp-profile bridge\|reader\|full] [--dry-run] [-- <args>...]` |

#### 常见错误码与处理

| 错误码 | 处理方式 |
| --- | --- |
| `VAULT_NOT_INITIALIZED` | 进入 Vault 目录运行、设置 `TRANSFOLIO_VAULT`、传入 `--vault <path>`，或让 AI 助手帮你初始化 Vault。 |
| `UNSUPPORTED_VAULT_VERSION` | 该 Vault 使用了高于当前 CLI 支持范围的格式版本；请先运行 `folio update`（或升级 `transfolio`）后再重试。 |
| `GIT_AUTHOR_MISSING` | 让 AI 助手自动配置 Vault 提交作者信息（或重新运行 `./install.sh` 引导设置）。 |
| `ADAPTER_UNSUPPORTED` / `FETCH_FAILED` | 查看 `stage`、`failure_category` 和 `repair_hints`，核对链接或改用 `folio import` 导入本地文件。 |
| `ASR_UNAVAILABLE` / `ASR_FAILED` | 启动本地 ASR（`folio asr start`）或用相同 `--source-id` 导入已有转录文本。 |
| `MODEL_UNAVAILABLE` / `MODEL_FAILED` | 检查接口地址和模型，运行 `folio model detect --human` 并配置可访问的模型槽位。 |
| `PRIVACY_BLOCKED` | 本地专属来源仅使用 loopback 模型端点；向已发布的公开主题添加此类来源前，使用 `--promote-topic-local-only`。 |
| `RESOURCE_GUARD_BLOCKED` | 清理磁盘空间或缩小 oMLX 缓存后再运行本地多模态任务。 |
| `MISSING_SEGMENT` / `BROKEN_LINK` / `OVER_COMPRESSED` / `UNTRANSLATED_DIGEST` | 按 `validation.json` 或 `translation_validation.json` 中的 `repair_hints` 修复稿件，再用对应的 `validate-digest` 或 `validate-translation` 重新校验。 |
| `QUOTE_NOT_FOUND` | 从 `repair_hints.closest_lines` 回查原文精确措辞；证据消失时修订或撤下对应论断。 |
| `STALE_BASELINE` / `SEAL_MISMATCH` | 基于最新基线重新 `prepare`、封存并审批新修订。 |
| `LOCK_TIMEOUT` | 等待当前 Vault 的其他写操作完成后重试。 |
| `GIT_DIRTY_CONFLICT` | 运行 `folio recover`（或让 AI 助手检查并恢复 `wiki/` 下误手动编辑的文件）。 |

</details>

<details>
<summary><strong>贡献者指南：离线单测与 Benchmark v1</strong></summary>

运行完整离线单元测试（**547** 项单测，零外部 API 调用），以及不可变基准 Benchmark v1 的全部 **6 项任务**。

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

[Benchmark v1](benchmarks/v1/manifest.json) 会校验五份公开安全合成 fixture 的 SHA-256 完整性并执行六个确定性任务（整理稿覆盖率、逐字封存与虚构引文拦截、Dreaming 边界/漂移/无变更检测与只读问答不变量；撤回流程由离线单元测试覆盖）。评测模型输出：

```bash
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode submissions \
  --submissions /path/to/model-outputs --model-id qwen3.5-9b-4bit --out /tmp/scorecard.json
```

格式详见 [tasks](benchmarks/v1/tasks/)、[reference](benchmarks/v1/reference/)、[CONTRIBUTING.md](./CONTRIBUTING.md) 与[验收手册](docs/acceptance-runbook.md)。

</details>

---

## 诚实边界与已知限制

`seal` 确定性核验已列引文的原文匹配、来源版本与行号/时间戳锚点；论断推论是否成立、适用条件是否完整仍由人工在审稿单中把关。Vault 文件与本地托管 ASR 默认全部留在本地；仅当你主动连接外部云端模型宿主（如 Codex / Claude）或远端兼容 ASR 接口时，对应文本或音频才会发往你指定的服务。核心使用 POSIX `fcntl` 文件锁（包括 Windows 上的 WSL）；内置调度器优先支持 macOS，而 `feed sync` CLI 可跨平台运行。正式 `wiki/` 内容使用支持中文无空格分词的确定性关键词检索，不采用不透明的向量嵌入。参见 [Benchmark v1 报告](docs/benchmark-v1-report.md)、[适配器开发指南](docs/writing-an-adapter.md) 和[演示录制指南](docs/demo-recording-guide.md)。

## 开源许可

本项目以 [Apache License 2.0](./LICENSE) 开源发布。核心可信引擎（引文硬校验 `seal`、Dreaming 演化检测、`folio lint`、Git 原子发布/撤回、本地 MCP 与离线 Benchmark）永久保持开源。

---

*谨以此项目纪念 Chuan。*
