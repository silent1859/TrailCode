# I29 混合检索实施、服务配置与验证

2026-11-29，对应改进项 12、22。已实现 BM25、BGE 服务／本地适配、RRF、缓存及召回接入。**后续已按用户要求下载并启用本地 BGE-M3，真实 CPU 候选验证通过，见 [下载与本地验证记录](local-bge-validation.md)。最终聊天模型选择及新增数据库场景仍待验收。** 下文保留服务对接阶段的配置和离线记录。

## 已解决的实现问题

旧候选生成仅比较名称、描述中的词，并在 PostgreSQL 层截取 64 条。即使后面加入向量排序，先被截掉的记录仍无法参与。现在 PostgreSQL 从当前工作区一次读取全部可召回记录，排除 pending、stale；本地文件记忆也先读取全部有效记录，再进入两路检索。旧接口为兼容保留，生产召回改走新的全量快照。

BM25 索引名称、描述和正文，使用词频饱和、文档长度归一化和非负 IDF；实验默认 k1=1.5、b=0.75。分词覆盖英文、snake_case／camelCase 标识符、中文单字及二字片段。这是当前启发式分词，未测定为最优。[BM25 框架参考](https://nlp.stanford.edu/IR-book/html/htmledition/okapi-bm25-a-non-binary-model-1.html)

向量分支将同一批全部有效记录的名称、描述、正文发送到配置的 Embeddings 服务，向量校验后做余弦排序。两路各取 Top20，再按 `sum(1/(60+rank))` 融合为最多 20 条。Top20、常数 60 均为可在构造器调整的实验起点，没有宣布参数最优。[RRF 定义参考](https://www.elastic.co/docs/reference/elasticsearch/rest-apis/reciprocal-rank-fusion)

候选附最多 160 字符的正文片段，仍遵守 5,000 字符目录预算。模型最多选五条、允许返回空；最终记忆注入仍限 2,500 字符。模型选择失效时，对当前候选做 BM25 回退并注明来源，不能当作模型选择成功。

## 服务查找与接入

已检查项目与上层 `.env`、相关进程环境变量、仓库引用及依赖。当前项目 `.env` 只有 `DEEPSEEK_API_KEY` 和 `DEEPSEEK_MODEL`，没有发现可复用的 BGE 配置。没有把聊天服务的凭据用于其他服务。

找到并核对了硅基流动的官方 Embeddings 接口：`https://api.siliconflow.cn/v1/embeddings`，支持模型 `BAAI/bge-m3`。[官方服务接口](https://api-docs.siliconflow.cn/docs/api/embeddings-post) BGE-M3 也可由已有的兼容服务提供，服务地址不写死在运行逻辑里。[BGE-M3 模型说明](https://huggingface.co/BAAI/bge-m3)

用户随后询问 Hugging Face：官方仓库确实公开提供模型，可用 sentence-transformers／FlagEmbedding 下载并在本机生成向量，主要 PyTorch 权重文件约 2.27 GB，见 [文件列表](https://huggingface.co/BAAI/bge-m3/tree/main)。本机运行不需要第三方 Embeddings API Key。HF 托管推理属于另一种部署方式，不能仅凭模型页推理入口就认定已验证原始向量接口。后续用户明确要求下载，现已完成本机权重及 CPU 资源验证，配置优先走本地模式，见 [实测记录](local-bge-validation.md)。

可将 [配置模板](bge-service.env.example) 中的变量合并到已有 `.env`，保留原聊天模型配置。远端方式需要 BGE 服务自身的凭据，不能从 DeepSeek Key 推导。后续已选择本地下载，追加 `CODEAGENT_BGE_LOCAL_PATH` 后优先本机编码，不依赖远端凭据；没有注册账号或购买服务额度。

| 配置 | 含义 |
| --- | --- |
| `CODEAGENT_BGE_BASE_URL` | 兼容服务根地址，可填 `/v1`，也接受完整 `/embeddings` 地址 |
| `CODEAGENT_BGE_MODEL` | 请求的模型，默认 `BAAI/bge-m3` |
| `CODEAGENT_BGE_API_KEY` | 该服务独立凭据；无鉴权的自有服务可为空 |
| `CODEAGENT_BGE_REVISION` | 确知的部署版本；未知时留空，不持久复用向量，避免将可变模型别名当固定版本 |
| `CODEAGENT_BGE_TIMEOUT` | 单次请求超时，默认 10 秒，并受轮次剩余时间约束 |
| `CODEAGENT_BGE_DIMENSION` | 可选预期维数，未填则从响应推定并检查一致性 |

服务调用使用现有 Python 标准库，没有新增安装依赖。每批最多 32 条输入，单次召回最多八次 Embeddings 请求；冷索引需要的请求超过上限时整体降级，不以部分语料的向量结果冒充全量召回。上限可在检索器构造器调整。HTTP 错误、错误编号、非有限／零向量、维数或模型不一致均保留可识别原因，明确降级。响应正文及请求凭据不写入诊断。Embeddings 请求和用量单独记录，不混成聊天模型 token。

## 索引同步及版本核验

SQLite 向量缓存按工作区路径、数据库工作区和 actor 隔离，保存记录名称、revision、含正文和来源状态的快照指纹、服务／模型／部署版本标识及向量。服务地址只保留指纹，缓存不保存记忆正文或 API Key。

每次召回先从权威存储取快照，按当前快照核对缓存，移除不再有效或模型不匹配的记录，重新编码变更项；全量删除后的下一次召回也清空缓存。此为召回时同步，不宣称数据库更正的同一事务会立即更新所有进程的本地缓存。缓存始终不决定哪些记录存在或有权限召回。

模型选完候选后，再读权威快照比较内容、revision 和状态；发生更正、删除、待复核或来源文件变化时，跳过旧候选。同轮复用已召回结果时仍核对，避免后台复核完成后继续注入旧快照。不会因此自动增加一次模型选择；新加入的记录在下一轮候选生成时参与。

额外发现 I33：旧流程在模型选择期间收到更正或删除后，仍会注入原来的记录。相同固定操作的前后比较中，更正和删除两种情形均由注入一条旧事实变为不注入；保留诊断，不把旧事实悄悄改写成模型未选择过的新事实。

## 实测范围与结果

七组构造候选用例中，六组存在相关项，一组没有相关项。以下仅为**目录预算后的候选覆盖率**，不是 Recall@5、最终回答质量或本轮真实 BGE 指标。

| 策略 | 六组平均候选覆盖 | 只在正文出现且位于第 79 项 | sign-in failure 同义例 |
| --- | --- | --- | --- |
| 名称排列，旧 64 条上限 | 0.167 | 0 | 0 |
| 旧关键词优先 | 0.667 | 0 | 0 |
| 本轮 BM25 | 0.833 | 1 | 0 |
| 本地 BGE dense／RRF，后续实测 | 1.000 | 1 | 1 |

新样例是在旧六组之外增加正文命中场景，原 `recall.json` 没有改题或改标注。不能与首轮真实 API 的最终 Recall@5 0.167／0.767 横向混算。原 sign-in 输入保留；后续真实本地 BGE 与 RRF 已将相关项召回到首位，但最终模型选择仍未测。

已通过 18 项混合检索专项，包含全量覆盖、正文、中英文标识符、RRF、固定测试向量接口、更新／删除／失效、模型与 revision 缓存、不同 actor、注入前更正、同轮删除、回退来源，以及本机 HTTP 服务的编号重排、错误及请求上限。测试向量是显式夹具，不是 BGE 生成的语义结果。

当前扩大离线回归共 146 项，118 项通过、28 项跳过。新增两项 PostgreSQL 全量／权限与选择期间更正的真实集成测试已准备，但本次未启用可用的隔离数据库，未执行；不能把 SQL mock 检查当作实际数据库验证。此前 91 项完整回归为历史不同配置，计数不累计。

测试中一项 SQLite 夹具因 `with sqlite3.connect()` 只结束事务而未关闭连接，导致 Windows 临时文件清理失败。已改用显式关闭，复跑通过；生产缓存连接本身也在 finally 关闭，原失败日志保留。Docker 检查受配置文件读取权限及默认 daemon 不可用影响，本次没有启动或修改业务容器。

## 产物与复现

- `.codeagent/hybrid-before-16b05a30/`：本轮前的召回、存储与旧评测快照及指纹。
- `.codeagent/hybrid-candidate-offline.json`：35 条策略／场景记录，其中 14 条 BGE／RRF 明确未运行，其余 21 条只测候选。
- `.codeagent/hybrid-freshness-comparison.json`：I33 更正／删除前后，新增 API 请求为零。
- `.codeagent/hybrid-targeted-final.log`、`hybrid-offline-final.log`：定向及扩大回归；原 `hybrid-tests.log` 保留夹具清理失败。

```powershell
python -B hybrid_retrieval_eval.py --output .codeagent/hybrid-candidates-new.json
```

上述命令默认不调用远端。后续真实 BGE 评测需配置服务，并显式增加 `--embedding-live --max-embedding-requests <确认的请求上限>`。它不调用聊天模型，最终选择与注入质量另测。已有 `retrieval_eval.py` 及首轮 API 入口继续显式保留旧候选策略以复现历史口径，不会因生产默认策略变化而把旧策略悄悄换成新版。

**当前状态：本地 BGE 下载、双路混合接入与已列出的真实 CPU 候选验证已完成。最新回归为 155 项中 127 通过、28 跳过。PostgreSQL 新增场景、最终聊天模型选择、更多语义样例、CUDA 及端到端成本仍待验收。**
