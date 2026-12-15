# TransFolio 真实数据全功能与产品生命周期验收手册

本手册用于对 **TransFolio（`folio` CLI + 4 个 Agent Skills + 分级 MCP）** 进行端到端、全生命周期的真实数据验收，覆盖从 **Day-0 首次安装 → 多源采集与异常恢复 → 精读/译稿/润色 → 确定性引文门控与 Dreaming 演化 → 日常问答/订阅/简报/隐私红线 → 升级、零锁定迁移与卸载** 的完整用户旅程。

> **架构验收原则**：主路径面向 **Codex / Claude Code / Pi** 等宿主 Agent 用户，**默认全程 0 本地语言模型（Local LLM）门槛**——由宿主 Agent 承担阅读理解与写作，`folio` 负责确定性采集、证据锚定、`seal` 逐字核验、Dreaming 漂移检测、Git 原子事务、隐私护栏及可选本地 ASR。本地小模型仅作为 `local_only` 严格离线场景的独立选测模块。

---

## 一、测试前置与 7 份真实数据准备（D1–D7）

新建一个与个人日常库完全隔离的试用 Vault 目录（例如 `~/transfolio-real-dogfood-vault`），并在 Obsidian 中通过「打开文件夹作为仓库」打开该目录。

准备以下 7 份真实数据（不依赖合成 Fixture）：

| 编号 | 真实数据类型 | 选型标准 | 推荐公开参考示例 |
| --- | --- | --- | --- |
| **D1** | **英文论文（arXiv）** | 1 篇含明确量化指标与实验条件的真实论文 | `https://arxiv.org/abs/2306.00978`（AWQ 4-bit 量化） |
| **D2** | **长音频/视频（播客 / YouTube / B 站）** | 1 个真实播客 RSS 或长视频（优先覆盖选集、字幕与本地 ASR 路径） | `https://www.localfirst.fm/feed.xml` / YouTube 公开讲座 / B 站公开视频 |
| **D3** | **真实网页（含跳转与反爬）** | 1 篇带 HTML `meta-refresh` 重定向的长文 + 1 个反爬/登录墙链接 | `https://www.inkandswitch.com/local-first/` + 微信/X 链接 |
| **D4** | **公司财报 / IR 源** | 1 个真实公开公司投资者关系 RSS 或财报 PDF | `https://nvidianews.nvidia.com/releases.xml` |
| **D5** | **限定/挑战 D1 结论的资料** | 1 篇实证限定或反驳 **D1** 某条结论的新论文或技术报告 | `https://arxiv.org/abs/2404.14047`（量化评估与退化边界） |
| **D6** | **本地保密文件（`local_only`）** | 1 份本地 PDF 或会议纪要 Markdown，内埋唯一哨兵词 `SENTINEL_PRIVATE_9482` | 本地新建加密隔离测试稿 |
| **D7** | **研究主题论文搜集与过滤（JEPA 专题）** | 1 个跨“奠基高引 + 前沿预印本 + 噪音干扰”的真实 AI 研究主题 | 主题词 `JEPA`（`cs.CV,cs.LG,cs.AI,cs.RO`），目标同时召回奠基论文（I-JEPA `2301.08243` / V-JEPA `2404.08471` / V-JEPA 2 `2506.09985` / LeJEPA `2511.08544`）与最新前沿论文，并过滤跨域/标记噪音 |

---

## 二、全生命周期 6 阶段验证清单（19 项检查点）

### Stage 0：陌生人 Day-0 冷启动与安装（Onboarding）

| 编号 | 操作步骤 | 通过标准与留档证据 |
| --- | --- | --- |
| **L0-1** | 在干净终端执行 `uvx --from transfolio folio demo --human`，在 Obsidian 打开生成的 Demo Vault | 无需预装依赖即可跑通；`START_HERE.md` 与 `wiki/_index.md` 相对双链在 Obsidian 中全部可打开 |
| **L0-2** | 执行 `./install.sh` 或 `folio setup --yes`，随后运行 `folio --version`、`folio -V`、`folio doctor --human` 与 `folio init <vault> --preferred-language zh-CN --human` | 版本号正确输出；`doctor` 显示 Python/Git/Obsidian 状态、4 个 Skills（`capture`/`briefing`/`digest`/`llm-wiki`）软链与 MCP 客户端状态；检测到 `codex`/`claude`/`pi` CLI 时即使 `skills/` 目录尚不存在也会自动创建并建链；新 Vault 含初始 Git commit、Vault v2 配置与 `START_HERE.md` |
| **L0-3** | `cd <vault>/wiki` 后不传 `--vault` 直接运行 `folio status --human` | 向上自动发现父目录 Vault 根路径并输出正确状态 |

### Stage 1：真实多源采集、沙箱降级与异常恢复（Capture & Recovery）

| 编号 | 操作步骤 | 通过标准与留档证据 |
| --- | --- | --- |
| **L1-1** | 在 Codex / Claude Code 中**不提供 URL**，仅口述 D1 论文名或 D2 节目名要求采集 | 触发 `capture` Skill，先检索公开权威源并展示候选确认卡；等待用户确认编号后再采集 |
| **L1-2** | 依次采集 **D1–D4**（含 `folio episodes` 选集与至少 1 个 B 站/YouTube 链接），用 `folio import` 导入 **D6**；再对 **D1** 重复采集一次 | 各信源命中正确适配器并生成 `sources/<id>/<ver>/evidence.md`；**D3** 自动跟跳 `meta-refresh` 且无 `PySocks` 警告；**D6** 自动标为 `privacy_scope: local_only`；重采 **D1** 返回 `reused: true` 且版本与 SHA-256 幂等 |
| **L1-3** | ① 在断网沙箱会话尝试采集并观察降级路径；② 对无发布方字幕的播客/音频测试 `ASR_UNAVAILABLE` 提示与托管 ASR（或中断分片后重跑同命令续传） | ① 断网时返回 `network_restricted: true` 与宿主机 MCP 降级指引，或直接通过 `bridge` MCP 成功采集；② 缺 ASR 时登记 `partial_*` 并给出可执行 `repair_hints`，配置 ASR 或断点续跑后恢复为 `ready` |
| **L1-4** | 输入 1 个反爬/登录墙 URL（如微信或需登录网页），按返回的 `fallback_command` 另存本地文本并用 `folio import --source-id <原ID>` 回填 | 失败时返回精准 `failure_category` 与 `fallback_command`；回填后同一 `source_id` 转为 `ready` |
| **L1-5** | **主题论文搜集与高质量过滤（D7 · JEPA）**：① 执行 `folio discover "JEPA" --categories cs.CV,cs.LG,cs.AI,cs.RO --sort hybrid --exclude ultrasound,equities,plasma,sketch --limit 12 --human`（及 MCP `wiki_discover_papers`）；② 校验 `--venue-only` / `--min-citations` 过滤与 `admin_flagged` 自动剔除；③ 挑选高分候选执行 `folio capture` 并通过 `folio triage <id> --record <json>` 落盘宿主 Agent 评分（0 本地 LLM）；④ 编入专题页 `jepa-world-models` 完成核验发布 | ① 双轨召回奠基高引（`LANDMARK`）+ 前沿论文，同时输出 `filtered_out_reasons`；② arXiv 标题/摘要限定查询与排除词有效剔除 PDE/超声/股市/文本重叠标记噪音；③ `triage.json` 写入且自动更新 `library/_index.md`；④ `jepa-world-models` 逐字引证封存并原子发布 |

### Stage 2：精读、双语译稿与播客润色（Digest · Translate · Polish）

| 编号 | 操作步骤 | 通过标准与留档证据 |
| --- | --- | --- |
| **L2-1** | 使用 `folio evidence <id> --human` 查行号，按 `digest` Skill 针对 **D1**（论文）与 **D4**（财报）撰写中文 `digest.md`，运行 `folio validate-digest` | `evidence --human` 仅输出一次带行号正文；`validate-digest` 拦截断链/缺 OKF 字段/漏段并给出 `expected_format`，修正后返回 `valid: true` 且 Obsidian 相对链接可直达原文 |
| **L2-2** | 按 `digest` Skill 对 **D3** 或 **D2** 撰写独立双语对照 `translation.md`，运行 `folio validate-translation` | 双语段落配对、目标语言占比、证据回链与 OKF frontmatter 全部校验通过 |
| **L2-3** | 在 `.knowledge-wiki/glossary.json` 添加自定义术语，对 **D2** 转录产出 `polished.md` 并执行 `validate_polish` | 说话人标签稳定、时间戳连续无重叠、术语拼写符合词表、非原文补充标注 `〔来自 Shownotes 补充〕` |

### Stage 3：确定性引文门控、人工审稿与 Dreaming 演化（Trust Kernel & Dreaming）

| 编号 | 操作步骤 | 通过标准与留档证据 |
| --- | --- | --- |
| **L3-1** | 对 **D1 + D2**（故意重复传一次相同 `--source`）执行 `prepare`；在候选页中**故意改错 1 位数字**后执行 `folio seal`；恢复逐字摘录后再 `seal` | 快照自动去重；篡改稿必报 `QUOTE_NOT_FOUND` 与 `closest_lines`，`wiki/` 和 Git HEAD 零变动；修正稿生成 `seal_sha256` 与 `reviews/<id>/1/review.md`，发布前 `topics`/`search`/`show` 均不可见待审稿 |
| **L3-2** | 用 `folio review --human` 核对审稿卡；用 `folio amend` 生成 r2；先故意用 **r1 的 seal** 调 `publish`，再用 **r2 真 seal** 调 `publish`；另封存一份候选页并 `reject` | r1 状态变为 `superseded`；错 seal 报 `SEAL_MISMATCH`；真 seal 原子提交 Git 并更新 `wiki/_index.md`；`reject` 后正式目录与 HEAD 不受影响 |
| **L3-3** | 引入 **D5** 对同一主题跑 `prepare --dream --source <D5>` 修订并发布；在 Vault 独立副本上分别制造**原文插段、删句、移源、移走证据文件、并发改 HEAD** 5 种场景 | Dreaming 正确将旧结论补充适用边界；5 种漂移/并发场景分别精准返回 `ANCHOR_SHIFTED`、`QUOTE_MISSING`、`SOURCE_REMOVED`、`SOURCE_UNAVAILABLE`、`STALE_BASELINE` |
| **L3-4** | 对 Dreaming 发布提交执行 `folio revert → review → publish`；执行 `folio lint --human` 与 `folio recover` | 撤回审批卡含明确提示，发布后正式页恢复旧版且 Git 总提交数 `+1`（原提交仍可查）；`lint` 准确报告孤页/健康诊断；`recover` 无误报 |

### Stage 4：日常复利闭环（只读问答 · 订阅 · 简报 · 隐私红线）

| 编号 | 操作步骤 | 通过标准与留档证据 |
| --- | --- | --- |
| **L4-1** | **重开新会话**（挂载 `reader` MCP 或 CLI），问 1 个库内有证题 + 1 个刻意超范围缺口题；问答前后运行下方快照脚本比对 | 有证题附带精确来源与行号/时间戳；缺口题明确声明证据不足不编造；问答前后 Git HEAD 及 `wiki/`、`reviews/`、`.knowledge-wiki/topics/` 哈希 **100% 一致** |
| **L4-2** | `folio feed add --human` 订阅 1 个 arXiv 主题、1 个播客与 **D4** 公司 IR 源；测试 `folio feed list`、`folio feed check --mark-seen`、`folio feed sync --clippings-only`（在 `notes/clippings/` 放 1 篇剪藏）、`folio feed schedule print-config cron` 与 `folio briefing build [--include-captured] --human` / `folio briefing show --human` | `feed add --human` 输出紧凑编号列表且日期归一化为 `YYYY-MM-DD`；剪藏成功导入为 `local_only`；调度模板正常输出；零本地 LLM 模式下 `briefing build` 自动收录带宿主 Agent 评分（`triage --record`）或 `digest.md`/`polished.md` 的来源，且 `--include-captured` 可直接纳入当日已采集原文 |
| **L4-3** | 隐私与密钥红线演练（使用含 `SENTINEL_PRIVATE_9482` 的 **D6**）：① 试图将 D6 混入公开主题；② 通过 `reader` MCP 调 `wiki_sources` 和 `wiki_read_evidence`；③ `folio asr configure` 传入明文 `sk-...`；④ *（选测）*开启本地 oMLX 时对 D6 跑本地加工 | ① 报 `PRIVACY_BLOCKED`；② MCP `wiki_sources` 自动隐藏 D6 且直读报 `PRIVACY_BLOCKED`（哨兵词零泄露）；③ 拒存明文密钥；④ *（选测）*严格走 `127.0.0.1` 零出网 |

### Stage 5：持续运维、零锁定迁移与安全卸载（Day-30 Operations）

| 编号 | 操作步骤 | 通过标准与留档证据 |
| --- | --- | --- |
| **L5-1** | 执行 `folio update --check --human`；用当前版本读写由前一版本（如 PyPI `0.1.0` / `0.1.1`）初始化的 Vault 并跑 `folio lint` | 更新检查清晰可控；Vault v2 跨小版本完全向后兼容 |
| **L5-2** | 不运行任何 `folio` 进程，直接用 Obsidian、VS Code 或普通文本编辑器打开 Vault | 所有 `sources/`、`library/`、`briefings/`、`wiki/` 与 Git 历史脱离工具后 100% 可读可用 |
| **L5-3** | 在临时隔离空白 HOME 环境中执行 `folio setup --yes` / `folio setup --uninstall --yes`（或 `./install.sh`） | 安装时自动为已检测到的 Agent 创建缺失的 `skills/` 目录并建链；卸载仅移除命令入口、Skills 软链与 MCP 注册，用户 Vault、`notes/` 与附件目录 0 改动 |

---

## 三、只读问答前后零改动核验脚本

在 **L4-1** 问答前后各运行一次，将两次输出逐行 `diff`，结果必须完全为空：

```bash
git -C "$TRANSFOLIO_VAULT" rev-parse HEAD
python3 - "$TRANSFOLIO_VAULT" <<'PY'
import hashlib
import sys
from pathlib import Path

root = Path(sys.argv[1])
for folder in ("wiki", ".knowledge-wiki/topics", "reviews"):
    target = root / folder
    if not target.exists():
        continue
    for path in sorted(target.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_file():
            print(hashlib.sha256(path.read_bytes()).hexdigest(), relative)
        elif path.is_dir():
            print("directory", relative)
PY
```

---

## 四、问题归类与验收记录模板

实测中遇到的所有摩擦统一归入三个桶，避免在无关细节上发散：

- **Bucket A（发布阻断 Bug）**：安装失败、主流真实源采集失败、Skill 陷入死循环、数据/隐私泄露 → 立刻修复并补回归测试。
- **Bucket B（CLI / 文档体验打磨）**：`--human` 排版冗余、提示词措辞、参数默认值 → 汇总进下个补丁版。
- **Bucket C（桌面化产品需求信号）**：本质源于终端/环境配置、实时会议录音或多媒体交互的痛点 → 直接沉淀为桌面端高价值需求证据。

### 验收记录表

| 项目 | 记录 |
| --- | --- |
| 日期 / 操作者 / 提交 SHA | |
| 操作系统 / Python / Git / Obsidian | |
| 宿主 Agent 运行时与模型（Codex / Claude Code / Pi） | |
| ASR 配置（如有） / 本地 LLM（未启用或型号） | |
| 离线门控：`unittest` 数量 + `benchmarks/v1` 结果 | |

| 检查点 | 结果（PASS / FAIL / SKIP） | 关键证据（`source_id` / `seal` / commit / 错误码） | 归类（A / B / C）与备注 |
| --- | --- | --- | --- |
| L0-1 ~ L0-3 | | | |
| L1-1 ~ L1-5 | | | |
| L2-1 ~ L2-3 | | | |
| L3-1 ~ L3-4 | | | |
| L4-1 ~ L4-3 | | | |
| L5-1 ~ L5-3 | | | |
