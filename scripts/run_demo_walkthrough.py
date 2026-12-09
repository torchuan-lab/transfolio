#!/usr/bin/env python3
"""Run TransFolio's four-act offline demo in a disposable Vault."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    pacing = parser.add_mutually_exclusive_group()
    pacing.add_argument("--fast", action="store_true")
    pacing.add_argument("--paced", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(PYTHONPATH=str(ROOT / "src"), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
    narration: list[str] = []

    def emit(line: str) -> None:
        narration.append(line)
        if not args.json:
            print(line, flush=True)

    def run(vault: Path, *argv: str) -> dict:
        proc = subprocess.run([sys.executable, "-m", "knowledge_wiki", "--vault", str(vault), *argv], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        try:
            obj = json.loads(proc.stdout)
        except ValueError as exc:
            raise AssertionError(f"{argv[0]} did not return JSON: {proc.stderr}") from exc
        if proc.returncode not in (0, 2):
            raise AssertionError(f"{argv[0]} exited {proc.returncode}: {proc.stderr}")
        return obj

    def pause() -> None:
        if args.paced and not args.json:
            time.sleep(0.6)

    try:
        with tempfile.TemporaryDirectory(prefix="transfolio-walkthrough-") as td:
            vault = Path(td) / "demo-vault"
            demo = run(vault, "demo", str(vault))
            if not demo.get("ok"):
                raise AssertionError("folio demo failed")
            data = demo["data"]
            emit("Act 1 — Demo Vault: local-inference published; podcast digest validated; Dreaming proposal pending.")
            pause()
            prep = run(vault, "prepare", "hallucination-check", "--source", "demo-quantization-paper", "--title", "Hallucination Check")
            if not prep.get("ok"):
                raise AssertionError("prepare failed")
            run_id = prep["data"]["run_id"]
            bad_dir = vault / "library" / "_walkthrough-bad"
            bad_dir.mkdir(parents=True, exist_ok=True)
            candidate, summary = bad_dir / "candidate.md", bad_dir / "summary.md"
            candidate.write_text('---\ntitle: Hallucination Check\nsummary: Deliberately altered evidence.\ntags: [demo]\n---\n\nAccuracy was 99.9 percent [S1].\n\n## Sources\n- [S1] `demo-quantization-paper`: "Quantization retained 99.9 percent of accuracy at batch size 32."\n', encoding="utf-8")
            summary.write_text("Deliberate hallucination demonstration.\n", encoding="utf-8")
            sealed = run(vault, "seal", run_id, str(candidate), "--summary", str(summary))
            hints = sealed.get("repair_hints", {})
            closest = hints.get("closest_lines", [])
            if sealed.get("ok") is not False or sealed.get("error_code") != "QUOTE_NOT_FOUND" or not closest:
                raise AssertionError(f"hallucination was not blocked with closest_lines: {sealed}")
            emit("Act 2 — Hallucination blocked: QUOTE_NOT_FOUND with closest_lines.")
            pause()
            proposal = data["pending_dream_proposal"]
            review = run(vault, "review", proposal["proposal_id"])
            if not review.get("ok"):
                raise AssertionError("Dreaming review failed")
            rd = review["data"]
            card = rd.get("review_card", {})
            emit("Act 3 — Dreaming review: " + json.dumps({"dream_status": rd.get("dream_status"), "citation_count": rd.get("citation_count", card.get("citation_count")), "review_card_summary": {key: card.get(key) for key in ("title", "operation", "status", "summary_excerpt")}}, ensure_ascii=False))
            pause()
            before = run(vault, "status")["data"].get("git_head")
            for command in (("topics",), ("search", "quantization"), ("show", "local-inference")):
                if not run(vault, *command).get("ok"):
                    raise AssertionError(f"read-only command failed: {command}")
            after = run(vault, "status")["data"].get("git_head")
            if not before or before != after:
                raise AssertionError("read-only commands changed Git HEAD")
            emit("Act 4 — Read-only Q&A: topics, search, show; Git HEAD unchanged.")
            result = {"demo_ok": True, "topic": "local-inference", "digest_valid": data["digest"]["valid"], "hallucination_blocked": True, "error_code": sealed["error_code"], "closest_lines_count": len(closest), "dream_review_ok": True, "dream_status": rd.get("dream_status"), "citation_count": rd.get("citation_count", card.get("citation_count")), "review_card_summary": {key: card.get(key) for key in ("title", "operation", "status", "summary_excerpt")}, "readonly_head_unchanged": True, "acts": narration}
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        return 0
    except (AssertionError, KeyError, OSError, TypeError, ValueError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"Walkthrough failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
