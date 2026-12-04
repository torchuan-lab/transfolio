#!/usr/bin/env python3
"""Check pull request Git metadata and summarize Python comments for review."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tokenize
from pathlib import Path

BRANCH_NAME = re.compile(r"[a-z0-9]+(?:[./-][a-z0-9]+)*")
COMMIT_SUBJECT = re.compile(
    rb"(?:feat|fix|refactor|refine|docs|test|chore)\([a-z][a-z0-9-]*\): \S.*"
)
NON_ASCII_TEXT = re.compile(rb"[^\x20-\x7e\t\r\n]")
NEW_HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
SUMMARY_LIMIT = 100


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], timeout=30)


def commit_errors(base: str, head: str) -> list[str]:
    records = git(
        "log", "--no-show-signature", "--encoding=UTF-8", "-z",
        "--format=%h%x00%P%x00%s%x00%B", f"{base}..{head}", "--",
    ).split(b"\0")[:-1]
    errors = []
    for commit, parents, subject, message in zip(
        records[::4], records[1::4], records[2::4], records[3::4], strict=True
    ):
        commit_id = commit.decode("ascii")
        if NON_ASCII_TEXT.search(message):
            errors.append(f"Commit {commit_id} must use ASCII in its subject, body, and footers.")
        if len(parents.split()) < 2 and not COMMIT_SUBJECT.fullmatch(subject):
            errors.append(f"Commit {commit_id} must use <type>(<scope>): <summary>.")
    return errors


def python_comment_locations(base: str, head: str) -> tuple[list[str], list[str]]:
    diff = git(
        "diff", "--raw", "--no-abbrev", "--find-renames", "--diff-filter=AMRT", "-z",
        f"{base}...{head}", "--", "*.py",
    )
    records = iter(diff.split(b"\0")[:-1])
    locations = []
    skipped = []
    for raw_header in records:
        old_mode, new_mode, old_blob, new_blob, status = raw_header.decode("ascii").split()
        path = next(records)
        if status.startswith("R"):
            path = next(records)
        was_regular = old_mode.startswith(":100")
        if not new_mode.startswith("100") or (was_regular and old_blob == new_blob):
            continue
        display_path = json.dumps(os.fsdecode(path))
        changed_lines = None
        if was_regular:
            patch = git(
                "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--text",
                "--unified=0", old_blob, new_blob, "--",
            )
            changed_lines = set()
            for match in NEW_HUNK.finditer(patch):
                start = int(match[1])
                changed_lines.update(range(start, start + int(match[2] or b"1")))
        source = git("cat-file", "blob", new_blob)
        try:
            comments = [
                token.start[0]
                for token in tokenize.tokenize(io.BytesIO(source).readline)
                if token.type == tokenize.COMMENT
            ]
        except (SyntaxError, tokenize.TokenError, UnicodeError):
            skipped.append(display_path)
            continue
        locations.extend(
            f"{display_path}:{line}"
            for line in comments
            if changed_lines is None or line in changed_lines
        )
    return locations, skipped


def comment_summary(locations: list[str], skipped: list[str]) -> str:
    lines = ["### Python comment review", ""]
    if locations:
        lines.append(f"{len(locations)} comment line(s) to review for necessity and accuracy.")
        lines.extend(["", *(f"    {location}" for location in locations[:SUMMARY_LIMIT]), ""])
        if len(locations) > SUMMARY_LIMIT:
            lines.append(f"Showing the first {SUMMARY_LIMIT} locations.")
    else:
        lines.append("No Python comments found on added or changed lines.")
    if skipped:
        lines.extend([
            "",
            f"{len(skipped)} Python file(s) could not be tokenized. Review comments in these files:",
            "",
            *(f"    {path}" for path in skipped[:SUMMARY_LIMIT]),
        ])
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--branch", required=True)
    args = parser.parse_args()

    base = git("rev-parse", "--verify", "--end-of-options", f"{args.base}^{{commit}}").decode().strip()
    head = git("rev-parse", "--verify", "--end-of-options", f"{args.head}^{{commit}}").decode().strip()
    errors = commit_errors(base, head)
    if not BRANCH_NAME.fullmatch(args.branch):
        errors.insert(0, "Branch names must use lowercase ASCII letters, digits, and / . - separators.")

    summary = comment_summary(*python_comment_locations(base, head))
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as output:
            output.write(summary)
    else:
        print(summary, end="")

    for error in errors:
        print(f"::error::{error}", file=sys.stderr)
    if not errors:
        print("Pull request Git metadata passed.")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
