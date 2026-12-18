---
name: knowledge-wiki-briefing
description: Read TransFolio daily and weekly briefings, build issues on request, and summarize AI auto-published wiki updates.
---

# TransFolio Briefing

Use `folio` with the user's Vault. Read the JSON response and give the user a short reading list.

For a remote agent session, only open briefings whose contents are known to be public. Give the user the corresponding `--human` command to run locally when the privacy scope is uncertain or any source is `local_only`. Keep private source titles, notes, and evidence in the local session, including on handoffs.

## Read an issue

```bash
folio --vault "<vault>" briefing
folio --vault "<vault>" briefing show --period weekly
```

Use `--date YYYY-MM-DD` or `--week YYYY-Www` for a specific issue. Viewing, switching issues, and refreshing are read-only in every Vault mode. If `data.exists` is false, report the missing issue and show `data.command_hint`. Use the Companion's build button, `briefing build`, or `briefing show --auto-build` when the user requests a build. The `--auto-build` flag permits a deterministic build when the requested issue is missing.

Number the recommendations in `data.featured_items`. Give each item a category, a concrete reason to read it, and a local link. Show the issue path from `data.index_path`. Surface `data.memory_health` concisely — especially any `auto_published_updates` (highlighting items marked `needs_review: true` so the user can do a 1-minute Editor-in-Chief sweep and optionally revert any page in one line), plus any stale topics or pending reviews.

Use the user's follow-up to guide the next action.

- A number opens the corresponding local skim or deep digest, or hands off requested deep reading/translation to the digest skill.
- “File item 1” hands the source to the llm-wiki skill to compile and auto-publish into `wiki/` (or prepare a review card in `supervised` mode).
- “Revert <topic>” prepares a `folio revert` rollback confirmation for that auto-published commit.
- “Show skipped items” repeats the read command with `--show-skipped`.
- A request to revisit a stale topic goes to the llm-wiki skill for Dreaming.

## Import clippings on request

In a local session, use `folio --vault "<vault>" feed sync --clippings-only` to import new Markdown or HTML exports from `notes/clippings/` before further processing. In a remote session, give the user the command to run locally and keep clipping details out of the conversation.

## Explicit build and refresh

```bash
folio --vault "<vault>" briefing build
folio --vault "<vault>" briefing build --include-captured
folio --vault "<vault>" briefing build --week YYYY-Www
```

When the user requests feed sync and a briefing together, run `folio --vault "<vault>" feed sync --build-briefing`. It updates the local-date issue, any issues affected by resumed feed work, and weekly issues that are due. This route renders deterministically from saved data.

Use `--force` for a requested recomputation or `--rerender-only` for a local layout refresh from the pinned snapshot. The build automatically includes sources with local skim cards, Host-Agent triage verdicts (`folio triage <id> --record <json>`), or curated `digest.md` / `polished.md` artifacts — no local LLM is required. Pass `--include-captured` to also include newly captured raw sources that have not been triaged yet. Wiki pages auto-published via `folio seal --publish` appear automatically under `memory_health.auto_published_updates` for post-hoc inspection and one-line revert.

If an operation reports `MODEL_UNAVAILABLE`, suggest `folio --vault "<vault>" model status` to inspect the local setup. Apply model configuration only at the user's request.
