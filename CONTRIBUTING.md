# Contributing to TransFolio

Thank you for your interest in contributing to **TransFolio**! Before opening a pull request, please review the core engineering invariants in [AGENTS.md](./AGENTS.md).

## Core Engineering Invariants

1. **Zero-Dependency Core Engine**: Keep the core CLI, Vault state, `seal` verification, Dreaming, Git transactions, MCP server, and `benchmarks/v1/` strictly on the Python 3.11+ standard library. Optional capture dependencies (`pypdf`, `trafilatura`, `yt-dlp`) live in isolated `.venv/` and must degrade gracefully.
2. **File-as-System**: Durable state lives in human-readable Markdown/JSON files and Git commits inside the Vault — no hidden databases or implicit global state.
3. **Deterministic Verification Before Publish**: Never relax `seal` verbatim excerpt matching, line/timestamp anchoring, or `QUOTE_NOT_FOUND` rejection.
4. **Strict Read-Only Q&A**: `topics`, `search`, `show`, `status`, `proposals`, and `evidence` must never mutate Vault files, proposals, or Git `HEAD`.
5. **No Plaintext Secrets**: Only store environment variable names (`api_key_env`), never secret values, cookies, or tokens.
6. **Guard Cost-Incurring Automation**: Preserve triple-lock safety for auto-digest and never auto-publish to formal `wiki/`.
7. **Privacy & Hygiene**: Never commit personal paths, private emails, `.venv/`, `*.egg-info/`, or scratch files. Place local notes under `.local/` (git-ignored locally via `.git/info/exclude`).

## Development Setup

```bash
git clone https://github.com/tonylt/transfolio.git
cd transfolio

# Optional: run interactive bootstrap to install optional capture deps into ./.venv
./install.sh
```

You can run the core engine and full test suite directly with system Python 3.11+ and **zero external packages**:

```bash
PYTHONPATH=src python3 -m knowledge_wiki --help
```

## Required Verification Before Every PR

Both commands must pass from the repository root with zero failures:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -q
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

- All unit tests must pass in a clean environment with no network access and no prebuilt `.venv`.
- `benchmarks/v1` must report `"overall_pass": true` and `"fixture_integrity_ok": true`.

## Adding a New Capture Adapter

Capture adapters live under `src/knowledge_wiki/adapters/` and inherit from `BaseAdapter` in `src/knowledge_wiki/adapters/base.py`:

1. Implement URL/input routing and normalized `evidence.md` generation with deterministic line or timestamp anchors.
2. Ensure optional third-party libraries degrade gracefully with clear `ErrorCode` and actionable `repair_hints`.
3. Add offline unit tests under `tests/` using synthetic fixtures / mocked `HttpFetcher` (never require live network in unit tests).
4. Document the new source type in both `README.md` and `README.zh-CN.md`.

## Code, CLI & Commit Conventions

- **Commit messages**: `<type>(<scope>): <imperative summary>` in English (e.g., `feat(mcp): add bridge and reader profiles`, `fix(seal): preserve trailing punctuation in excerpt match`).
- **CLI contract**: Keep `stdout` valid structured JSON (`ok`, `data`, `error_code`, `repair_hints`) with deterministic exit codes.
- **Bilingual docs**: Update both `README.md` and `README.zh-CN.md` whenever adding or changing CLI commands, flags, MCP tools, or error codes.
