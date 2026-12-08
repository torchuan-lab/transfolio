[中文文档](./README.zh-CN.md)

# Public model evaluation harness

`benchmarks/v1/` is the frozen suite for deterministic core invariants and fixture integrity. `benchmarks/model_eval/` is separate: it measures candidate local or remote models across six practical workloads (paper triage, source summarization, translation, visual understanding, earnings extraction, and speaker attribution).

All bundled examples are synthetic. The harness uses only Python's standard library. Private datasets can be mounted with the same JSON schema using `--dataset <dir>`.

## Quickstart

```sh
python3 benchmarks/model_eval/evaluate.py --endpoint http://127.0.0.1:8000/v1 --model local-model
python3 benchmarks/model_eval/evaluate.py --endpoint http://127.0.0.1:8000/v1 --model local-vlm --tracks t4
python3 benchmarks/model_eval/asr_eval.py --endpoint http://127.0.0.1:8001/v1 --model local-asr --audio ./episode.wav --glossary "Ada Lin,Northstar Lab"
python3 benchmarks/model_eval/evaluate.py --compare ./.local/model-eval-runs
```

Use `--api-key-env ENV_NAME` to read credentials from an environment variable. Results are written to `.local/model-eval-runs` by default. Set `--out-dir` to choose another location. The ASR runner requires `ffmpeg` and `ffprobe` on `PATH`.

Datasets contain `t1_papers.json`, `t2_sources.json`, `t3_translation.json`, `t4_visuals/manifest.json` and referenced images, `t5_earnings.json`, and `t6_speakers.json`. JSON structures follow the bundled fixtures.
