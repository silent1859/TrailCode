# Workflow触发情况逐项编号与保留（2026-11-30）

用户要求试行“每种触发情况单独编号，归并时逐项给出去向”。本轮已实施，并完成固定响应回放及离线验证，**新增真实API请求为0**。此前95次API报告属于本改动之前，不将本轮机制测试冒充真实模型质量或成本改善。

## 问题与变化

此前真实初审的同一候选同时指出：空列表从返回None变为IndexError，None输入从返回None变为TypeError。统一复核保留了候选编号，却只留下空列表触发；旧校验检查“每个候选都出现”，无法发现候选内部的第二种情况被漏掉。

现在流程仍为三次并行初审加一次统一复核，无候选仍只执行三次初审。

1. Workflow初审使用新的`AUDIT_SCHEMA`。每个finding必须在`triggers`显式列出已识别的condition、actual、expected；不再只把额外情况藏在reason中。单Agent使用的原五字段`FINDINGS_SCHEMA`保持原接口。
2. 程序按分支固定顺序、候选顺序和情况顺序，分配`candidate-001`及`trigger-001-01`、`trigger-001-02`等编号。模型不负责生成这些ID。
3. 统一复核必须对每个trigger_id恰好给出一次confirmed、rejected或unverified，附explanation。confirmed需要一条可定位的新侧代码引文；其余状态可以没有引文，但必须明确说明结论。
4. 校验拒绝漏号、未知号、重复号、跨组借号、缺少确认引文及与触发结论不一致的组状态。漏掉None对应编号时，反馈例如`Missing trigger decisions: trigger-001-02`。
5. 最终`groups[].triggers`由程序从初审记录重建：保留每个ID对应的原condition/actual/expected，补上复核状态和证据。即使复核用一个决定列出多个ID，程序也逐项展开，不能通过重新描述覆盖掉其中一种情况。

这是“对初审明确列出的结构化情况防止归并丢项”，不保证初审找全情况，也不证明每个确认/驳回判断语义正确。若模型在reason中提到某情况，却未在triggers列出，程序仍没有通用语义证明能力；需要真实输出复核。

## 已确认根因与待核验情况并存

同一候选可以同时包含不同结论，例如：

| 情况 | 复核状态 | 返回行为 |
| --- | --- | --- |
| items=[] | confirmed | 根因可以进入findings，保留这一情况及证据 |
| items is None | unverified | 原描述保留，进入unverified_triggers，整份review_status仍为needs_evidence |

因此，“一个根因已确认”不意味着其所有情况都已验证。`WORKFLOW_INSTRUCTION`已说明需要汇报具体触发情况和`unverified_triggers`。原`findings`与`unverified_findings`五字段报告接口保留，详细情况在`groups`和新增顶层`unverified_triggers`中可查。

`counts`新增reported_triggers、confirmed_triggers、rejected_triggers、unverified_triggers，属于结构数量，不作为模型语义成功率。

## 缓存与资源约束

- 初审和统一复核使用`triggers:v2`步骤标签及新Schema，旧日志原数据保留，但缺少结构化情况的旧初审不能复用为新合同结果。旧日志续跑会重新执行初审；同版本失败续跑仍可复用已完成初审，完成后的同版本缓存也可直接复用。
- 缓存读取时继续做Schema和交叉引用校验；即使缓存JSON有效，少一个情况编号也拒绝，不用旧缓存掩盖遗漏。
- Workflow仍沿用最多一次格式/合同纠正，未改为上下文摘要模块的三次纠正。
- 每路最多3条finding，每finding最多4个已列出情况，三路最多9候选/36情况；超出结构范围的响应拒绝，不由后端静默截断。
- 结构字段增加，Workflow初审输出预留由1,400提高到4,096，统一复核由4,096提高到8,192；普通单Agent审查仍为1,400。它们是请求上限，**实际token及延迟未测量**，不据此声称节约或等成本。

## 验证与证据

| 检查 | 结果 |
| --- | --- |
| 新增触发专项 | **11项通过** |
| Workflow归并、触发、恢复专项 | **28项全部通过** |
| 相关评测/验收/Workflow回归 | **58项全部通过** |
| 最终完整Python离线，启用隔离数据库与Windows进程检查 | **192项：191通过、1失败、0跳过；33.582秒** |
| Node页面脚本 | **3项全部通过** |
| 两份既有样例的单Agent/Workflow固定回放 | 两种模式各2个有效执行；位置匹配通过，语义success_rate仍为null |
| 新增真实模型请求 | **0** |

专项验证：同一候选两种情况都保留；漏第二种情况时纠正或失败而不保存半份归并；未知/重复/跨组ID拒绝；确认必须有真实diff引文；组状态与情况状态一致；已确认根因附待核验情况仍needs_evidence；明确驳回保留原描述及说明；初审缺少triggers拒绝；缓存中漏情况也拒绝；旧初审格式不被悄悄当成新数据复用。

### 固定响应回放的比较边界

[回放证据](test-artifacts/workflow-triggers-20261130/replay.json)复核了原95次测试保存的真实候选/归并结果：旧候选覆盖校验确实接受了漏None的结果。新校验在显式提供两种初审情况的固定输入上，拒绝缺少`trigger-001-02`的决定，并在完整决定下保留两种情况。

新结构化初审及复核响应由测试夹具提供，**不是将旧reason自动拆成结构化情况的新模型结果**。该回放只证明新合同能阻断已编号情况的遗漏；真实模型是否能完整列出情况、正确复核及控制误报，需要后续API验收。

`evals/review.json`仅同步Workflow固定响应的新结构，原diff、expected标签及单Agent响应保持一致。历史旧Workflow回放输入不自动转换为新Schema，使用旧回放工具时需要显式提供新合同夹具；旧输出和原指标保留。

### 完整回归中出现的Windows长路径限制

首轮完整集192项中190通过、2失败，其中一项仍是旧窗口预期断言，另一项是worktree中的edit_file未生效。额外诊断捕获了真实错误：检查点`originals`目录创建返回`WinError 206`（文件名或扩展名太长）。

同一测试在较长测试临时目录下可复现，改为较短的项目内`.codeagent/wftmp`后通过；文件工具、检查点和该集成测试源码没有为此修改。随后在短路径测试配置下完整重跑，剩余1项旧窗口断言失败。

长路径限制并未修复，深层真实工作区也可能遇到该限制；不能将改短测试路径写成产品修复。首轮失败、长短路径诊断及最终结果都保留，见[初次日志](test-artifacts/workflow-triggers-20261130/offline-initial.log)、[长路径诊断](test-artifacts/workflow-triggers-20261130/long-path-diagnostic.log)、[短路径诊断](test-artifacts/workflow-triggers-20261130/short-path-diagnostic.log)。临时数据库均在finally中停止并自动移除。

最终唯一失败仍为`tests/test_postgres_recovery.py`第581行期待旧默认窗口16,384，实际327,680。本轮未修改该旧断言或把它计作通过。

## 保存位置

- [验证汇总](test-artifacts/workflow-triggers-20261130/validation.json)、[最终离线日志](test-artifacts/workflow-triggers-20261130/offline-final.log)、[页面日志](test-artifacts/workflow-triggers-20261130/web.log)、[离线审查回放汇总](test-artifacts/workflow-triggers-20261130/benchmark-summary.json)。发布文件SHA-256见同目录manifest。
- 改动前模块/夹具快照：`.codeagent/workflow-trigger-before-20261130/`。本机专项日志、离线审查产物和诊断脚本保存在`.codeagent/`。
- 此前连续分段摘要的生产代码未在本轮修改；分页说明、来源短编号、跨轮失败抑制仍按讨论暂缓。新的分段与Workflow机制均尚未真实API复测。
