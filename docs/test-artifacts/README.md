# 随项目发布的测试指标

这里保存报告对应的精简指标与离线日志，便于在 GitHub 核对结果。完整原始请求和响应、模型权重、虚拟环境及本机配置仍留在被忽略的 `.codeagent/` / `.env` 中。

| 测试轮次 | 报告 | 指标 |
| --- | --- | --- |
| 2026-12-03 Redis通知与缓存 | [报告](../redis-acceleration-20261203.md) | [验证](redis-20261203/validation.json)、[测量](redis-20261203/measurements.json)、[完整日志](redis-20261203/offline.log)、[专项](redis-20261203/focused.log)、[哈希](redis-20261203/manifest.json) |
| 2026-11-30全新输入100次API | [报告](../fresh-api-test-report-20261130.md) | [汇总](fresh-20261130/summary.json)、[离线分析](fresh-20261130/analysis.json)、[语义复核](fresh-20261130/semantic-review.json)、[模型输出](fresh-20261130/case-results.json)、[离线日志](fresh-20261130/offline.log)、[哈希](fresh-20261130/manifest.json) |
| 2026-11-30Workflow逐项触发覆盖（零新增API） | [报告](../workflow-trigger-coverage.md) | [验证汇总](workflow-triggers-20261130/validation.json)、[回放](workflow-triggers-20261130/replay.json)、[最终日志](workflow-triggers-20261130/offline-final.log)、[长路径诊断](workflow-triggers-20261130/long-path-diagnostic.log) |
| 2026-11-30后续连续分段机制（零新增API） | [报告](../pamu-style-summary-chunking.md) | [覆盖回放](pamu-chunking-20261130/coverage.json)、[验证汇总](pamu-chunking-20261130/validation.json)、[离线日志](pamu-chunking-20261130/offline.log) |
| 2026-11-30当前修改后完整复测及补测 | [报告](../api-retest-20261130.md) | [最终95次汇总](retest-20261130/complete-summary.json)、[分析](retest-20261130/analysis.json)、[语义复核](retest-20261130/semantic-review.json)、[离线日志](retest-20261130/offline.log)、[本轮manifest](retest-20261130/manifest.json) |
| 默认16K多轮与真实链路补测 | [报告](../multiturn-api-test-report.md) | [最终99次调用汇总](multiturn-16k/complete-summary.json)、[96次主评测](multiturn-16k/main-summary.json) |
| 窗口20倍、摘要十分之一、旧新版组件对照 | [报告](../window20x-compaction-test-report.md) | [最终96次调用汇总](window20x/complete-summary.json)、[91次主评测](window20x/main-summary.json)、[逐轮及契约审计](window20x/analysis.json)、[最终离线日志](window20x/offline-final.log) |

最新全新输入100次API，已知676,884 token，另1次取消未知。新机制输入覆盖完整、13份配置答案正确；三轮压力对照含摘要减少59.24%，首轮增加16.19%。摘要计数、触发条件确认、临时记忆、额外召回与原文回查问题分别保留。完整离线201项200通过、1个既有窗口断言失败，页面3通过。详见新增一行，不与以下历史相加。

此前2026-11-30最终95次API的已知用量713,582 token，另1次取消用量未知。真实摘要接纳一次，同输入单次总token减少72.15%，但摘要样本数及提示回查仍有语义问题。完整离线171项为170通过、1个旧窗口断言失败、0跳过，页面3通过。

此前窗口20倍轮次最终96次真实API请求的已知用量为759,280 token，另2次用量未知。原12轮任务完成，但未触发摘要；长历史及组件对照的摘要因引用或结构问题未接纳，不能当作压缩成功。固定遗漏控制证明搜索与追加能力可用，不代表模型自主恢复成功率。该轮完整离线回归161项中133通过、28跳过。

每个阶段统计单独保留，不能将主评测、补测和最终汇总重复相加。`manifest.json` 记录本机来源文件及发布文件的SHA256；来源哈希针对当时本机文件字节，不是跨平台源码安装校验。
