# Knowledge Wiki M4 真实试用验收

在真实 Agent 和 Obsidian 中使用一篇公开 arXiv 论文、一集讨论同一问题的公开播客，以及一份能限定或挑战其中一条结论的资料。至少选一条可量化的结论，并能在论文及转录中定位对应的条件、指标或数据。为问答预备一个有证据的问题和一个故意超出资料范围的问题。

参考基准的合成资料用于回归验证。此手册记录实际来源、模型、审查与体验，可在不同运行时或 Phase 2 本地模型上用同一份快照重做比较。

## 准备

1. 按 [独立运行手册](../README.md) 启用 CLI、初始化专用试用 Vault，在 Obsidian 通过「打开文件夹作为仓库」打开它，并让 Agent 读取三个 `SKILL.md`。
2. 跑两个 Python 版本的测试与参考基准。保存退出码、scorecard 和当前项目源码版本。
3. 记录操作系统、Git、Python、Obsidian、Agent 运行时、实际模型配置。准备 ASR 或一份已知可用的带时间戳转录作为重试路径。
4. 保留每次采集的 `source_id`、`version`、`sha256`、`evidence_path` 和原始 URL。对真实资料先确认用途与可公开范围，再决定是否标记 `--public-safe`。
5. 完成 US-05 后，将包含两份公开来源的试用 Vault 分别复制到两个目录，供 US-08、US-09 各自独立使用。复制整个 Vault（含 `.git/` 和 `.knowledge-wiki/`），保留旧的证据快照，单独记录修改后的试验用版本。运行副本上的命令时，将 `--vault` 指向副本。

## 执行 US-01 至 US-10

| 编号 | 操作 | 通过条件与留档 |
| --- | --- | --- |
| US-01 | 将论文和播客 URL 分别交给 Agent。再试一个不支持的 URL，及一集没有发布者转录的节目。按 `repair_hints` 配置 ASR 或用同一 `--source-id` 导入转录后重试。 | 论文和播客命中对应适配器。不支持的 URL 返回 `ADAPTER_UNSUPPORTED`。缺转录和 ASR 时出现 `ASR_UNAVAILABLE`，部分状态已登记，重试后恢复为 `ready`。保存两次 JSON。 |
| US-02 | 在 Obsidian 打开 `evidence_path`；依据 `suggested_digest_path` 撰写整理稿并执行 `validate-digest`。对同一内容再次采集。 | 两个相对路径都可打开。播客时间戳、说话人和段落编号能回查，覆盖率为 100%，链接验证通过。重采响应为 `reused: true`，版本和 SHA-256 相同。 |
| US-03 | 以论文和播客 `--source` 执行 `prepare`，额外重复一次相同来源，制作双源稿并封存。发布前分别运行 `topics`、`search`、`show` 并打开 `wiki/_index.md`。 | 快照每个来源仅出现一次。新主题只出现在待审记录，正式查询和索引均无该主题。 |
| US-04 | 封存前先在试验稿的一条引文里故意改一个数字或词，运行 `seal`。恢复逐字摘录后再次封存，从审查笔记点击论文及转录证据。 | 篡改稿返回 `QUOTE_NOT_FOUND` 和 `repair_hints.closest_lines`。修正稿可封存，证据链接能打开，行号、时间戳及逐字引文一致。记录一条论文、一条播客引文。 |
| US-05 | `review` 核对 `proposal_id`、`revision`、`seal_sha256`。用 `amend` 生成 r2，再用 r1 的 seal 尝试签发 r2。人审通过后用 r2 的 seal 签发。另封存一份候选页并 `reject`。 | r2 有差异，r1 状态为 `superseded`。旧 seal 返回 `SEAL_MISMATCH`，正确 seal 发布成功。拒绝后已发布内容及 HEAD 保持一致。记录版本、seal 和发布提交。 |
| US-06 | 留一份待审稿以验证隔离。在新会话中用下方两种方式回答相同问题。Wiki 路径先查 `topics`、`search`、`show`，按需点击授权原文。 | 答案能定位正式页与原文，区分事实、推断和证据缺口。问答前后 HEAD、正式目录、来源关系及 `reviews/` 中文件字节一致。 |
| US-07 | 记录正式页和索引的 SHA-256。导入第三份资料，同一主题运行 `prepare --dream --source <id>`，修订候选稿并封存。经审查签发。 | 报 `revision_needed`，审查笔记含 Dreaming 漂移诊断。正式页说明旧结论的适用边界，三份来源均可回查。记录提交及更新前后结论。 |
| US-08 | 在试用副本把起始来源导出成 Markdown。保留一个原文版本，在新版头部插段并以原 `--source-id` 重新导入。下一版删除目标摘录并重导。将原正式页原样交给 `seal`。另用 `--remove-source` 移除一份来源，并将另一份的证据文件暂移到副本外的备用位置。 | 移行报告 `ANCHOR_SHIFTED` 与精确旧、新行号；删句报告 `QUOTE_MISSING`、邻近行且旧稿被拒。移除与文件缺失分别报告 `SOURCE_REMOVED`、`SOURCE_UNAVAILABLE`。所有证据不可用时返回 `needs_review`，正式页保持原样。完成后归还暂移的证据。 |
| US-09 | 在第二份试用副本导入第三份挑战资料，封存 Dreaming 稿但暂不签发，以相同参数再次准备。随后先签发另一个独立主题以改变 HEAD，再审查并尝试签发原待审稿。按新快照重新封存及修订。 | 返回 `reused_pending_proposal` 指向原审查；HEAD 变化后 `review` 出现 `stale: true`，签发返回 `STALE_BASELINE`。新封存及修订使用新 seal 并重新请用户审批。 |
| US-10 | 在原试用 Vault 对 US-07 生成的提交执行 `revert`、`review`、`publish`。该 Vault 中从 US-07 至此仅执行只读操作。 | 新提交的父提交是 Dreaming 发布提交，总提交数增加 1。主题页、关系和索引恢复至 US-07 前的状态，原提交仍可在 Git 历史中查询。 |

Dreaming 命令中，将 `<id>` 换为 `sources` 输出中的来源 ID。调整基线或证据后，保留旧版及旧审查记录。演练中断恢复时，先记录现场，再执行 `recover` 并核对 `finalized`、`rolled_back` 和当前 HEAD。

问答前后各运行一次以下命令，把输出保存到 Vault 外的验收记录，逐行比较。

```bash
git -C "$KW_VAULT" rev-parse HEAD
python3 - "$KW_VAULT" <<'PY'
import hashlib
import sys
from pathlib import Path

root = Path(sys.argv[1])
for folder in ("wiki", ".knowledge-wiki/topics", "reviews"):
    for path in sorted((root / folder).rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_file():
            print(hashlib.sha256(path.read_bytes()).hexdigest(), relative)
        elif path.is_dir():
            print("directory", relative)
PY
```

## 验收记录模板

### 环境与基线

| 字段 | 记录 |
| --- | --- |
| 日期、操作者、Vault 路径 | |
| 项目版本或提交、Vault 初始 HEAD | |
| 操作系统、Python 版本、Git 版本、Obsidian 版本 | |
| Agent 运行时及版本 | |
| 模型完整标识、量化版本（如适用）、推理后端及版本 | |
| 温度、上下文、随机种子（可用时）、提示配置 | |
| ASR 后端、模型、端点类型 | |
| 四项离线门控的退出码、测试数量、scorecard 路径 | |

### 资料快照

| 角色 | 标题及 canonical URL | 发行/采集日期或上游版本 | `source_id` / `version` | 规范化 evidence 的 SHA-256 | Obsidian 原文相对路径 |
| --- | --- | --- | --- | --- | --- |
| 论文 | | | | | |
| 播客 | | | | | |
| 限定/挑战资料 | | | | | |
| 移行版 | | | | | |
| 删句版 | | | | | |

### 引文回查

| 主题或审查页 | 引文 ID 与逐字摘录 | 可点击的 evidence 链接 | 旧/新起止行 | 转录段与起止时间 | Obsidian 实际打开结果 |
| --- | --- | --- | --- | --- | --- |
| 论文 | | | | 不适用 | |
| 播客 | | | | | |
| 限定/挑战资料 | | | | | |

### 逐项结果

| 编号 | 通过 / 失败 / 未执行 | CLI 错误码、输出或 Obsidian 路径 | 修订号、seal、Git 提交（适用时） | 备注 |
| --- | --- | --- | --- | --- |
| US-01 | | | | |
| US-02 | | | | |
| US-03 | | | | |
| US-04 | | | | |
| US-05 | | | | |
| US-06 | | | | |
| US-07 | | | | |
| US-08 | | | | |
| US-09 | | | | |
| US-10 | | | | |

### 原文直读与 Wiki 优先问答比较

固定来源的版本、问题措辞、模型和运行时设置，两种方式分别开新会话。原文直读从同版原文获取证据。Wiki 优先从正式索引进主题，按需回查同版原文。记录答案全文的位置、实际用时和读取量，缺少计量时填「不可测」。人工核验数字、适用条件和引文是否吻合，并核对缺证题是否明确说明缺口。

| 问题 | 路径 | 回答 / 记录位置 | 正式页与原文引文（含行号或时间戳） | 事实与适用条件正确？ | 推断与证据缺口处理 | 用时 / 读取量 | HEAD / 文件快照一致？ |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 已有证据的问题 | 原文直读 | | | | | | |
| 同题 | Wiki 优先 | | | | | | |
| 证据不足的问题 | 原文直读 | | | | | | |
| 同题 | Wiki 优先 | | | | | | |

### 用户接受结论

- 日期与确认人
- 接受 / 有条件接受 / 待补测
- 已确认的适用范围
- 待补项、重测条件及证据位置
- Phase 2 复测时沿用的 Vault 快照、问题与对应 scorecard
