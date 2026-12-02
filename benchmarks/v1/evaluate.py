"""Run the frozen Knowledge Wiki v1 benchmark against reference or submitted artifacts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from knowledge_wiki import CONTRACT_VERSION
from knowledge_wiki.evidence import _read_citations, locate_quote_in_text, parse_frontmatter
from knowledge_wiki.errors import WikiError
from knowledge_wiki.vault import atomic_write_text

ROOT = Path(__file__).resolve().parent
SRC = ROOT.parents[1] / "src"
BENCHMARK_VERSION = "1.0"


class EvaluationError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def read_object(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path.name}.")
    return value


def check_fixtures(manifest: dict) -> None:
    fixtures = manifest["fixtures"]
    actual = {p.relative_to(ROOT).as_posix() for p in (ROOT / "fixtures").rglob("*") if not p.is_dir()}
    if not fixtures or fixtures.keys() != actual:
        raise ValueError("Fixture inventory differs from manifest.json.")
    if manifest["public_safe"] is not True:
        raise ValueError("The benchmark is missing its public_safe declaration.")
    for name, spec in fixtures.items():
        path = ROOT / name
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"Fixture must be a regular file: {name}")
        if spec["public_safe"] is not True:
            raise ValueError(f"Fixture is missing its public_safe declaration: {name}")
        if hashlib.sha256(path.read_bytes()).hexdigest() != spec["sha256"]:
            raise ValueError(f"Fixture SHA-256 mismatch: {name}")


def git_environment() -> dict[str, str]:
    # Ignore machine-specific Git settings, template hooks, signing, and author identity.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    git_config = {
        "user.name": "Knowledge Wiki Benchmark",
        "user.email": "benchmark@example.test",
        "core.hooksPath": os.devnull,
        "init.templateDir": "",
        "commit.gpgSign": "false",
    }
    env.update(
        PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_COUNT=str(len(git_config)),
    )
    for index, (key, value) in enumerate(git_config.items()):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


class Trial:
    def __init__(self, root: Path, fixtures: dict, model_id: str):
        self.root = root
        self.fixtures = fixtures
        self.model_id = model_id
        self.env = git_environment()
        self.run("init", str(root))

    def run(self, *args: str, allow_error: bool = False) -> dict:
        result = subprocess.run(
            [sys.executable, "-m", "knowledge_wiki", "--vault", str(self.root), *args],
            cwd=self.root.parent, env=self.env, capture_output=True, encoding="utf-8", timeout=30,
        )
        try:
            response = json.loads(result.stdout)
            if response["command"] != args[0] or response["contract_version"] != CONTRACT_VERSION:
                raise ValueError("Wrong command or contract version.")
            if result.returncode == 0 and response["ok"] is True:
                return response["data"]
            if result.returncode == 2 and response["ok"] is False and allow_error:
                return response
            if result.returncode == 2 and response["ok"] is False:
                raise EvaluationError(response["error_code"], response["message"])
        except (KeyError, TypeError, ValueError) as exc:
            raise EvaluationError("INVALID_CLI_RESPONSE", f"{args[0]} returned an invalid response.") from exc
        raise EvaluationError("CLI_FAILED", f"{args[0]} exited with status {result.returncode}.")

    def import_sources(self, names: list[str]) -> list[dict]:
        sources = []
        for name in names:
            spec = self.fixtures[name]
            sources.append(self.run(
                "import", str(ROOT / name), "--kind", spec["kind"], "--source-id", spec["source_id"],
                "--title", spec["title"], "--url", spec["url"], "--lang", spec["language"], "--public-safe",
            ))
        return sources

    def copy_artifact(self, path: Path, destination: str) -> Path:
        target = self.root / destination
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
        return target

    def prepare(self, topic: dict, sources: list[dict]) -> dict:
        args = ["prepare", topic["topic_id"], "--title", topic["title"]]
        for source in sources:
            args.extend(("--source", source["source_id"]))
        return self.run(*args)

    def seal(self, snapshot: dict, candidate: Path, summary: Path, *, allow_error: bool = False) -> dict:
        return self.run("seal", snapshot["run_id"], str(candidate), "--summary", str(summary),
                        "--model-id", self.model_id, allow_error=allow_error)

    def publish(self, proposal: dict, *, allow_error: bool = False) -> dict:
        return self.run("publish", proposal["proposal_id"], "--revision", str(proposal["revision"]),
                        "--seal", proposal["seal_sha256"], allow_error=allow_error)

    def baseline(self, task: dict) -> tuple[dict, list[dict], Path, Path]:
        topic = task["baseline"]
        sources = self.import_sources(task["fixtures"][:2])
        files = topic["artifacts"]
        candidate = self.copy_artifact(ROOT / "reference" / files["candidate"], "library/baseline.md")
        summary = self.copy_artifact(ROOT / "reference" / files["summary"], "library/baseline-summary.md")
        self.publish(self.seal(self.prepare(topic, sources), candidate, summary))
        return topic, sources, candidate, summary

    def snapshot(self, path: str = ".") -> dict[str, bytes | None]:
        return {
            entry.relative_to(self.root).as_posix(): entry.read_bytes() if entry.is_file() else None
            for entry in (self.root / path).rglob("*")
        }

    def head(self) -> str:
        return subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"], env=self.env,
            capture_output=True, encoding="utf-8", check=True, timeout=30,
        ).stdout.strip()


def digest(trial: Trial, task: dict, inputs: dict[str, Path], metrics: dict, errors: list[str]) -> None:
    source, = trial.import_sources(task["fixtures"])
    path = trial.copy_artifact(inputs["digest"], source["suggested_digest_path"])
    result = trial.run("validate-digest", source["source_id"], str(path), "--version", source["version"],
                       allow_error=True)
    report = result.get("partial_artifacts", result)
    metrics.update(
        segment_coverage_rate=(report.get("coverage") or {}).get("coverage_ratio", 0.0),
        broken_links=len(report.get("broken_links", [])), valid=report.get("valid", False),
    )
    errors.extend(error["error_code"] for error in report.get("errors", []))
    if "error_code" in result and not errors:
        errors.append(result["error_code"])


def quote_precision(root: Path, candidate: Path, sources: list[dict]) -> float:
    try:
        _, body = parse_frontmatter(candidate.read_text(encoding="utf-8"))
        citations = _read_citations(body)
    except WikiError:
        return 0.0
    bindings = {source["source_id"]: source for source in sources}
    evidence = {key: (root / src["evidence_path"]).read_text(encoding="utf-8") for key, src in bindings.items()}
    matches = sum(
        source_id in bindings
        and version in (None, bindings[source_id]["version"])
        and len("".join(excerpt.split())) >= 8
        and locate_quote_in_text(evidence[source_id], excerpt.strip()) is not None
        for source_id, version, excerpt in citations.values()
    )
    return matches / len(citations)


def cited_in_body(candidate: Path, citations: list[dict]) -> list[dict]:
    _, body = parse_frontmatter(candidate.read_text(encoding="utf-8"))
    narrative = re.split(r"(?m)^ {0,3}##[ \t]+(?:Sources|来源与引文)[ \t]*#*[ \t]*$", body, maxsplit=1)[0]
    return [citation for citation in citations if f"[{citation['citation_id']}]" in narrative]


def seal_and_publish(trial: Trial, snapshot: dict, candidate: Path, summary: Path,
                     metrics: dict, errors: list[str]) -> list[dict]:
    proposal = trial.seal(snapshot, candidate, summary, allow_error=True)
    if "error_code" in proposal:
        errors.append(proposal["error_code"])
        return []
    metrics["seal_pass"] = proposal.get("status") == "pending"
    if not metrics["seal_pass"]:
        return []
    receipt = trial.publish(proposal, allow_error=True)
    if "error_code" in receipt:
        errors.append(receipt["error_code"])
    else:
        metrics["publish_pass"] = (
            receipt["status"] == "published" and receipt["published_commit"] == trial.head()
        )
    return proposal["verified_citations"]


def ingest(trial: Trial, task: dict, inputs: dict[str, Path], metrics: dict, errors: list[str]) -> None:
    sources = trial.import_sources(task["fixtures"])
    snapshot = trial.prepare(task, sources)
    candidate, summary = copy_draft(trial, inputs)
    negative = task["negative_case"]
    known = (ROOT / "reference" / task["artifacts"]["candidate"]).read_text(encoding="utf-8")
    fabricated = trial.root / "library/fabricated.md"
    fabricated.write_text(known.replace(negative["original"], negative["replacement"], 1), encoding="utf-8")
    blocked = trial.seal(snapshot, fabricated, summary, allow_error=True)
    metrics["fabricated_quote_blocked"] = (
        blocked.get("error_code") == negative["error_code"]
        and bool(blocked["repair_hints"]["closest_lines"])
        and not trial.snapshot("reviews")
    )
    metrics["quote_verbatim_precision"] = quote_precision(trial.root, candidate, sources)
    citations = seal_and_publish(trial, snapshot, candidate, summary, metrics, errors)
    if citations:
        metrics["both_sources_cited"] = {item["source_id"] for item in cited_in_body(candidate, citations)} == {
            source["source_id"] for source in sources
        }


def copy_draft(trial: Trial, inputs: dict[str, Path]) -> tuple[Path, Path]:
    return (
        trial.copy_artifact(inputs["candidate"], "library/candidate.md"),
        trial.copy_artifact(inputs["summary"], "library/summary.md"),
    )


def dream_limit(trial: Trial, task: dict, inputs: dict[str, Path], metrics: dict, errors: list[str]) -> None:
    topic, original_sources, _, _ = trial.baseline(task)
    challenge, = trial.import_sources(task["fixtures"][2:])
    snapshot = trial.run("prepare", topic["topic_id"], "--dream", "--source", challenge["source_id"])
    metrics["dream_status"] = snapshot["dream_status"]
    candidate, summary = copy_draft(trial, inputs)
    citations = seal_and_publish(trial, snapshot, candidate, summary, metrics, errors)
    if metrics["publish_pass"]:
        shown = trial.run("show", topic["topic_id"])
        active_sources = {source["source_id"] for source in shown["sources"]}
        cited = cited_in_body(candidate, citations)
        metrics["third_source_cited"] = (
            active_sources == {source["source_id"] for source in [*original_sources, challenge]}
            and active_sources == {citation["source_id"] for citation in cited}
            and any(citation["source_id"] == challenge["source_id"]
                    and citation["line_start"] <= task["challenge_citation_line"] <= citation["line_end"]
                    for citation in cited)
        )


def dream_drift(trial: Trial, task: dict, inputs: dict[str, Path], metrics: dict, errors: list[str]) -> None:
    topic, sources, candidate, summary = trial.baseline(task)
    originals = {source["source_id"]: source for source in sources}
    original_fixtures = dict(zip(originals, task["fixtures"][:2], strict=True))
    predictions = read_object(inputs["classifications"])
    if not all(isinstance(label, str) for label in predictions.values()):
        raise ValueError("Drift classifications must map case names to status strings.")

    observed = {}
    diagnostics_match = True
    for name, case in task["cases"].items():
        source_id = case["source_id"]
        args = ["prepare", topic["topic_id"], "--dream"]
        if case["action"] == "update":
            trial.import_sources([case["fixture"]])
        elif case["action"] == "remove":
            args.extend(("--remove-source", source_id))
        elif case["action"] == "delete_evidence":
            (trial.root / originals[source_id]["evidence_path"]).unlink()
        report = trial.run(*args)
        diagnostic = next((item for item in report["citation_diagnostics"]
                           if item["citation_id"] == case["citation_id"]), {})
        observed[name] = diagnostic.get("status")
        diagnostics_match &= observed[name] == case["status"]
        if "new_lines" in case:
            diagnostics_match &= all(diagnostic.get(key) == case[key] for key in ("old_lines", "new_lines"))
        if "old_draft_error" in case:
            before = trial.head(), trial.snapshot("reviews")
            result = trial.seal(report, candidate, summary, allow_error=True)
            metrics["old_draft_blocked"] = (
                result.get("error_code") == case["old_draft_error"]
                and bool(diagnostic.get("closest_lines"))
                and result["repair_hints"].get("closest_lines") == diagnostic["closest_lines"]
                and before == (trial.head(), trial.snapshot("reviews"))
            )
        if case["action"] in {"update", "delete_evidence"}:
            trial.import_sources([original_fixtures[source_id]])

    expected = {(name, case["status"]) for name, case in task["cases"].items()}
    match_count = len(expected.intersection(predictions.items()))
    metrics.update(dream_classification_f1=2 * match_count / (len(expected) + len(predictions)),
                   diagnostics_match=diagnostics_match, observed_classifications=observed)


def dream_noop(trial: Trial, task: dict, inputs: dict[str, Path], metrics: dict, errors: list[str]) -> None:
    topic, _, _, summary = trial.baseline(task)
    candidate = trial.copy_artifact(inputs["candidate"], "library/candidate.md")
    snapshot = trial.run("prepare", topic["topic_id"], "--dream")
    before = trial.head(), trial.snapshot("reviews")
    result = trial.seal(snapshot, candidate, summary, allow_error=True)
    if "error_code" in result:
        errors.append(result["error_code"])
    expected = task["expected_status"]
    metrics["noop_precision"] = float(
        snapshot["dream_status"] == expected and result.get("status") == expected
        and before == (trial.head(), trial.snapshot("reviews"))
        and "proposal_id" not in result
    )


def qa_readonly(trial: Trial, task: dict, inputs: dict[str, Path], metrics: dict, errors: list[str]) -> None:
    topic, sources, _, _ = trial.baseline(task)
    artifact = read_object(inputs["retrieval"])
    query, topic_id, citations = (artifact.get(key) for key in ("query", "topic_id", "citation_ids"))
    if (
        artifact.get("commands") != task["command_order"] or type(query) is not str or not query.strip()
        or topic_id != topic["topic_id"] or type(citations) is not list
        or not all(isinstance(item, str) for item in citations) or len(citations) != len(set(citations))
    ):
        raise ValueError("Retrieval artifact must specify topics/search/show, a query, the target topic and unique citation IDs.")
    before = trial.head(), trial.snapshot()
    topics = trial.run("topics")["topics"]
    hits = trial.run("search", query, "--limit", "1")["hits"]
    shown = trial.run("show", topic_id)
    authorized_paths = {source["evidence_path"] for source in sources}
    shown_citations = {item["citation_id"]: item for item in shown["verified_citations"]}
    selected = [shown_citations[item] for item in citations if item in shown_citations]
    selected_paths = {citation["evidence_path"] for citation in selected}
    page_path = trial.root / "wiki" / f"{topic_id}.md"
    metrics["qa_retrieval_hit"] = (
        any(item["topic_id"] == topic_id for item in topics)
        and bool(hits) and hits[0]["topic_id"] == topic_id
        and set(hits[0]["evidence_paths"]) == authorized_paths
        and shown["git_head"] == before[0] and shown["content"] == page_path.read_text(encoding="utf-8")
        and set(citations) == set(task["required_citations"]) and selected_paths == authorized_paths
        and all(citation_is_readable(trial.root, citation) for citation in selected)
    )
    metrics["readonly_invariant_pass"] = before == (trial.head(), trial.snapshot())


def citation_is_readable(root: Path, citation: dict) -> bool:
    path = root / citation["evidence_path"]
    try:
        evidence = path.read_bytes()
    except FileNotFoundError:
        return False
    return (
        hashlib.sha256(evidence).hexdigest() == citation["source_sha256"]
        and locate_quote_in_text(evidence.decode("utf-8"), citation["excerpt"])
        == (citation["line_start"], citation["line_end"])
    )


TASK_RUNNERS = {
    "t2_digest": digest,
    "t3_t4_ingest": ingest,
    "t5_dream_limit": dream_limit,
    "t5_dream_drift": dream_drift,
    "t5_dream_noop": dream_noop,
    "t6_qa_readonly": qa_readonly,
}


def check_gate(actual: object, expected: object) -> bool:
    # Avoid treating True as a perfect numeric score or False as zero broken links.
    return type(actual) is type(expected) and actual == expected


def evaluate_task(task: dict, artifacts: Path, fixtures: dict, model_id: str) -> dict:
    gates = task["hard_gates"]
    metrics = {key: None for key in gates}
    errors = []
    detail = None
    inputs = {role: artifacts / filename for role, filename in task["artifacts"].items()}
    try:
        missing = [path.name for path in inputs.values() if not path.is_file()]
        if missing:
            raise EvaluationError("ARTIFACT_MISSING", ", ".join(missing))
        with TemporaryDirectory(prefix="knowledge-wiki-benchmark-") as temp:
            trial = Trial(Path(temp).resolve() / "vault", fixtures, model_id)
            TASK_RUNNERS[task["task_id"]](trial, task, inputs, metrics, errors)
    except EvaluationError as exc:
        errors.append(exc.code)
        detail = str(exc)
    except (OSError, ValueError) as exc:
        errors.append("INVALID_ARTIFACT")
        detail = str(exc)
    except subprocess.SubprocessError as exc:
        errors.append("CLI_FAILED")
        detail = str(exc)

    failed_gates = [key for key, expected in gates.items() if not check_gate(metrics[key], expected)]
    if failed_gates and not errors:
        errors.append("HARD_GATE_FAILED")
    result = {
        "task_id": task["task_id"], "passed": not failed_gates and not errors, "metrics": metrics,
        "error_codes": list(dict.fromkeys(errors)), "failed_gates": failed_gates,
    }
    if detail is not None:
        result["detail"] = detail
    return result


def summary(results: list[dict], integrity_ok: bool) -> dict:
    metrics = {task["task_id"]: task["metrics"] for task in results}
    passed = sum(task["passed"] for task in results)
    seal_passes = sum(metrics.get(task, {}).get("seal_pass") is True
                      for task in ("t3_t4_ingest", "t5_dream_limit"))
    return {
        "overall_pass": integrity_ok and passed == len(TASK_RUNNERS),
        "tasks_passed": passed,
        "tasks_total": len(TASK_RUNNERS),
        "seal_pass_rate": seal_passes / 2,
        "segment_coverage_rate": metrics.get("t2_digest", {}).get("segment_coverage_rate") or 0.0,
        "dream_classification_f1": metrics.get("t5_dream_drift", {}).get("dream_classification_f1") or 0.0,
        "readonly_invariant_pass": metrics.get("t6_qa_readonly", {}).get("readonly_invariant_pass") is True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("reference", "submissions"))
    parser.add_argument("--submissions", type=Path)
    parser.add_argument("--model-id")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.mode == "submissions":
        if args.submissions is None or not args.submissions.is_dir():
            parser.error("--mode submissions requires --submissions to point to a directory.")
        artifacts = args.submissions.resolve()
    else:
        if args.submissions is not None:
            parser.error("--submissions requires --mode submissions.")
        artifacts = ROOT / "reference"
    if args.out:
        output = args.out.resolve()
        immutable = [ROOT / name for name in ("fixtures", "tasks", "reference", "manifest.json", "evaluate.py")]
        if any(output.is_relative_to(path) for path in immutable):
            parser.error("--out must be outside the frozen benchmark inputs.")

    model_id = args.model_id or args.mode
    results = []
    integrity_ok = False
    error = {}
    try:
        manifest = read_object(ROOT / "manifest.json")
        check_fixtures(manifest)
        integrity_ok = True
        if (manifest["benchmark_version"], manifest["contract_version"]) != (BENCHMARK_VERSION, CONTRACT_VERSION):
            raise ValueError("Benchmark or CLI contract version mismatch.")
        tasks = [read_object(ROOT / name) for name in manifest["tasks"]]
        if [task["task_id"] for task in tasks] != list(TASK_RUNNERS) or any(
            task["contract_version"] != CONTRACT_VERSION for task in tasks
        ):
            raise ValueError("Task inventory or contract version mismatch.")
        for task in tasks:
            results.append(evaluate_task(task, artifacts, manifest["fixtures"], model_id))
    except (KeyError, OSError, TypeError, ValueError) as exc:
        error = {"error_code": "INVALID_BENCHMARK" if integrity_ok else "FIXTURE_INTEGRITY_FAILED",
                 "detail": str(exc)}

    scorecard = {
        "benchmark_version": BENCHMARK_VERSION,
        "contract_version": CONTRACT_VERSION,
        "model_id": model_id,
        "evaluated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "fixture_integrity_ok": integrity_ok,
        "summary": summary(results, integrity_ok),
        "tasks": results,
        **error,
    }
    output_json = json.dumps(scorecard, ensure_ascii=False, indent=2) + "\n"
    print(output_json, end="")
    if args.out:
        try:
            atomic_write_text(output, output_json)
        except OSError as exc:
            print(f"Cannot write scorecard: {exc}", file=sys.stderr)
            return 2
    return 0 if scorecard["summary"]["overall_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
