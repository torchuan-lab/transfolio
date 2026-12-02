---
title: 本地推理量化
summary: 准确率与吞吐量比较的实验条件
tags: [quantization, throughput]
---

# 本地推理量化

- 论文在批大小为 32 时测得，4 位量化保留了基线准确率的 98.4% [S1]。
- 播客中的吞吐量对比使用 32 个请求的批次 [S2]。这两份材料分别报告准确率与吞吐量，单请求吞吐量仍需验证。

## 来源与引文

- [S1] `quantization-paper`: "At batch size 32, 4-bit quantization retained 98.4 percent of baseline accuracy."
- [S2] `quantization-podcast`: "The throughput comparison used a batch of 32 requests."
