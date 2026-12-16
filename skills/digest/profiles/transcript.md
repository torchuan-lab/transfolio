# Transcript digest

Applies to all audio/video transcripts (`kind: transcript`), including YouTube videos/talks/interviews, RSS/Apple/Xiaoyuzhou podcasts, Bilibili videos, and local media imports.

## `skim` mode

Use `## 摘要` (`## Summary`) for the central arguments, examples, and verifiable data or quotes. Use `## 导航` (`## Navigation`) for a compact chapter map with timestamps checked against the transcript. Stop after those two sections for `skim`.

## `deep` mode — Canonical 6-section report template

For `deep`, draft a complete, publication-grade reading manuscript in the Vault's `preferred_language` (use the Chinese headings below when `target_language` is `zh-*`, or their natural English equivalents `Show Info`, `Speakers`, `Summary`, `Content Summary`, `Key Takeaways`, `Refined Transcript` when drafting in English). Include all six sections in order:

1. **`## 节目介绍`** (`Show Info`)
   - Summarize the episode's provenance from `metadata.json`, Shownotes, and opening remarks: 节目/频道名、单集标题、平台（YouTube / Podcast / Bilibili 等）、发布日期、时长（`is_short_clip: true` 时显式标注 `短视频/Shorts`）、原始链接、以及 1–2 句本期背景与议题缘起。
   - Include the fragment-free portable backlink to `evidence.md` on its own clean line (never place the only evidence backlink on a line tagged `〔来自 Shownotes 补充〕`).
   - Tag any fact present only in Shownotes/description (not spoken in `evidence.md`) with `〔来自 Shownotes 补充〕`.
2. **`## 人物介绍`** (`Speakers`)
   - List every host, guest, speaker, or panelist with: **全稿统一说话人称谓**、角色（主持人 / 嘉宾 / 主讲人 / 圆桌成员等）、机构/头衔与本期相关背景。
   - **Context-based speaker identification**: YouTube captions, Bilibili subtitles, and single-track ASR transcripts often lack speaker diarization (or emit generic labels like `Speaker 1/2`). Infer who is speaking by cross-referencing `metadata.json` (title, channel, description, Shownotes, chapters), `.knowledge-wiki/glossary.json`, self-introductions, mutual naming, Q&A turn shifts, and context cues (product/team references).
   - Mark identities inferred purely from context with `〔根据上下文推断〕`. When a speaker's real name cannot be verified, assign a stable role label (`主持人`、`嘉宾 A`、`观众提问`) and use it consistently throughout — never fabricate names or biographies.
3. **`## 摘要`** (`Summary`)
   - 150–300 characters (or equivalent concise overview): state the core topic, central tension or thesis, and the most important verifiable conclusions or figures, anchored with `[SEG-xxxx]` or timestamps.
4. **`## 内容总结`** (`Content Summary`)
   - Provide a compact **章节导航表** (`| 时间段 | 主题 | 核心内容 | 锚点 |`) checked against the transcript, followed by a thematic synthesis of the episode's main modules, reasoning chains, comparisons, concrete examples, numbers, and boundary conditions with `[SEG-xxxx]` or timestamp locators.
5. **`## 核心 Takeaway`** (`Key Takeaways`)
   - Distill 3–7 high-signal, reusable insights, counterintuitive claims, engineering/product principles, or actionable lessons. Each bullet must pair the takeaway with its **conditions/boundaries** and a verifiable `[SEG-xxxx]` or timestamp locator. Apply Unslop strictly — zero generic filler.
6. **`## 逐字精炼稿`** (`Refined First-Person Transcript`)
   - **Windowed chronological drafting**: Read roughly 200 lines or 3–5 minutes at a time with enough overlap across boundaries to resolve interrupted sentences and speaker turns. Draft each window before advancing. For long episodes, track covered segments, last timecode, and unresolved ambiguities so the second half and closing keep the exact same detail as the opening.
   - **Chapter headings & 100% coverage**: Split chronologically into 3–5 minute topic chapters using `### HH:MM:SS - HH:MM:SS ｜ 章节主题` (strictly within **10 minutes** and **12,000 source characters** per block; split finer whenever a chapter spans multiple discussion turns). Cover every non-empty source segment via `[SEG-xxxx]` or `[SEG-xxxx - SEG-yyyy]` markers.
   - **Speaker-attributed FIRST-PERSON voice (核心组织规范)**:
     - Organize every speaking turn under the identified speaker (matching `## 人物介绍`) and write strictly in **first person (“我 / 我们”)** — as if the speaker is delivering a crisp, de-cluttered talk or interview directly to the reader.
     - **Never degrade into third-person reporting** (avoid “主讲人认为……他提到……嘉宾指出……” inside `## 逐字精炼稿`).
     - For multi-speaker podcasts/interviews/roundtables, alternate attributed dialogue turns (`**主持人（姓名）**：……` / `**嘉宾（姓名）**：……`). For single-speaker talks/keynotes/Bilibili solo videos, also write in first person attributed to the speaker (`**主讲人（姓名）**：……`), switching cleanly to `**观众提问**：……` / `**主讲人（姓名）**：……` during Q&A.
   - **High-fidelity refinement**:
     - Remove verbal fillers (`uh`, `um`, `you know`, `那个`, `就是说`), stutters, ASR repetitions, and broken caption line wraps; merge fragmented captions into natural paragraphs in the target language.
     - Preserve the speaker's full argument, concrete examples, demos, numbers, code/commands, product names (keep original spelling on first mention), counterexamples, qualifications, position shifts, and memorable quotes. Keep timecode or `[SEG-xxxx]` anchors with every turn and exact numerical/quoted claim.
     - Mark unresolved ASR words, names, or figures explicitly with `〔原转录含混〕`.
   - **First-pass density targets**:
     - Never collapse a 3–5 minute discussion into 2–3 abstract sentences; faithful first-person turns naturally stay well above validation floors.
     - For English/non-CJK transcripts drafted into Chinese, target **18%–30% effective body-char retention** (~140–220 Chinese characters per minute of speech, every chronological block >= 12% of its source characters; validator hard floor is 12% global / 10% per block).
     - For Chinese/CJK transcripts drafted into Chinese, target **35%–55% retention** (validator hard floor is 25% global / 18% per block).
   - **Pre-validation self-check**: Before running `folio validate-digest`, compare the final captured timestamp against the last drafted window and expand any disproportionately compressed block locally from its source segments.

### Skeleton (`deep` transcript digest)

```markdown
## 节目介绍
- **节目 / 频道**：<Show or Channel>
- **单集标题**：<Episode Title>
- **平台与时间**：<YouTube / Podcast / Bilibili> · <YYYY-MM-DD> · 时长 `<HH:MM:SS>`
- **原始链接**：<Canonical URL>
- **原始证据**：[原始证据](../../../sources/<source-id>/<version>/evidence.md)
- **本期背景**：<1–2 sentences framing the episode>

## 人物介绍
- **主持人（<Name>）**：<Role / affiliation from evidence or Shownotes>
- **嘉宾（<Name>）**：<Role / affiliation; add 〔根据上下文推断〕 when inferred from dialogue>

## 摘要
<150–300 chars capturing core thesis, key evidence/figures, and main conclusion with [SEG-xxxx] locators.>

## 内容总结
| 时间段 | 主题 | 核心内容 | 锚点 |
|---|---|---|---|
| 00:00:00 - 00:04:30 | <Topic> | <One-line synthesis> | [SEG-0001 - SEG-0052] |

- **<Theme 1>**：<Structured reasoning, examples, numbers, caveats> [SEG-0001 - SEG-0052]

## 核心 Takeaway
1. **<Insight>**：<Concrete takeaway + boundary conditions/assumptions> [SEG-0018 - SEG-0034]

## 逐字精炼稿

### 00:00:00 - 00:04:30 ｜ <章节主题>

**主持人（<Name>）**：<First-person refined opening question or framing.> [SEG-0001 - SEG-0010]

**嘉宾（<Name>）**：<First-person refined response preserving reasoning, concrete examples, numbers, demos, and caveats.> [SEG-0011 - SEG-0052]
```

## Earnings calls

Keep the same six-section structure, and separate **Prepared Remarks** and **Q&A** in both `## 内容总结` (chapter table) and `## 逐字精炼稿`. Use timestamped blocks within each phase, attribute analyst questions by speaker or firm when known (`**分析师（Name / Firm）**：……`), pair them with the management response in first person (`**管理层（Name / Title）**：……`), and retain follow-ups, caveats, and unanswered points.

Copy financial and operating figures with their units, currency, reporting period, and basis. Distinguish GAAP from Non-GAAP, YoY from QoQ, and actuals from guidance. Preserve guidance range endpoints, assumptions, and conditions. Check each figure against its precise evidence anchor. If the ASR and auxiliary materials disagree, surface the ambiguity and attribute any supplementary figure to its actual source.
