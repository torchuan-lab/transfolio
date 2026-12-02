---
title: 本地推理量化
summary: 吞吐量结论限于批大小至少为 32
tags: [quantization, throughput]
---

# 本地推理量化

- 论文报告批大小为 32 时，4 位量化保留了基线准确率的 98.4% [S1]。这一准确率结果保留其原有实验范围。
- 播客在 32 个请求的批次上比较吞吐量 [S2]。复现实验将稳定吞吐量限定在批大小至少为 32 的条件下 [S3]。批大小为 1 时，吞吐量低于未量化基线 [S4]。

## 来源与引文

- [S1] `quantization-paper`: "At batch size 32, 4-bit quantization retained 98.4 percent of baseline accuracy."
- [S2] `quantization-podcast`: "The throughput comparison used a batch of 32 requests."
- [S3] `batch-size-challenge`: "The stable throughput result applied only at batch sizes of 32 or higher."
- [S4] `batch-size-challenge`: "At batch size 1, throughput fell below the unquantized baseline."
