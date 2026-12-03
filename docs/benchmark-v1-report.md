# Benchmark v1 Report

Benchmark v1 is an offline, deterministic evaluation over immutable synthetic fixtures. It measures six tasks: `t2_digest` (transcript segment coverage), `t3_t4_ingest` (ingest and verbatim citation sealing, including fabricated quote rejection), `t5_dream_limit` (Dreaming boundary behavior), `t5_dream_drift` (evidence drift classification), `t5_dream_noop` (no-change behavior), and `t6_qa_readonly` (read-only Q&A invariants). Fixture hashes are checked before evaluation.

## Reference baseline

Reproduce and render the repository's actual reference run:

```bash
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode reference --out /tmp/ref-scorecard.json
python3 scripts/render_benchmark_report.py /tmp/ref-scorecard.json
```

The table below is generated from that verified scorecard; it reports no third-party model results.

<!-- REFERENCE SCORECARD START -->

| Model | Benchmark | Fixture Integrity | Tasks Passed | Seal Pass Rate | Segment Coverage | Dreaming F1 | Read-Only Invariant | Overall |
|---|---|---|---|---|---|---|---|---|
| reference | 1.0 | True | 6/6 | 1.0 | 1.0 | 1.0 | True | True |

### reference task breakdown

| Task | Passed | Key metrics | Failed gates |
|---|---:|---|---|
| t2_digest | True | `{"broken_links": 0, "segment_coverage_rate": 1.0, "valid": true}` |  |
| t3_t4_ingest | True | `{"both_sources_cited": true, "fabricated_quote_blocked": true, "publish_pass": true, "quote_verbatim_precision": 1.0, "seal_pass": true}` |  |
| t5_dream_limit | True | `{"dream_status": "revision_needed", "publish_pass": true, "seal_pass": true, "third_source_cited": true}` |  |
| t5_dream_drift | True | `{"diagnostics_match": true, "dream_classification_f1": 1.0, "observed_classifications": {"missing_quote": "QUOTE_MISSING", "removed": "SOURCE_REMOVED", "shifted": "ANCHOR_SHIFTED", "unavailable": "SOURCE_UNAVAILABLE"}, "old_draft_blocked": true}` |  |
| t5_dream_noop | True | `{"noop_precision": 1.0}` |  |
| t6_qa_readonly | True | `{"qa_retrieval_hit": true, "readonly_invariant_pass": true}` |  |

<!-- REFERENCE SCORECARD END -->

## Bring Your Own Model Scorecard

Real-model comparative submissions are open and reproducible. Generate artifacts matching the task schemas, then evaluate them with the model identifier you actually ran:

```bash
PYTHONPATH=src python3 benchmarks/v1/evaluate.py --mode submissions \
  --submissions /path/to/verified-model-outputs --model-id your-real-model-id --out /tmp/model-scorecard.json
python3 scripts/render_benchmark_report.py /tmp/ref-scorecard.json /tmp/model-scorecard.json
```

| Model | Benchmark | Fixture Integrity | Tasks Passed | Seal Pass Rate | Segment Coverage | Dreaming F1 | Read-Only Invariant | Overall |
|---|---|---|---|---|---|---|---|---|
| _Add a verified scorecard run_ | — | — | — | — | — | — | — | — |

Keep the original scorecard alongside published comparisons so readers can reproduce every displayed metric.
