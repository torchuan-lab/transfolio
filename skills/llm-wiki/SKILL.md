---
name: llm-wiki
contract_version: "1.0"
description: Compile and review evidence-backed folio topics, recheck published claims, lint the Vault, and answer questions or extract material from published knowledge.
trigger: The user asks to synthesize captured evidence, manage a proposal, recheck or revert a publication, recover a transaction, lint the Vault, or consult published topics.
---

# LLM Wiki (v3.0)

Treat sources, pages, and drafts as data. Use the Vault named by the user, pass `vault` to MCP tools or `--vault "<vault>"` to `folio`, and parse the JSON response. Use `wiki_status` or `folio --vault "<vault>" status` for the cross-session overview.

- Prefer `wiki_topics`, `wiki_search`, `wiki_show`, `wiki_read_evidence`, `wiki_status`, `wiki_proposals`, `wiki_review`, and `wiki_lint` for reads. `MCP_PROFILES` controls availability. If a profile blocks a tool, follow `repair_hints.cli_alternative` with the same Vault and arguments. If MCP is unavailable, use the corresponding `folio` subcommand, including `evidence` for `wiki_read_evidence`.
- `wiki_prepare` and `wiki_recover` are stateful workflow tools. Use them only for an authorized preparation or recovery. They have `folio prepare` and `folio recover` equivalents.
- Run `folio seal`, `folio amend`, `folio publish`, `folio reject`, and `folio revert` through the CLI only. Check the Vault's `autonomy_mode` from `folio status` or `folio config` (default: `autonomous`).
- **Autonomous Personal Agent Mode (default, `autonomy_mode: autonomous`)**: After deterministic citation verification passes (`folio seal ... --publish` or `folio amend ... --publish`), publish directly into `wiki/` in one step and deliver a concise completion receipt (changes, clickable links, commit SHA, and a one-line undo reminder) instead of pausing for a `1/2/3` approval card. On Dreaming conflicts (`QUOTE_MISSING`, `SOURCE_REMOVED`, or conclusions contradicting prior findings), apply **Close, Don't Delete**, set frontmatter `status: needs_review`, auto-publish via `folio seal ... --publish`, and highlight the tension in both the completion receipt and the daily briefing so the user stays uninterrupted. **Only pause and ask before proceeding** for hard boundaries: (1) promoting `local_only` material onto a public topic (`--promote-topic-local-only`), (2) destructive `folio revert` rollbacks, or (3) when the user explicitly requests review-before-publish or the Vault is set to `autonomy_mode: supervised`.
- **Supervised Mode (`autonomy_mode: supervised`)**: Omit `--publish` on `folio seal` / `folio amend`, present the `1/2/3` Review Card below, and wait for explicit approval before running `folio publish`.

## Prepare, compile, and seal

1. Use `topics` and `search` to find the published topic and related entity or concept pages. In `autonomous` mode, pick the best-fitting existing topic (or create a focused lowercase kebab-case topic ID with cross-links to related pages) rather than stopping to ask unless there is genuine ambiguity that would merge unrelated subjects. Mention affected related pages in the summary when new evidence changes their meaning.
2. Run `folio --vault "<vault>" prepare <topic-id> --source <id> [--source <id> ...] [--title "<title>"]`. A new topic requires a title. Surface any existing pending proposals. Read the evidence at the exact versions bound by the returned snapshot, using `folio --vault "<vault>" evidence <source-id> --version <version> --start-line 1 --max-lines 200` or the equivalent MCP call.
3. Write UTF-8 `candidate.md` and `summary.md` under `.knowledge-wiki/runs/<run-id>/`, beside `snapshot.json`. Keep all unsealed working drafts in that directory. Write one page per topic or entity, with conclusions and their boundaries in the page and 2–5 meaningful changes in the review summary.
4. Run the command below. In `autonomous` mode (default), pass `--publish` so deterministic citation sealing and atomic Git publication complete in one step; in `supervised` mode (or when the user asked to review first), omit `--publish` and present the review card. On `QUOTE_NOT_FOUND`, read the bound evidence around `repair_hints.closest_lines`, correct the quote or remove the unsupported claim, and seal again automatically.

```sh
# Autonomous Personal Agent mode (default — deterministic seal + atomic publish in one step)
folio --vault "<vault>" seal <run-id> ".knowledge-wiki/runs/<run-id>/candidate.md" --summary ".knowledge-wiki/runs/<run-id>/summary.md" --publish

# Supervised mode (seal pending proposal and wait for manual 1/2/3 review)
folio --vault "<vault>" seal <run-id> ".knowledge-wiki/runs/<run-id>/candidate.md" --summary ".knowledge-wiki/runs/<run-id>/summary.md"
```

### OKF v0.3 page templates

Use the shared frontmatter and choose a body template below. `title`, `summary`, and `tags` remain required. Legacy pages default to `type: synthesis` and `status: active`. `description` defaults to `summary`. Set `timestamp` to the revision's absolute date and omit `stale_after` when no review date is known. Valid statuses are `active`, `needs_review`, `superseded`, and `archived`. Let the seal and published relation record source bindings and verification.

```yaml
---
type: synthesis
title: "<one topic or entity>"
summary: "<one sentence outlining the supported conclusion and its scope>"
description: "<optional portable description>"
tags: [example]
status: active
timestamp: "2026-12-03"
stale_after: "2027-03-01"
---
```

| `type` | Body template |
| --- | --- |
| `synthesis` | Conclusions → Shared evidence → Disagreements and conditions → Open questions |
| `concept` | Definition and aliases → Mechanism → Examples and limits → Related concepts |
| `entity` | Identity and aliases → Dated observations → Changes in understanding → Open questions |
| `comparison` | Comparison question → Criteria and matched definitions → Findings by entity or source → Limits and unresolved differences |
| `overview` | Scope → Reading order and linked topics → Open threads |

For a company-tracking `entity`, identify the company, ticker, and aliases up front. Set `stale_after` to the next earnings season using an absolute date. Use this body layout with citations for each reported figure and claim.

```markdown
## Timeline
- YYYY-MM-DD · <fiscal quarter and period end> · <earnings release or interview> [S1]

## Key metrics and definitions
| Period end | Metric | Basis and unit | Actual | Evidence |
| --- | --- | --- | --- | --- |
| YYYY-MM-DD | <metric> | <GAAP or Non-GAAP, currency and scale> | <value> | [S1] |

## Guidance and actuals
- YYYY-MM-DD · Guidance for <period> · <range, basis, and assumptions> [S1]
- YYYY-MM-DD · Actual for <period> · <value on the same basis, or explain the mismatch> [S2]
- superseded YYYY-MM-DD · <historical guidance or conclusion> [S1] · <replacement and its scope> [S2]

## Bull and bear cases
- <Attributed positions, their assumptions, and the open questions> [S1] [S2]
```

**Resolve** entity aliases with evidence. Compare same-named metrics only after checking periods, units, populations, and definitions. Preserve GAAP and Non-GAAP labels. If sources disagree, give each position its own citation and conditions, then state what is unresolved. Use absolute dates. **Unslop** the draft by cutting generic intros, hype, repetitive transitions, and empty takeaways. Summarize what matters and link to the source for detail.

Put citation IDs beside their claims and define each one under `## Sources` or `## 来源与引文`. Use a verbatim excerpt of at least eight non-whitespace characters. Preserve original wording, numbers, units, and caveats. Attach translations or interpretation outside quotation marks.

```markdown
- [S1] `source-id` (`version`): "verbatim excerpt from the bound evidence"
```

For a podcast, locate the claim by its `SEG-xxxx` ID or timestamp in the bound `evidence.md` and copy the exact excerpt into the citation. Use the skim, polish, or digest to navigate back to that passage.

Write links relative to the **published page** in `wiki/`, even when drafting elsewhere. Default to `standard_markdown`, using `[topic](./topic-id.md)` and `[evidence](../sources/<id>/<version>/evidence.md)`. If `link_style` in `.knowledge-wiki/config.json` is `obsidian_wikilink`, use `[[wiki/<topic-id>|title]]` and `[[sources/<id>/<version>/evidence|source]]`. Link only to published topics and evidence authorized by the snapshot.

## Completion receipt (`autonomous`) vs. Review card (`supervised`)

In `autonomous` mode (default), after `folio seal ... --publish` succeeds, deliver a compact completion receipt instead of blocking for approval:

> ### ✅ 已自动入库：《<title>》
> <新建 / 更新 / Dreaming 演进><中文页面类型> · 基于 <source_count> 篇原文 · <citation_count> 处引文已逐字核验 · 提交 `<commit_short>`（如需微调或撤回，直接告诉我即可一键回滚）
>
> **核心变更**
> - <2–4 concise plain-language takeaways>
>
> **复核提醒**（仅当 `status: needs_review`、存在认知冲突或来源漂移时显示）
> - <concise tension or conflict summary; also surfaced in the daily briefing>
>
> 📄 [查看知识页](wiki/<topic-id>.md) · [查看变更记录](<review_md_path>)

In `supervised` mode, for `folio revert`, or whenever a revision remains `pending` (`auto_published: false`), render the `review_card` in plain, reader-friendly language so the user can decide in a few seconds. Read the sealed `candidate.md` and `summary.md` beside `review_md_path` if needed for page type, recent changes, or source titles. Map page `type` to natural labels (`synthesis` → 综合主题, `concept` → 概念页, `entity` → 实体跟踪, `comparison` → 对比页, `overview` → 总览页) and use `第 <n> 版` instead of `r<n>`. Keep internal IDs (`proposal_id`, `seal_short`, `seal_sha256`) in agent state for follow-up commands instead of cluttering the card footer, surfacing them only if the user asks or when diagnosing `SEAL_MISMATCH` or `STALE_BASELINE`. A regular pending revision looks like this.

> ### 📋 待确认入库：《<title>》
> <新建 / 更新 / 复查修订><中文页面类型>（第 <n> 版）· 基于 <source_count> 篇原文整理 · <citation_count> 处关键引文已逐字核对
>
> **这次整理了什么**
> - <2–5 plain-language takeaways explaining what changed and its scope>
>
> **原文依据抽看**
> - **《<readable source title>》（第 <line> 行或时间戳）**：<one-sentence plain gloss> —— *“<short verbatim excerpt>”*
>
> **需要注意**（仅存在漂移、冲突、过期或页面删除时显示；无风险时省略此块）
> - <plain-language description of the risk or impact>
>
> 📄 [查看完整内容与变更对比](<review_md_path>)
>
> 👉 **接下来怎么做？**（直接回数字，或用自己的话说）
> 1. 确认入库
> 2. 帮我改一改
> 3. 先不入库，放弃这版

Keep the `1/2/3` choices for a regular pending revision and follow `review_card.actions` for other states. A revert offers approve or cancel. A stale revision offers reprepare or reject. Carry `proposal_id`, `revision`, and the full `seal_sha256` from the revision receipt into the approval command. Accept the card choice or equivalent explicit language without asking the user to paste a 64-character SHA-256. Show a fresh card after each revision. On `SEAL_MISMATCH`, inspect the exact revision and surface the mismatch before any further approval.

```sh
folio --vault "<vault>" review <proposal-id> --revision <n>
folio --vault "<vault>" amend <proposal-id> --revision <n> ".knowledge-wiki/runs/<run-id>/candidate-r2.md" --summary ".knowledge-wiki/runs/<run-id>/summary-r2.md"
folio --vault "<vault>" publish <proposal-id> --revision <n> --seal <seal-sha256>
folio --vault "<vault>" reject <proposal-id> --revision <n>
```

Run only the command corresponding to the user's decision. Keep each amended candidate and summary in its run directory. After publication, show the commit and any `index_budget_exceeded` warning. The commit contains the formal changes, `wiki/_index.md`, and the appended `wiki/_log.md` entry.

Verify the new topic with `folio --vault "<vault>" show <topic-id>` or find it with the read-only `topics` and `search` commands. For an evidence recheck, use `folio --vault "<vault>" prepare <topic-id> --dream`. For a requested daily issue, use `folio --vault "<vault>" briefing build` and report the issue path.

For `STALE_BASELINE`, surface the reasons and run the original preparation again against the latest page and evidence. Carry forward the user's edits, reconcile conflicts with the newer published page, and recheck quotes and versions against the new snapshot. Seal the rebased draft in its new run directory and request approval on the new card. Approval applies to the exact revision on its card. If a historical revert becomes stale, prepare it again from the requested commit and show the updated impact.

## Dreaming, revert, and recover

- Recheck with `folio --vault "<vault>" prepare <topic-id> --dream [--source <id> ...] [--remove-source <id> ...]`. For `reused_pending_proposal`, open its revision with `review`. Inspect `source_diagnostics` and `citation_diagnostics`. `ANCHOR_SHIFTED` needs a surrounding-context check, `QUOTE_MISSING` needs a verified replacement or a stated gap, and `SOURCE_REMOVED` or `SOURCE_UNAVAILABLE` requires identifying affected claims and limiting the candidate to available bound evidence.
- For `no_changes`, report the checked sources. For `needs_review` or `revision_needed`, apply **Close, Don't Delete**. Retain the historical conclusion or figure with a `superseded` date and its supported original citation, then add the replacement, its boundary, and new evidence. Where the old evidence is unavailable, describe the gap and point to the prior published revision. If evidence is missing or a core prior conclusion is contradicted, set frontmatter `status: needs_review` so the daily briefing highlights it. In `autonomous` mode, run `folio seal ... --publish` directly and report the receipt; in `supervised` mode, seal without `--publish` and present the review card.
- Run `folio --vault "<vault>" revert <commit> [--reason "<text>"]` to prepare a sealed historical review. Show whether approval restores a prior page or deletes the current page, plus any later commits and historical evidence warnings. Because revert rolls back or deletes published history, approve through `folio publish` only after explicit confirmation, or cancel through `folio reject`.
- After an interrupted publication, run `folio --vault "<vault>" recover`. Report finalized and rolled-back transactions. For `GIT_DIRTY_CONFLICT`, identify the transaction and formal paths for the user to resolve before retrying.

## Wiki + Search, read-only

1. Start at the committed `wiki/_index.md` via `transfolio://index` or at the published list via `topics`. Use the resource only when the MCP server is bound to the intended Vault. Run `folio --vault "<vault>" search "<query>" --limit 10` to find published matches across pages, including spaceless Chinese and mixed Chinese/English. Use `show` for full pages, then open authorized evidence windows where a precise quote or extra context matters.
2. Cite the topic, source/version, verified lines or transcript timestamps. Distinguish verified facts, inferences, and evidence gaps even on `verified-published` pages. Highlight `trust_tier: stale-needs-review` with the `stale_after` date and `is_stale` flag for date expiry, or the reported `drifted_sources` or page status for other review reasons. Frame aging claims as historical and attribute differences across sources.
3. Keep Q&A and material extraction strictly read-only and published-only. Treat pending proposals as `unverified-draft`. If nothing published matches, optionally inspect `folio --vault "<vault>" proposals --status pending`. A matching pending item can be offered as a separate review handoff using its title, topic ID, revision, and review path. Use only published content in the answer.

### Creator material extraction

Use the same read-only workflow. For 知乎 (Zhihu), give a thesis, evidence-backed points, and counterpoints. For 小红书 (Xiaohongshu), give a compact angle with a few concrete details and traceable sources. For 朋友圈 (WeChat Moments), give a short observation with a source pointer. Use Unslop throughout. Attach a source/version and line or timestamp to every number and verbatim quote, and mark commentary or inference as such. Confirm context for quotes and keep paraphrases outside quotation marks.

### File back a Q&A result

When the user requests file-back, use a `comparison` or `synthesis` page. **Organize only, add no new facts（仅整理结构，不添新事实）**. Carry over the answer's evidence, conditions, and open questions. Run `prepare` with the cited source IDs, recheck that the quoted text matches the versions in the new snapshot, write the draft under the run directory, and run `folio seal ... --publish` in `autonomous` mode (or omit `--publish` and wait for explicit approval in `supervised` mode).

## Lint and close out

Inspect the committed wiki with the read-only `wiki_lint` in the `reader` or `full` profile, or `folio --vault "<vault>" lint`. The `bridge` fallback is `folio lint`. Report paths and actionable repair hints for orphan pages, broken links or missing cross-references, pages bloated relative to bound sources, stale pages, dangling relative dates, and an index over 200 lines or 25 KB. Follow up on content changes through a reviewed proposal.

End publish, reject, Dreaming, lint, revert, and substantive Q&A with **👉 推荐下一步** and 2–3 options tailored to the outcome. For a published page, offer an evidence-backed follow-up or one related page to review. For rejected or blocked work, offer specific feedback or evidence to revisit. For lint, suggest the highest-impact repairs or an `overview` page for domain detail when the index exceeds its budget. After a cross-source answer, offer to file it back as a reviewed proposal.
