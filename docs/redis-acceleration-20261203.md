# Redis 通知与缓存接入

2026-12-03 已接入 Redis，用于 Web 事件唤醒、跨实例审批与取消通知、记忆向量和查询向量共享缓存，以及固定事件游标的快照缓存。PostgreSQL 继续保存会话、审批、任务领取、执行回执和恢复状态。本轮未调用模型 API。

## 启动

安装更新后的依赖，启动项目提供的本机 Redis，再设置进程环境变量：

```powershell
python -m pip install -r requirements-postgres.txt
docker compose -f compose.redis.yml up -d
$env:CODEAGENT_REDIS_URL = 'redis://127.0.0.1:6379/0'
python trailcode.py serve --workspace . --port 8765
```

PostgreSQL 和模型 API 仍按 README 配置。CLI 与 Web 使用同一个 Redis 配置；未设置 `CODEAGENT_REDIS_URL` 时使用原有本地通知、数据库轮询和 SQLite 向量缓存。配置无效或 Redis 不可用时不会自动批准操作。

示例容器仅绑定本机回环地址，限制 128 MiB，允许淘汰缓存，不保存持久化快照。需要停止时运行 `docker compose -f compose.redis.yml down`。外部 Redis 可使用带认证的 `redis://` 或 `rediss://` URL，配置放在私有环境中；程序不打印 Redis URL 或异常正文。环境配置、模型权重及本地缓存继续由 `.gitignore` 排除。

## 数据分工

| 数据 | Redis 的作用 | 正确性依据 |
| --- | --- | --- |
| 新消息、新事件、审批变化、取消 | Pub/Sub 唤醒等待中的线程 | 收到通知后重新读取 PostgreSQL，不从消息直接授予权限 |
| 记忆向量 | 多进程共享，TTL 24 小时 | 当前记忆集合、内容及版本指纹、模型身份共同确定缓存键 |
| 查询向量 | 相同文本和模型复用，TTL 1 小时 | 查询和模型身份的哈希；不保存查询明文作为键 |
| Web 历史事件快照 | 同一 run 和固定游标重复读取时复用，TTL 60 秒 | 先在 PostgreSQL 核对用户归属、当前状态及游标，再使用精确版本的缓存 |
| 审批最终状态、任务归属、检查点 | 不迁移为 Redis 权威记录 | PostgreSQL 事务和原有恢复逻辑 |

快照缓存的是历史事件列表，运行状态和待审批列表每次仍从 PostgreSQL 读取。快照有 256 KiB 上限；超限直接读取数据库，不截断内容。各命名空间按工作区和用户隔离，缓存不能绕过原有资源归属检查。

## 通知与回退

每个 WebService 使用一个 Redis 订阅线程，SSE 连接和执行线程通过本地 Condition 等待。数据库状态成功提交后才发送通知。等待前记录通知版本，查询后再等待，避免查询与等待之间到达的通知被漏掉。

Redis 订阅健康时，审批、取消、队列和 SSE 的等待使用通知唤醒，并且最多每 2 秒重新核对数据库。断连时退回原轮询间隔；连接恢复后重新订阅。网络请求设置短连接/读超时、不执行客户端自动重试，失败后使用短冷却期避免连续阻塞。

Redis Pub/Sub 采用最多一次投递，订阅断开时通知可能丢失。因此定期核对和 PostgreSQL 持久事件游标继续保留；浏览器刷新或断线后仍按原游标补发。[Redis 官方投递语义](https://redis.io/docs/latest/develop/pubsub/)

同一服务实例内，即使不配置 Redis，本地通知也能唤醒审批和 SSE 等待者。跨实例通知由 Redis 提供；这次没有把任务事务锁替换成 Redis 锁。

## 向量复用与失效

记忆检索仍先读取原始存储提供的当前记录和审核状态。pending、stale、已删除的记忆不会因缓存存在而重新进入候选，模型选中后的新鲜度复核保持不变。

记忆向量键包括模型身份、记忆名、内容/版本指纹及所属工作区和用户。更换模型、修改记忆或版本变化会使用新键，旧键到期淘汰。查询向量只取决于查询文本和模型，因此不需要随记忆正文变化失效。

缓存读取会检查向量数值和维度；损坏或不匹配的数据会被忽略或删除。既有 SQLite 向量命中后会自动填充 Redis，无需重新编码才能开始共享。Redis 不可用时，记忆向量使用既有 SQLite 缓存；查询向量重新计算。缓存失败不应阻断已可用的向量检索，也不被报告成模型 API 错误。

检索诊断新增 `query_cache_hit`、`cache_backend` 和 `redis_failures`。`cache_backend=redis` 表示配置的缓存层，若同时出现 `redis_failures`，本轮可能已经使用 SQLite 回退。

## 验证结果

新增 18 项 Redis 专项，包括真实 Redis 双客户端通知、连接断开后重新订阅、共享向量与 TTL、不可达服务器回退，以及真实 PostgreSQL 下的跨实例审批、取消、丢通知补查和用户隔离。18 项全部通过。

完整回归启用了隔离 PostgreSQL、Redis、临时数据库创建和 Windows 进程测试：248 项中 245 通过、1 个既有窗口断言失败、2 个符号链接用例因当前环境限制跳过，耗时 39.805 秒。失败仍为 `test_context_window_and_pins_restore_from_durable_checkpoint` 期待 16,384、实际 327,680；本次保留此前决定，没有修改。页面脚本 3 项通过。

最初在受限网络环境运行的旧代码基线出现 7 个错误、2 个失败，集中在本机模拟 HTTP 请求；原日志保留在本机，不作为 Redis 引入的回归结论。允许本机网络后，18 项原有记忆检索专项全部通过；完整回归也没有这些 HTTP 错误。上述结果不代表已完成真实模型、规模并发或生产延迟验收。

## 前后对照

使用独立 Redis/PG 容器和相同构造输入进行一次对照，没有调用真实模型或 BGE：

| 指标 | 未启用 Redis | 启用 Redis |
| --- | ---: | ---: |
| 审批等待的 1.05 秒观察窗口内，审批状态 SELECT 次数 | 8 | 2 |
| 同一已完成运行，连续读取三次快照的事件 SELECT 次数 | 3 | 1 |
| 8 条固定记忆、相同查询搜索 5 次，编码器调用次数 | 6 | 2 |
| 上述编码器处理的文本数量 | 13 | 9 |

这些数据证明本组减少了轮询、重复事件读取及重复编码。编码器是计数夹具，不能将调用次数减少解释为真实 BGE 推理延迟降幅，也不能声称整体 Agent 响应速度提高相同比例。原始对照结果见[测量](test-artifacts/redis-20261203/measurements.json)。

## 文件与复测

主要实现为 `redis_runtime.py`、`memory_retrieval.py`、`web_runtime.py`；配置为 `compose.redis.yml` 和 `requirements.txt`；专项为 `tests/test_redis_runtime.py`，独立测量为 `evals/redis_probe.py`。

```powershell
# 以下两个 URL 必须指向隔离测试服务
$env:TRAILCODE_TEST_REDIS_URL = 'redis://127.0.0.1:<测试端口>/0'
$env:TRAILCODE_TEST_DATABASE_URL = 'postgresql://<测试用户>@127.0.0.1:<测试端口>/<测试库>'
$env:CODEAGENT_REDIS_URL = $env:TRAILCODE_TEST_REDIS_URL
python -B -m unittest discover -s tests -p test_redis_runtime.py -v
python -B evals/redis_probe.py --output <测量输出文件>
```

完整回归、专项及页面日志随[测试证据目录](test-artifacts/redis-20261203/validation.json)保存。测试容器已清理；本机开发 Redis 由使用者按上述命令启动。
