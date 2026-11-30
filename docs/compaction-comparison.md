# 压缩策略调整前后对照

相同构造历史，比较旧默认 50,000 字符预算与新默认 16,384 token 窗口。输入 token 为同一启发式估算器的结果，摘要使用预置响应，无真实 API 调用。

| 用例 | 估算输入 token 前→后 | 摘要请求前→后 | 约束保留前→后 | 原文回查前→后 |
| --- | --- | --- | --- | --- |
| faithful | 10852 → 4169 | 0 → 1 | True → True | True → True |
| omitted_constraint | 10852 → 4094 | 0 → 1 | True → False | True → True |
| pinned | 10961 → 4118 | 0 → 1 | True → True | True → True |

此次使用相同长历史，分别比较改动前后的默认策略。提前压缩降低了后续输入量，也增加摘要调用，并提前暴露模型摘要遗漏约束的风险。显式固定的约束独立保留。预置摘要只验证机制，不证明真实模型的质量、总 token 节约或费用下降。

本次原始结果及源文件指纹 [comparison.json](../.codeagent/compaction-comparison-254bf15f/comparison.json)。
