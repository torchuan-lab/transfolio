# Contributing to TransFolio

Thank you for your interest in contributing to **TransFolio**! Before opening a pull request, please review the core engineering invariants in [AGENTS.md](./AGENTS.md).

Maintainers can find versioning, preview distribution, and publication steps in the [release policy](docs/release-policy.md).

## Core Engineering Invariants

1. **Zero-Dependency Core Engine**: Keep the core CLI, Vault state, `seal` verification, Dreaming, Git transactions, MCP server, and `benchmarks/v1/` strictly on the Python 3.11+ standard library. Optional capture dependencies (`pypdf`, `trafilatura`, `yt-dlp`) live in isolated `.venv/` and must degrade gracefully.
2. **File-as-System**: Durable state lives in human-readable Markdown/JSON files and Git commits inside the Vault — no hidden databases or implicit global state.
3. **Deterministic Verification Before Publish**: Never relax `seal` verbatim excerpt matching, line/timestamp anchoring, or `QUOTE_NOT_FOUND` rejection.
4. **Strict Read-Only Q&A**: `topics`, `search`, `show`, `status`, `proposals`, and `evidence` must never mutate Vault files, proposals, or Git `HEAD`.
5. **No Plaintext Secrets**: Only store environment variable names (`api_key_env`), never secret values, cookies, or tokens.
6. **Guard Cost-Incurring Automation**: Preserve triple-lock safety for auto-digest and never auto-publish to formal `wiki/`.
7. **Privacy & Hygiene**: Never commit personal paths, private emails, `.venv/`, `*.egg-info/`, or scratch files. Place local notes under `.local/` (git-ignored locally via `.git/info/exclude`).

## Development Setup

Before running the installer, creating the lint environment, or running tests,
check that `python3` on `PATH` is Python 3.11 or later. If it reports an older
version, put the directory containing a supported `python3` first on `PATH`.

```bash
python3 --version
git clone https://github.com/torchuan-lab/transfolio.git
cd transfolio

# Optional: run interactive bootstrap to install optional capture deps into ./.venv
./install.sh
```

You can run the core engine and full test suite directly with system Python 3.11+ and **zero external packages**:

```bash
PYTHONPATH=src python3 -m knowledge_wiki --help
```

## Code Style and Lint

Use the project conventions for Python, shell scripts, and GitHub Actions. [TransFolio coding style](docs/coding-style.md)

Set up lint tools from the repository root with Python 3.11 or later. The
temporary virtual environment holds the pinned development tools.

```bash
lint_env="$(mktemp -d "${TMPDIR:-/tmp}/transfolio-lint.XXXXXX")"
python3 -m venv "$lint_env"
source "$lint_env/bin/activate"
python -m pip install -r scripts/requirements-lint.txt
```

Download the actionlint archive for your platform and verify it against
`actionlint_1.7.12_checksums.txt` from the same release. Put the `actionlint`
executable on `PATH`, for example in `$lint_env/bin`. The active environment
also puts ShellCheck on `PATH` for actionlint's checks of workflow shell steps.
[actionlint v1.7.12 release](https://github.com/rhysd/actionlint/releases/tag/v1.7.12)

Run these checks from the repository root.

```bash
ruff check .
bash -n install.sh
shellcheck install.sh
actionlint
```

Use `ruff check --fix path/to/file.py` to apply Ruff's safe fixes and inspect
the diff. Use `ruff format path/to/file.py` when adding a Python file or
deliberately reformatting one. Deactivate the lint environment with `deactivate`
before running the clean-environment checks below.

## Branch Naming and Development Flow

- Start short-lived work branches from the latest upstream `main`. Open a pull request against `main` and keep each PR focused on one logical change.
- Use English words only in branch names.
- Name work branches `<type>/<short-slug>` or `<type>/<issue-number>-<short-slug>`. Use lowercase ASCII letters, digits, and hyphens in the slug. The type uses the commit types below. Examples include `feat/capture-chapters`, `fix/42-preserve-vault-path`, and `docs/release-guide`.
- Maintainers use `release/<X.Y.Z>` for release preparation and `hotfix/<short-slug>` for urgent fixes to a published version. Follow the [release policy](docs/release-policy.md#hotfixes) for the hotfix base, checks, and forward-port.
- Make follow-up commits on shared branches. Preserve published Git history and delete short-lived branches after their work is integrated.

## Required Verification Before Every PR

Run the [lint checks](#code-style-and-lint) and both commands below from the
repository root. After deactivating the lint environment, confirm that
`python3 --version` still reports Python 3.11 or later. Installer tests also
resolve `python3` from `PATH`. All checks must pass.

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -q
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

- All unit tests must pass in a clean environment with no network access and no prebuilt `.venv`.
- `benchmarks/v1` must report `"overall_pass": true` and `"fixture_integrity_ok": true`.

### GitHub Actions CI

All CI jobs (**Lint**, **Pull request policy**, and `test-and-benchmark`) run
inside the unified multi-stage Docker image defined by
[`docker/ci.Dockerfile`](docker/ci.Dockerfile), using its `lint` and `test`
targets. Checks run with `--network=none` and a read-only workspace mount on
both self-hosted macOS ARM64 hosts and GitHub-hosted Ubuntu runners. CI tests the
lower (`3.11`) and upper (`3.13`) Python bounds, while
[`.github/workflows/release.yml`](.github/workflows/release.yml) validates
Python `3.12`.

The **Lint** job checks Python, `install.sh`, and GitHub Actions workflows. It
follows the runner and event policy below and runs independently of the test
matrix, including for eligible documentation-only pull requests.

When CI runs for a pull request into `main`, **Pull request policy** checks branch and commit metadata and summarizes changes to Python comments. The test matrix is skipped when the PR diff is available and all changes are confined to `docs/**`, `README.zh-CN.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, or `SECURITY.md`. Changes to the English `README.md` trigger the full matrix because the release metadata check reads its MCP Registry ownership marker. If CI cannot compare the PR base and head, it also runs the full matrix.

| Event | Runner and Python test matrix |
| --- | --- |
| Private repository, push to `main` or pull request into `main` from a branch in this repository | Self-hosted macOS ARM64, Python 3.11, 3.13 |
| Manual run with **Run the Ubuntu matrix** selected | GitHub-hosted Ubuntu, Python 3.11, 3.13 |
| Public repository with automatic CI enabled, pull request into `main` | GitHub-hosted Ubuntu, Python 3.11, 3.13 |
| Public repository with automatic CI enabled, push to `main` | GitHub-hosted Ubuntu, Python 3.13 |

Private fork pull requests skip CI. With **Run the Ubuntu matrix** unchecked,
manual CI runs only in private repositories and uses self-hosted macOS. To
request Linux from the command line, run `gh workflow run ci.yml --ref main -f run_linux=true`.

Automatic CI in a public repository requires the repository Actions variable `TRANSFOLIO_CI_PUBLIC_LINUX=true`. Before making the repository public, remove the personal Mac runners from the repository. Workflow conditions alone cannot protect those runners from modified workflow definitions in fork pull requests.

Each test job runs the Benchmark v1 reference gate once through `TestBenchmarkV1` in the unit test suite. [CI workflow](.github/workflows/ci.yml)

## Adding a New Capture Adapter

Capture adapters live under `src/knowledge_wiki/adapters/` and inherit from `BaseAdapter` in `src/knowledge_wiki/adapters/base.py`:

1. Implement URL/input routing and normalized `evidence.md` generation with deterministic line or timestamp anchors.
2. Ensure optional third-party libraries degrade gracefully with clear `ErrorCode` and actionable `repair_hints`.
3. Add offline unit tests under `tests/` using synthetic fixtures / mocked `HttpFetcher` (never require live network in unit tests).
4. Document the new source type in both `README.md` and `README.zh-CN.md`.

## Code, CLI & Commit Conventions

- Use English only in commit subjects, bodies, and footers. Write subjects as `<type>(<scope>): <imperative summary>`. Keep the scope lowercase and the summary specific, such as `fix(seal): preserve trailing punctuation in excerpt matches`.
- Use `feat` for new behavior, `fix` for defects, `refactor` for internal restructuring, `refine` for improvements to existing behavior, `docs` for documentation, `test` for tests and `chore` for maintenance. Prefer project scopes such as `cli`, `capture`, `asr`, `digest`, `seal`, `dream`, `feed`, `mcp`, `installer`, `benchmark`, `skills`, `docs` and `studio`. Use `release` for release preparation.
- Make atomic commits and stage explicit paths with `git add <paths>`. When context matters, add a blank line and a body explaining the change. Use a final `Refs #42` line when helpful. For an approved incompatibility, add a `BREAKING CHANGE: <impact and migration>` footer after a blank line.
- Write clear code and keep comments sparse. Use English comments for non-obvious intent, constraints, or invariants. Update or remove related comments that become stale when changing code.
- **CLI contract**: Keep `stdout` valid structured JSON (`ok`, `data`, `error_code`, `repair_hints`) with deterministic exit codes.
- **Bilingual docs**: Update both `README.md` and `README.zh-CN.md` whenever adding or changing CLI commands, flags, MCP tools, or error codes.

## Pull Requests

1. Use the commit subject format for the PR title. Open a draft if the scope or implementation is still under review. Follow the [security policy](SECURITY.md) for private vulnerability reports.
2. Fill out the [PR template](.github/PULL_REQUEST_TEMPLATE.md). Explain what changed and why, link related issues, and put `Closes #42` in the PR description if merging the PR to `main` resolves the issue. Use `Refs #42` for related or partial work.
3. Describe user impact, risks, and any compatibility or migration steps. Call out changes to CLI or MCP contracts, Vault files, installer side effects, or bundled Skills. Follow the review requirements in [AGENTS.md](AGENTS.md) for high-impact changes. Add notable user-facing changes to `CHANGELOG.md` under `[Unreleased]`.
4. Paste the commands and results from [required verification](#required-verification-before-every-pr) and note any relevant manual checks. Update the branch if necessary and wait for applicable CI checks and maintainer approval on the version being merged. Resolve review comments before merge.
5. Use Squash and merge for ordinary PRs. Check that the proposed squash subject matches the convention and that the body preserves any breaking-change footer.
