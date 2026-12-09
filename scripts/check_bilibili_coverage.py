#!/usr/bin/env python3
"""Run the offline suite and check Bilibili capture line coverage."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import tokenize
import trace
from pathlib import Path
from unittest.mock import patch

from check_capture_coverage import (
    PACKAGE,
    ROOT,
    changed_lines,
    executable_lines,
    has_git_identity,
    report,
    run_tests,
)

BASELINE = "7fd6912"
ADAPTER = PACKAGE / "adapters" / "bilibili.py"


def new_source_files() -> set[Path]:
    """Include new files in the coverage gate before they are staged."""
    result = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", "src/knowledge_wiki"],
        cwd=ROOT, capture_output=True, timeout=15, check=True,
    )
    return {ROOT / os.fsdecode(name) for name in result.stdout.split(b"\0") if name.endswith(b".py")}


def trace_suite() -> tuple[bool, dict[tuple[str, int], int]]:
    tracer = trace.Trace(count=True, trace=False, ignoredirs=(sys.base_prefix,))
    with tempfile.TemporaryDirectory(prefix="folio-bilibili-coverage-") as scratch:
        scratch_dir = Path(scratch).resolve()
        identity = {"NAME": "TransFolio Test", "EMAIL": "test@example.test"}
        git_env = {
            f"GIT_{role}_{key}": value
            for role in ("AUTHOR", "COMMITTER")
            for key, value in identity.items()
            if not os.environ.get(f"GIT_{role}_{key}")
        }
        if not has_git_identity(scratch_dir):
            config = scratch_dir / "gitconfig"
            config.write_text(f"[user]\n\tname = {identity['NAME']}\n\temail = {identity['EMAIL']}\n", encoding="utf-8")
            git_env["GIT_CONFIG_GLOBAL"] = str(config)
        with patch.dict(os.environ, git_env):
            tests = tracer.runfunc(run_tests)
    return tests.wasSuccessful(), tracer.results().counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default=BASELINE, help="Git base for changed-line coverage")
    parser.add_argument("--show-missing", action="store_true", help="Show uncovered source line numbers")
    args = parser.parse_args()
    try:
        changed = changed_lines(args.baseline)
        added = new_source_files()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Unable to measure changes from {args.baseline}: {exc}", file=sys.stderr)
        return 2
    if not ADAPTER.is_file():
        print("Cannot find adapters/bilibili.py", file=sys.stderr)
        return 2

    sys.path.insert(0, str(ROOT / "src"))
    passed, counts = trace_suite()
    if not passed:
        return 1

    changed_total = changed_hits = 0
    adapter_total = adapter_hits = 0
    missing_by_module: dict[str, set[int]] = {}
    for path in sorted(set(changed) | added | {ADAPTER}):
        with tokenize.open(path) as source:
            code = compile(source.read(), str(path), "exec", dont_inherit=True)
        executable = executable_lines(code)
        measured = executable if path in added else executable & changed.get(path, set())
        covered = {line for line in executable if (str(path), line) in counts}
        changed_total += len(measured)
        changed_hits += len(measured & covered)
        if path == ADAPTER:
            adapter_total = len(executable)
            adapter_hits = len(covered)
            measured = executable
        if missing := measured - covered:
            missing_by_module[str(path.relative_to(PACKAGE))] = missing

    changed_passed = report("All changed executable lines", changed_hits, changed_total, 90)
    adapter_passed = report("adapters/bilibili.py", adapter_hits, adapter_total, 85)
    if args.show_missing:
        for name, missing in missing_by_module.items():
            print(f"{name} uncovered: {', '.join(map(str, sorted(missing)))}")
    return 0 if changed_passed and adapter_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
