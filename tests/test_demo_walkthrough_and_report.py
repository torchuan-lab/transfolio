import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DemoWalkthroughTests(unittest.TestCase):
    def test_fast_json_walkthrough(self):
        result = subprocess.run([sys.executable, str(ROOT / "scripts/run_demo_walkthrough.py"), "--fast", "--json"], cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertTrue(data["hallucination_blocked"])
        self.assertEqual(data["error_code"], "QUOTE_NOT_FOUND")
        self.assertGreater(data["closest_lines_count"], 0)
        self.assertTrue(data["dream_review_ok"])
        self.assertTrue(data["readonly_head_unchanged"])


class BenchmarkReportTests(unittest.TestCase):
    def test_single_multiple_and_output(self):
        from importlib.util import module_from_spec, spec_from_file_location
        spec = spec_from_file_location("render_report", ROOT / "scripts/render_benchmark_report.py")
        module = module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        cards = [
            {"benchmark_version": "1.0", "contract_version": "x", "model_id": "pass-model", "fixture_integrity_ok": True,
             "summary": {"tasks_passed": 6, "tasks_total": 6, "seal_pass_rate": 1.0, "segment_coverage_rate": .9, "dream_classification_f1": 1.0, "readonly_invariant_pass": True, "overall_pass": True},
             "tasks": [{"task_id": "t2_digest", "passed": True, "metrics": {"segment_coverage_rate": .9}, "failed_gates": []}]},
            {"benchmark_version": "1.0", "contract_version": "x", "model_id": "fail-model", "fixture_integrity_ok": True,
             "summary": {"tasks_passed": 5, "tasks_total": 6, "seal_pass_rate": .5, "segment_coverage_rate": .8, "dream_classification_f1": .5, "readonly_invariant_pass": False, "overall_pass": False},
             "tasks": [{"task_id": "t3_t4_ingest", "passed": False, "metrics": {"seal_pass": False}, "failed_gates": ["seal_pass"]}]},
        ]
        for selection in (cards[:1], cards):
            rendered = module.render_markdown(selection)
            self.assertIn("| Model | Benchmark | Fixture Integrity | Tasks Passed | Seal Pass Rate | Segment Coverage | Dreaming F1 | Read-Only Invariant | Overall |", rendered)
            self.assertIn(selection[0]["model_id"], rendered)
            self.assertIn("6/6", rendered)
            self.assertIn("1.0", rendered)
            self.assertIn("True", rendered)
            self.assertNotIn("—", rendered.split("\n", 2)[2])
            self.assertIn("Failed gates", rendered)
        self.assertIn("seal_pass", module.render_markdown(cards))
        with tempfile.TemporaryDirectory() as td:
            src, out = Path(td) / "score.json", Path(td) / "report.md"
            src.write_text(json.dumps(cards[0]), encoding="utf-8")
            proc = subprocess.run([sys.executable, str(ROOT / "scripts/render_benchmark_report.py"), str(src), "--out", str(out)], cwd=ROOT, capture_output=True, text=True, timeout=20)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("pass-model", out.read_text(encoding="utf-8"))

    def test_rejects_invalid_input(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.json"
            for content in ("{bad", "{}"):
                bad.write_text(content, encoding="utf-8")
                proc = subprocess.run([sys.executable, str(ROOT / "scripts/render_benchmark_report.py"), str(bad)], cwd=ROOT, capture_output=True, text=True, timeout=20)
                self.assertNotEqual(proc.returncode, 0)
                self.assertTrue(proc.stderr)


if __name__ == "__main__":
    unittest.main()
