#!/usr/bin/env python3
"""Run the offline suite under trace and enforce the llm-wiki v3 line thresholds."""

from __future__ import annotations

import argparse
import dis
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tokenize
import trace
from types import CodeType
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "knowledge_wiki"
BASELINE = "f02124a"
FULL_MODULES = {"query.py": 85, "lint.py": 85, "evidence.py": 85}
CHANGED_MODULES = {"publish.py": 80, "mcp_server.py": 80}
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def executable_lines(code: CodeType) -> set[int]:
    """Collect source lines with traceable instructions in nested code objects."""
    lines = {
        ins.positions.lineno
        for ins in dis.get_instructions(code)
        if ins.starts_line and ins.positions.lineno and ins.positions.lineno > 0
        and ins.opname not in {"RESUME", "RETURN_GENERATOR", "COPY_FREE_VARS"}
    }
    for constant in code.co_consts:
        if isinstance(constant, CodeType):
            lines.update(executable_lines(constant))
    return lines


def git_output(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=15, check=True,
    ).stdout


def changed_lines(baseline: str) -> dict[Path, set[int]]:
    package = str(PACKAGE.relative_to(ROOT))
    diff = git_output("diff", "--no-ext-diff", "--no-color", "--unified=0", baseline, "--", package)
    changed: dict[Path, set[int]] = {}
    path = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = ROOT / line[6:] if line.startswith("+++ b/") and line.endswith(".py") else None
        elif path is not None and (match := HUNK.match(line)):
            start, count = int(match[1]), int(match[2]) if match[2] is not None else 1
            changed.setdefault(path, set()).update(range(start, start + count))

    # Evaluate a new module before staging as well as after a commit.
    for filename in git_output("ls-files", "--others", "--exclude-standard", "-z", "--", package).split("\0"):
        if filename.endswith(".py"):
            path = ROOT / filename
            with tokenize.open(path) as source:
                changed[path] = set(range(1, len(source.readlines()) + 1))
    return changed


def report(label: str, hit: int, total: int, minimum: int) -> bool:
    percent = 100 * hit / total if total else 0.0
    passed = total > 0 and 100 * hit >= minimum * total
    print(f"{label:<42} {hit:>4}/{total:<4} {percent:6.2f}% (min {minimum}%) {'PASS' if passed else 'FAIL'}")
    return passed


def run_tests() -> unittest.TestResult:
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    return unittest.TextTestRunner(verbosity=0).run(suite)


def has_git_identity(cwd: Path) -> bool:
    """Check the Git configuration seen by freshly initialized test Vaults."""
    for key in ("user.name", "user.email"):
        result = subprocess.run(
            ["git", "config", "--get", key], cwd=cwd,
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return False
    return True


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
    with tempfile.TemporaryDirectory(prefix="folio-wiki-coverage-git-") as scratch:
        scratch_dir = Path(scratch)
        git_env = {}
        if not has_git_identity(scratch_dir):
            config = scratch_dir / "gitconfig"
            config.write_text("[user]\n\tname = TransFolio Test\n\temail = test@example.com\n", encoding="utf-8")
            git_env["GIT_CONFIG_GLOBAL"] = str(config)
        for role in ("AUTHOR", "COMMITTER"):
            git_env[f"GIT_{role}_NAME"] = os.environ.get(f"GIT_{role}_NAME") or "TransFolio Test"
            git_env[f"GIT_{role}_EMAIL"] = os.environ.get(f"GIT_{role}_EMAIL") or "test@example.com"
        with patch.dict(os.environ, git_env):
            tests = tracer.runfunc(run_tests)

    counts = tracer.results().counts
    paths = set(changed) | {PACKAGE / name for name in (*FULL_MODULES, *CHANGED_MODULES)}
    measurements = {}
    for path in sorted(paths):
        with tokenize.open(path) as source:
            code = compile(source.read(), str(path), "exec", dont_inherit=True)
        executable = executable_lines(code)
        measured = executable & changed.get(path, set())
        covered = {line for line in executable if (str(path), line) in counts}
        measurements[path] = measured, covered, executable

    hits = sum(len(measured & covered) for measured, covered, _ in measurements.values())
    total = sum(len(measured) for measured, _, _ in measurements.values())
    gates = [report("All changed executable lines", hits, total, 90)]
    for name, minimum in FULL_MODULES.items():
        _, covered, executable = measurements[PACKAGE / name]
        gates.append(report(name, len(covered), len(executable), minimum))
    for name, minimum in CHANGED_MODULES.items():
        measured, covered, _ = measurements[PACKAGE / name]
        gates.append(report(f"{name} (changed)", len(covered & measured), len(measured), minimum))
    if args.show_missing:
        for path, (measured, covered, executable) in measurements.items():
            name = str(path.relative_to(PACKAGE))
            missing = (executable if name in FULL_MODULES else measured) - covered
            if missing:
                print(f"{name} uncovered: {', '.join(map(str, sorted(missing)))}")
    return 0 if tests.wasSuccessful() and all(gates) else 1


if __name__ == "__main__":
    raise SystemExit(main())
