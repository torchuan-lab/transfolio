#!/usr/bin/env python3
"""Run the offline suite and verify earnings IR changed-line and core coverage."""

from __future__ import annotations

import argparse
import subprocess
import sys
import tokenize

from check_bilibili_coverage import new_source_files, trace_suite
from check_capture_coverage import (
    PACKAGE,
    ROOT,
    changed_lines,
    executable_lines,
    report,
)

BASELINE = "47ca0de"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default=BASELINE, help="Git base for changed-line coverage")
    parser.add_argument("--show-missing", action="store_true", help="Show uncovered source line numbers")
    args = parser.parse_args()
    try:
        changes = changed_lines(args.baseline)
        added_files = new_source_files()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Unable to measure changes from {args.baseline}: {exc}", file=sys.stderr)
        return 2

    sys.path.insert(0, str(ROOT / "src"))
    tests_passed, counts = trace_suite()
    changed_hits = changed_total = 0
    module_results = []
    for path in sorted(set(changes) | added_files):
        with tokenize.open(path) as source:
            code = compile(source.read(), str(path), "exec", dont_inherit=True)
        executable = executable_lines(code)
        counted = executable if path in added_files else executable & changes[path]
        covered = {line for line in executable if (str(path), line) in counts}
        changed_hits += len(counted & covered)
        changed_total += len(counted)
        module_results.append((str(path.relative_to(PACKAGE)), executable, covered, counted))

    gates = [report("All changed executable lines", changed_hits, changed_total, 90)]
    for name, executable, covered, counted in module_results:
        gates.append(report(name, len(covered), len(executable), 80))
        if args.show_missing:
            if missed := counted - covered:
                print(f"  Changed lines uncovered: {', '.join(map(str, sorted(missed)))}")
            if missed := (executable - counted) - covered:
                print(f"  Other lines uncovered: {', '.join(map(str, sorted(missed)))}")
    return 0 if tests_passed and all(gates) else 1


if __name__ == "__main__":
    raise SystemExit(main())
