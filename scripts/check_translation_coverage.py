#!/usr/bin/env python3
"""Enforce the offline P1 translation line-coverage gates with stdlib trace."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import tokenize
import trace
from pathlib import Path
from unittest.mock import patch

from check_digest_coverage import (
    PACKAGE,
    ROOT,
    changed_lines,
    cli_subprocess_runner,
    executable_lines,
    has_git_identity,
    report,
    run_tests,
)

BASELINE = "47ca0de"
MIN_CHANGED_COVERAGE = 90
MIN_DIGEST_COVERAGE = 85
MIN_ENTRY_POINT_COVERAGE = 80


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default=BASELINE, help="Git base for changed-line coverage")
    parser.add_argument("--show-missing", action="store_true", help="Show uncovered source line numbers")
    args = parser.parse_args()
    try:
        changed = changed_lines(args.baseline)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Unable to diff coverage baseline {args.baseline}: {exc}", file=sys.stderr)
        return 2

    sys.path.insert(0, str(ROOT / "src"))
    tracer = trace.Trace(count=True, trace=False, ignoredirs=(sys.base_prefix,))
    with tempfile.TemporaryDirectory(prefix="folio-translation-coverage-") as directory:
        scratch = Path(directory).resolve()
        git_env = {}
        if not has_git_identity(scratch):
            config = scratch / "gitconfig"
            config.write_text("[user]\n\tname = TransFolio Test\n\temail = test@example.com\n", encoding="utf-8")
            git_env["GIT_CONFIG_GLOBAL"] = str(config)
        with patch.dict(os.environ, git_env), patch("subprocess.run", cli_subprocess_runner(scratch)):
            tests = tracer.runfunc(run_tests)
        counts = set(tracer.results().counts)
        for child_report in scratch.glob("*.json"):
            counts.update(map(tuple, json.loads(child_report.read_text(encoding="utf-8"))))

    digest = PACKAGE / "digest.py"
    entry_points = (PACKAGE / "cli.py", PACKAGE / "mcp_server.py")
    measured = {}
    covered = {}
    for path in sorted(set(changed).union((digest, *entry_points))):
        with tokenize.open(path) as source:
            code = compile(source.read(), str(path), "exec", dont_inherit=True)
        executable = executable_lines(code)
        measured[path] = executable & changed.get(path, set())
        covered[path] = {line for line in executable if (str(path), line) in counts}
        if path == digest:
            digest_lines = executable

    hits = sum(len(lines & covered[path]) for path, lines in measured.items())
    total = sum(map(len, measured.values()))
    gates = [
        report("All changed executable lines", hits, total, MIN_CHANGED_COVERAGE),
        report(digest.name, len(covered[digest]), len(digest_lines), MIN_DIGEST_COVERAGE),
    ]
    for path in entry_points:
        lines = measured[path]
        gates.append(report(f"{path.name} changed domain", len(lines & covered[path]), len(lines),
                            MIN_ENTRY_POINT_COVERAGE))
    if args.show_missing:
        for path, lines in measured.items():
            missing = lines - covered[path]
            if missing:
                print(f"{path.relative_to(PACKAGE)} changed lines uncovered: {', '.join(map(str, sorted(missing)))}")
    return 0 if tests.wasSuccessful() and all(gates) else 1


if __name__ == "__main__":
    raise SystemExit(main())
