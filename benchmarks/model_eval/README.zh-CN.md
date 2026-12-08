[English](./README.md)

# 公开模型评测工具

`benchmarks/v1/` 是冻结的评测套件，用于验证核心确定性不变量和样例完整性。`benchmarks/model_eval/` 与其独立，用于评估候选本地或远程模型在六类实际任务中的表现：论文筛选、来源摘要、翻译、图像理解、财报数据提取和说话人归属。

所有内置示例均为合成内容。工具仅使用 Python 标准库。可通过 `--dataset <dir>` 挂载符合相同 JSON 结构的私有数据集。

## 快速开始

```sh
python3 benchmarks/model_eval/evaluate.py --endpoint http://127.0.0.1:8000/v1 --model local-model
python3 benchmarks/model_eval/evaluate.py --endpoint http://127.0.0.1:8000/v1 --model local-vlm --tracks t4
python3 benchmarks/model_eval/asr_eval.py --endpoint http://127.0.0.1:8001/v1 --model local-asr --audio ./episode.wav --glossary "Ada Lin,Northstar Lab"
python3 benchmarks/model_eval/evaluate.py --compare ./.local/model-eval-runs
```

使用 `--api-key-env ENV_NAME` 从环境变量读取凭据。默认将结果写入 `.local/model-eval-runs`，也可用 `--out-dir` 指定其他目录。ASR 评测要求 `PATH` 中有 `ffmpeg` 和 `ffprobe`。

数据集包含 `t1_papers.json`、`t2_sources.json`、`t3_translation.json`、`t4_visuals/manifest.json` 及其引用的图像、`t5_earnings.json` 和 `t6_speakers.json`。JSON 结构与内置样例保持一致。
