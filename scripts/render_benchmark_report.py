#!/usr/bin/env python3
"""Render one or more Benchmark v1 scorecards as GitHub-Flavored Markdown."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REQUIRED = ("benchmark_version", "contract_version", "model_id", "fixture_integrity_ok", "summary", "tasks")


def load_scorecard(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read valid JSON scorecard {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"scorecard {path} must contain a JSON object")
    missing = [key for key in REQUIRED if key not in value]
    if missing:
        raise ValueError(f"scorecard {path} is missing required fields: {', '.join(missing)}")
    if not isinstance(value["summary"], dict) or not isinstance(value["tasks"], list):
        raise ValueError(f"scorecard {path} has invalid summary or tasks")
    return value


def render_markdown(scorecards: list[dict[str, object]]) -> str:
    cols = ["Model", "Benchmark", "Fixture Integrity", "Tasks Passed", "Seal Pass Rate", "Segment Coverage", "Dreaming F1", "Read-Only Invariant", "Overall"]
    out = ["| " + " | ".join(cols) + " |", "|" + "|".join(["---"] * len(cols)) + "|"]
    for card in scorecards:
        s = card["summary"]
        out.append("| " + " | ".join(map(str, [card["model_id"], card["benchmark_version"], card["fixture_integrity_ok"], f"{s.get('tasks_passed', '—')}/{s.get('tasks_total', '—')}", s.get("seal_pass_rate", "—"), s.get("segment_coverage_rate", "—"), s.get("dream_classification_f1", "—"), s.get("readonly_invariant_pass", "—"), s.get("overall_pass", "—")])) + " |")
    for card in scorecards:
        out += ["", f"### {card['model_id']} task breakdown", "", "| Task | Passed | Key metrics | Failed gates |", "|---|---:|---|---|"]
        for task in card["tasks"]:
            if not isinstance(task, dict):
                continue
            metrics = task.get("metrics", {})
            gates = task.get("failed_gates", [])
            metrics_text = json.dumps(metrics, sort_keys=True, ensure_ascii=False).replace("|", "\\|") if isinstance(metrics, dict) else str(metrics).replace("|", "\\|")
            out.append(f"| {task.get('task_id', '—')} | {task.get('passed', '—')} | `{metrics_text}` | {', '.join(map(str, gates)) if isinstance(gates, list) else gates} |")
    return "\n".join(out) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scorecards", nargs="+", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        result = render_markdown([load_scorecard(p) for p in args.scorecards])
        if args.out:
            args.out.write_text(result, encoding="utf-8")
        else:
            print(result, end="")
        return 0
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
