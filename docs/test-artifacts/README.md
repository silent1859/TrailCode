# 随项目发布的测试指标

这里保存报告对应的精简指标与离线日志，便于在 GitHub 核对结果。完整原始请求和响应、模型权重、虚拟环境及本机配置仍留在被忽略的 `.codeagent/` / `.env` 中。

| 测试轮次 | 报告 | 指标 |
| --- | --- | --- |
| 默认16K多轮与真实链路补测 | [报告](../multiturn-api-test-report.md) | [最终99次调用汇总](multiturn-16k/complete-summary.json)、[96次主评测](multiturn-16k/main-summary.json) |
| 窗口20倍、摘要十分之一、旧新版组件对照 | [报告](../window20x-compaction-test-report.md) | [最终96次调用汇总](window20x/complete-summary.json)、[91次主评测](window20x/main-summary.json)、[逐轮及契约审计](window20x/analysis.json)、[最终离线日志](window20x/offline-final.log) |

本轮最终96次真实API请求的已知用量为759,280 token，另2次用量未知。原12轮任务完成，但未触发摘要；长历史及组件对照的摘要因引用或结构问题未接纳，不能当作压缩成功。固定遗漏控制证明搜索与追加能力可用，不代表模型自主恢复成功率。完整离线回归161项中133通过、28跳过。

每个阶段统计单独保留，不能将主评测、补测和最终汇总重复相加。`manifest.json` 记录本机来源文件及发布文件的SHA256；来源哈希针对当时本机文件字节，不是跨平台源码安装校验。
