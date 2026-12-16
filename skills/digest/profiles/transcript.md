# Transcript digest

Use `Summary` for the central arguments, examples, and verifiable data or quotes. Use `Navigation` for a compact chapter map with timestamps checked against the transcript. Stop after those sections for `skim`.

In `deep`, read roughly 200 lines or 3–5 minutes at a time. Overlap windows enough to resolve interrupted sentences and speaker turns. Draft each window before proceeding to the next. For long sources, keep a running list of covered segments, the last timecode, and unresolved ambiguities. Give the later sections the same level of detail as the opening.

- Use headings such as `## 00:03:00 - 00:06:30 | Failure modes` or explicit `[SEG-0001]` and `[SEG-0001 - SEG-0005]` markers on the corresponding body blocks. Cover every non-empty source segment. Keep each chronological block within 10 minutes and 12,000 source characters. Use finer blocks when a chapter spans several discussion turns.
- Normalize speaker labels across the manuscript. Verify names and product spellings against Shownotes, channel chapters, and the Vault glossary. Use a stable role label where speaker identity remains unclear. Mark unresolved ASR words or figures with `〔原转录含混〕`.
- Combine fragmented captions into natural paragraphs in the target language. Preserve the speaker's argument, concrete examples, demos, numbers, counterexamples, qualifications, and changes of position. Keep the source's timecode or segment locator with any exact quote or numerical claim.
- Meet `deep` detail density on the first pass: never collapse a 3–5 minute discussion into 2–3 abstract sentences. For English/non-CJK transcripts drafted into Chinese, target **15%–22% effective body-char retention** (~120–180 Chinese characters per minute of speech, with every chronological block >= 12% of its source characters; validator hard floor is 12% global / 10% per block). For Chinese/CJK transcripts drafted into Chinese, target **30%–40% retention** (validator hard floor is 25% global / 18% per block).
- Before validating, compare the final captured time with the last drafted window and review every block for disproportionate compression. Expand locally from the relevant segments before running `validate-digest`.

## Earnings calls

Separate **Prepared Remarks** and **Q&A** in both the navigation and the chronological body. Use timestamped blocks within each phase. Attribute analyst questions by speaker or firm when known, pair them with the management response, and retain follow-ups, caveats, and unanswered points.

Copy financial and operating figures with their units, currency, reporting period, and basis. Distinguish GAAP from Non-GAAP, YoY from QoQ, and actuals from guidance. Preserve guidance range endpoints, assumptions, and conditions. Check each figure against its precise evidence anchor. If the ASR and auxiliary materials disagree, surface the ambiguity and attribute any supplementary figure to its actual source.
