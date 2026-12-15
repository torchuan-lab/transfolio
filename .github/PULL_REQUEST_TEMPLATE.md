## Summary

<!-- Briefly describe what this PR changes and why. -->

## Type of Change

- [ ] Bug fix
- [ ] New feature / capture adapter
- [ ] Refactor / performance improvement
- [ ] Documentation / CI / tooling

## Verification

Set up the lint tools, run the checks from the repository root, and paste the
results below. [Lint setup](https://github.com/torchuan-lab/transfolio/blob/main/CONTRIBUTING.md#code-style-and-lint)

```bash
ruff check .
bash -n install.sh
shellcheck install.sh
actionlint
```

Run the tests and reference benchmark with clean Python 3.11 or later.

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -q
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

- [ ] Ruff, Bash syntax, ShellCheck, and actionlint checks pass
- [ ] Unit test suite passes in a clean Python 3.11+ environment (zero network / no prebuilt `.venv`)
- [ ] `benchmarks/v1` reports `overall_pass: true` and `fixture_integrity_ok: true`

## Checklist (AGENTS.md Invariants)

- [ ] Core engine remains strictly Python 3.11+ standard library (optional capture deps degrade gracefully)
- [ ] Deterministic `seal` verification and read-only Q&A invariants preserved
- [ ] No plaintext secrets, cookies, tokens, or personal paths committed
- [ ] Updated both `README.md` and `README.zh-CN.md` if CLI commands, flags, MCP tools, or error codes changed
