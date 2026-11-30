# 离线改进前后对照

本报告保留前一轮实现的对照结果。之后按 Pamu 思路调整压缩预算的独立基线和新指标，见 [压缩策略专项对照](compaction-comparison.md)。

改进前固定为 Git 提交 `febcf7e18fbb75c91cdb51b50e4eac69229f2a82`，改进后为本次工作区代码。完整模块指纹、固定用例指纹和原始结果见同目录 `comparison.json`。

使用同一脚本、同一环境、同一构造输入；未调用 LLM API。以下五项为定向回归用例，不能作为项目任务成功率。

| 用例 | 改进前 | 改进后 |
| --- | --- | --- |
| private_file_denied | 未通过 | 通过 |
| unlisted_child_secret_removed | 未通过 | 通过 |
| paused_goal_stays_paused | 未通过 | 通过 |
| invalid_arguments_rejected_before_approval | 通过 | 通过 |
| invalid_arguments_have_structured_status | 未通过 | 通过 |

## 压缩对照

| 固定摘要用例 | 改进前请求字符数 | 改进后请求字符数 | 改进前／后原句文本可见（固定夹具） |
| --- | --- | --- | --- |
| faithful_summary | 5824 | 5850 | True / True |
| omitted_constraint | 5687 | 5713 | False / False |
| pinned_constraint | 不支持 | 5756 | 不支持 / True |

遗漏约束的摘要是故意构造的反例，评测应判为失败。固定约束用例在旧版不支持，标为功能新增，不计算百分比提升。耗时只是单次诊断观测，不作为性能提升结论。

本次原始结果 [comparison.json](../.codeagent/comparison-957c2b2f/comparison.json)。
