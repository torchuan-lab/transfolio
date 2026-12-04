# TransFolio Agent & Contributor Guidelines

TransFolio is a local-first, auditable personal research wiki built on Obsidian Vaults, deterministic citation sealing, Dreaming drift detection, managed local ASR, and Git-atomic transactions.

---

## 1. Engineering Philosophy: First Principles

When designing adapters, CLI contracts, IR schemas, or fixing bugs:
- Break problems down to hard physical/logical constraints before writing code; separate hard invariants from arbitrary habits.
- Do not blindly copy cloud SaaS conventions (hidden databases, silent mutations, mandatory remote APIs) onto a local-first, file-as-system tool.
- Fix root abstractions instead of layering brittle workarounds on top of flawed assumptions.

---

## 2. Repository Map & Naming Conventions

| Path | Responsibility | Stability / Guardrail |
|---|---|---|
| `src/knowledge_wiki/` | Pure Python 3.11+ core engine (CLI, Vault, `seal`, Dreaming, publish/revert, recovery, feed sync, auto-digest, ASR manager, MCP server) | Core must stay zero third-party dependency |
| `src/knowledge_wiki/adapters/` | Source adapters (arXiv, YouTube, RSS/Apple/Xiaoyuzhou podcasts, web articles, local PDFs) | Optional `.venv` deps (`pypdf`, `trafilatura`, `yt-dlp`) must degrade gracefully |
| `skills/` | Bundled agent contract skills (`capture`, `digest`, `llm-wiki`) | Must stay aligned with CLI JSON and MCP tool contracts |
| `benchmarks/v1/` | Immutable offline evaluation suite (`fixtures/`, `tasks/`, `reference/`, `evaluate.py`) | **Do not modify fixtures or weaken gates to make tests pass** |
| `tests/` | Offline standard-library unit and end-to-end workflow tests | Must pass offline without prebuilt `.venv` or network access |
| `docs/` | Acceptance runbook and static GitHub Pages landing site (`docs/index.html`) | Keep zero personal paths or private credentials |
| `install.sh` & `pyproject.toml` | Self-contained installer, package metadata, and CLI entrypoint (`folio`) | Never silently overwrite unmanaged user shims, skills, or Vaults |

Naming rules:
- Python modules and functions use `snake_case`; Markdown docs, skills, and non-Python folders use lowercase `kebab-case`.
- Do not add Chinese or non-ASCII filenames/directories to the repository.

---

## 3. Core Engineering Invariants (Do Not Break)

1. **Zero-Dependency Core Engine**: Keep CLI, Vault state, `seal` verification, Dreaming, Git transactions, MCP server, and `benchmarks/v1/` strictly on the Python 3.11+ standard library.
2. **File-as-System**: All durable state lives in human-readable local Markdown/JSON files and Git commits inside the user's Vault. Never introduce hidden databases or implicit global state.
3. **Deterministic Verification Before Publish**: Never relax `seal` verbatim excerpt matching, line/timestamp anchoring, or `QUOTE_NOT_FOUND` rejection.
4. **Strict Read-Only Q&A**: `topics`, `search`, `show`, `status`, `proposals`, `sources`, `episodes`, and `evidence` must never mutate Vault files, proposals, or Git HEAD.
5. **No Plaintext Secrets**: Configuration, manifests, logs, status files, and Vault files must only store environment variable names (`api_key_env`), never secret values, cookies, or tokens.
6. **Guard Cost-Incurring Automation**: Headless auto-digest must preserve its triple-lock safety (global `enabled=false` default, subscription `mode=digest`, explicit `--with-digest`) and must never auto-publish to formal `wiki/`.
7. **Privacy & Repo Hygiene**: Never commit personal absolute paths, private emails, `.venv/`, `*.egg-info/`, or local scratch artifacts. Keep local planning/scratch files under `.local/` (excluded via `.git/info/exclude`).

---

## 4. Workflow, Safety Boundaries & Prohibited Actions

### Plan Before Editing
- Before modifying **more than 2 files**, present a brief file-by-file plan (changed files, dependency order, and verification commands) and confirm before executing.
- Read only files relevant to the current task; avoid unnecessary full-repo scans.
- Reply in the user's language. Keep code comments and CLI JSON keys in English.
- Act proactively when context is sufficient; when a critical decision is missing, ask at most one focused question at a time.

### High-Impact Areas (Require Explicit Confirmation First)
- `benchmarks/v1/` fixtures, tasks, or reference scorecards
- Public CLI JSON envelope (`ok`, `data`, `error_code`, `repair_hints`), `contract_version`, exit codes, or Vault on-disk schema (backward compatibility)
- Adding new third-party dependencies in `pyproject.toml`
- Host filesystem side effects in `install.sh` / `installer.py` (`~/.local/bin/`, Agent skill symlinks, MCP config)
- `LICENSE`, `AGENTS.md`, or top-level repository structure

### Strictly Prohibited
- Overwriting or deleting user Vaults, notes, attachments, or unmanaged user scripts/skills
- Silently downloading unauthorized local models or mutating global host environments
- Leaving external HTTP/subprocess calls without explicit timeouts
- Rewriting pushed Git history (`git commit --amend`, `git push --force`)

---

## 5. Required Verification Before Commit

Run both checks from the repository root with zero failures:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -q
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

- All unit tests (131+) must pass in a clean environment without network access or a prebuilt `.venv`.
- Offline `benchmarks/v1` must report `overall_pass: true` and `fixture_integrity_ok: true`.

---

## 6. Development, Documentation & Release Standards

- Follow [CONTRIBUTING.md](CONTRIBUTING.md) when creating branches, writing commits, or opening, reviewing, and merging pull requests.
- Follow the [release policy](docs/release-policy.md) when choosing or changing a version and when preparing a prerelease, stable release, or hotfix.
- Use English only in branch names and commit messages, including subjects, bodies, and footers.
- Format: `<type>(<scope>): <English imperative summary>`
- Allowed `type`: `feat`, `fix`, `refactor`, `refine`, `docs`, `test`, `chore`
- Preferred `scope`: `cli`, `capture`, `asr`, `digest`, `seal`, `dream`, `feed`, `mcp`, `installer`, `benchmark`, `skills`, `docs`, `studio`
- Keep commits small and atomic (one logical change per commit). Stage explicit files with `git add <files>` rather than blind `git add -A`.
- Write code that is clear on its own. Add comments sparingly to explain non-obvious intent, constraints, or invariants. Update or remove related comments that become stale when changing code.
- Update both `README.md` and `README.zh-CN.md` whenever adding or changing CLI commands, flags, MCP tools, or error codes.

## Agent Workflow Rules

- **先计划再编辑**：由主 Agent 先进行规划，当修改超过两个文件时，需要列出逐文件改动、依赖顺序和验证方式，等用户确认后再执行修改。
- **主 Agent 规划，Worker 执行**：由主 Agent 进行任务的规划，具体的修改任务交给 codex worker 执行，完成修改后，主 Agent 进行 Review。
