---
name: knowledge-wiki-briefing
description: Read or automatically build TransFolio daily and weekly briefings, including AI auto-published wiki update summaries.
---

# TransFolio Briefing

Use `folio` with the user's Vault. Read the JSON response and give the user a short reading list.

For a remote agent session, only open briefings whose contents are known to be public. Give the user the corresponding `--human` command to run locally when the privacy scope is uncertain or any source is `local_only`. Keep private source titles, notes, and evidence in the local session, including on handoffs.

## Read (and auto-build when missing)

```bash
# Autonomous default: return today's issue, or build deterministically if missing
folio --vault "<vault>" briefing --auto-build --include-captured
folio --vault "<vault>" briefing show --period weekly --auto-build --include-captured

# Strict read-only check (never writes if missing)
folio --vault "<vault>" briefing
```

In `autonomous` mode (default), when the user asks for today's daily briefing, this week's briefing, or "what's new", pass `--auto-build --include-captured` so a missing issue is rendered deterministically on the spot instead of stopping with a build hint. Use `--date YYYY-MM-DD` or `--week YYYY-Www` for a specific issue. Only return a read-only missing-issue hint without building if the user explicitly asks for read-only inspection or the Vault is in `supervised` mode.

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
