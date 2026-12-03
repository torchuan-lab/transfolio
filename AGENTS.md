# TransFolio Agent & Contributor Guidelines

TransFolio is a local-first, auditable personal research wiki built on Obsidian Vaults, deterministic citation sealing, Dreaming drift detection, and Git-atomic transactions.

## Core Engineering Invariants (Do Not Break)

1. **Zero-Dependency Core Engine**: Keep core CLI, Vault state, `seal` verification, Dreaming, Git transactions, MCP server, and `benchmarks/v1/` strictly on the Python 3.11+ standard library. Third-party capture packages (`pypdf`, `trafilatura`, `yt-dlp`) are optional/isolated in `.venv/` and must degrade gracefully.
2. **File-as-System**: All durable state lives in human-readable local Markdown/JSON files and Git commits inside the user's Vault. Never introduce hidden databases or implicit global state.
3. **Deterministic Verification Before Publish**: Never relax `seal` verbatim excerpt matching, line/timestamp anchoring, or `QUOTE_NOT_FOUND` rejection.
4. **Strict Read-Only Q&A**: `topics`, `search`, `show`, `status`, `proposals`, and `evidence` must never mutate Vault files, proposals, or Git HEAD.
5. **No Plaintext Secrets**: Configuration, manifests, logs, status files, and Vault files must only store environment variable names (`api_key_env`), never secret values, cookies, or tokens.
6. **Guard Cost-Incurring Automation**: Headless auto-digest must preserve its triple-lock safety (global `enabled=false` default, subscription `mode=digest`, explicit `--with-digest`) and never auto-publish to formal `wiki/`.
7. **Privacy & Hygiene**: Never commit personal paths, real private emails, `.venv/`, `*.egg-info/`, or local scratch artifacts into Git. Put local planning or temporary files under `.local/` (excluded via `.git/info/exclude`).

## Required Verification Before Commit

Run both checks from the repository root with zero failures:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -q
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

- All unit tests (131+) must pass in a clean environment without requiring network access or a prebuilt `.venv`.
- Offline `benchmarks/v1` must report `overall_pass: true` and `fixture_integrity_ok: true`.

## Code & Commit Style

- Code comments and commit messages in English (`<type>(<scope>): <imperative summary>`).
- Keep CLI stdout as valid structured JSON (`ok`, `data`, `error_code`, `repair_hints`) with deterministic exit codes.
- Update both `README.md` and `README.zh-CN.md` whenever adding or changing CLI commands, flags, MCP tools, or error codes.
