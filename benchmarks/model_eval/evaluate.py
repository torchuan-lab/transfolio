"""Run or compare public local model evaluation scorecards."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from benchmarks.model_eval.client import EvalClient, probe_hardware
    from benchmarks.model_eval.dataset import load_dataset
    from benchmarks.model_eval.tracks import TRACKS
else:
    from .client import EvalClient, probe_hardware
    from .dataset import load_dataset
    from .tracks import TRACKS


def compare(results_dir: Path) -> Path:
    cards = []
    for path in sorted(results_dir.rglob("scorecard.json")):
        try: card = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError): continue
        if "tracks" in card: cards.append((path, card))
    lines = ["# Model evaluation comparison", "", "| Model | Endpoint | Passed tracks |", "|---|---|---:|"]
    for path, card in cards:
        tracks = card.get("tracks", {})
        passed = sum(bool(value.get("passed")) for value in tracks.values())
        lines.append(f"| {card.get('model', path.parent.name)} | {card.get('endpoint', '')} | {passed}/{len(tracks)} |")
    target = results_dir / "comparison.md"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint"); parser.add_argument("--model")
    parser.add_argument("--dataset", type=Path); parser.add_argument("--tracks", default="t1,t2,t3,t4,t5,t6")
    parser.add_argument("--thinking", choices=("off", "on", "default"), default="off")
    parser.add_argument("--cache-store", choices=("off", "default"), default="off")
    parser.add_argument("--api-key-env"); parser.add_argument("--out-dir", type=Path, default=Path.cwd() / ".local/model-eval-runs")
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args(argv)
    if args.compare:
        print(compare(args.compare)); return 0
    if not args.endpoint or not args.model: parser.error("--endpoint and --model are required")
    dataset = load_dataset(args.dataset)
    client = EvalClient(args.endpoint, args.model, args.api_key_env, args.thinking, args.cache_store)
    selected = [name.strip().lower() for name in args.tracks.split(",") if name.strip()]
    unknown = set(selected) - set(TRACKS)
    if unknown: parser.error("unknown tracks: " + ", ".join(sorted(unknown)))
    results = {name: TRACKS[name](client, dataset) for name in selected}
    card = {"eval_kind": "llm", "model": args.model, "endpoint": args.endpoint, "created_at": datetime.now(timezone.utc).isoformat(),
            "thinking": args.thinking, "cache_store": args.cache_store, "hardware": probe_hardware(), "tracks": results,
            "passed": all(v["passed"] for v in results.values())}
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "scorecard.json").write_text(json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if card["passed"] else 1


if __name__ == "__main__": raise SystemExit(main())
