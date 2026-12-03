## Summary

<!-- Briefly describe what this PR changes and why. -->

## Type of Change

- [ ] Bug fix
- [ ] New feature / capture adapter
- [ ] Refactor / performance improvement
- [ ] Documentation / CI / tooling

## Verification

Run both required gates from the repository root and paste the summary below:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -q
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference
```

- [ ] Unit test suite passes in a clean Python 3.11+ environment (zero network / no prebuilt `.venv`)
- [ ] `benchmarks/v1` reports `overall_pass: true` and `fixture_integrity_ok: true`

## Checklist (AGENTS.md Invariants)

- [ ] Core engine remains strictly Python 3.11+ standard library (optional capture deps degrade gracefully)
- [ ] Deterministic `seal` verification and read-only Q&A invariants preserved
- [ ] No plaintext secrets, cookies, tokens, or personal paths committed
- [ ] Updated both `README.md` and `README.zh-CN.md` if CLI commands, flags, MCP tools, or error codes changed
