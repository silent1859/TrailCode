# TrailCode

TrailCode 是一个按 `s01`–`s17` 展示能力演进的 Python 编程 Agent。统一入口组合文件工具、审批、上下文、Skill、记忆、任务板、后台命令、队友、Workflow 和可选 Goal 验收。

讨论决定、实施问题和改进措施记录在 [改进清单](docs/improvement-plan.md)。测试覆盖及待验证事项也保留在该文件中。

测试结果见 [总体汇总](docs/test-results-summary.md) 和 [最新全新输入 API 测试](docs/fresh-api-test-report-20261130.md)；随仓库发布的精简指标JSON及离线日志见 [测试证据目录](docs/test-artifacts/README.md)。

## 安装与配置

需要 Python 3.10+、Git、ripgrep 和 PostgreSQL。完整集成入口会启用 PostgreSQL，文件内容保存需在 CLI 显式开启。以下示例在项目根目录的 PowerShell 中执行。

```powershell
python -m pip install -r requirements-postgres.txt
$env:DEEPSEEK_API_KEY = '<在本机设置>'
$env:CODEAGENT_DATABASE_URL = 'postgresql://<用户>:<密码>@127.0.0.1:5432/<数据库>'
$env:CODEAGENT_ORG_ID = 'local'
$env:CODEAGENT_ACTOR_ID = 'me'
```

`DEEPSEEK_MODEL` 可指定模型，默认值为代码中的 `deepseek-flash`，需与自己的服务端可用模型一致。`CODEAGENT_AUTO_MEMORY=off` 可关闭自动记忆提取。程序不会自动写入这些环境变量。

可选 Redis 加速已接入：共享记忆/查询向量缓存、Web 审批/取消/事件通知及固定游标的事件快照缓存。PostgreSQL 继续保存审批和恢复记录，Redis 不可用时自动回退。

```powershell
docker compose -f compose.redis.yml up -d
$env:CODEAGENT_REDIS_URL = 'redis://127.0.0.1:6379/0'
```

配置、缓存失效与实测见 [Redis 接入说明](docs/redis-acceleration-20261203.md)。18项专项通过；启用隔离数据库的完整248项为245通过、1个此前保留的窗口断言失败、2个符号链接条件跳过，页面3通过。未重新调用模型API。

数据库初始化会按顺序执行 `sql/` 中尚未安装的迁移。升级已有数据库前应保留备份。本轮新增迁移为 009–013。

```powershell
python trailcode.py --db-init
python trailcode.py --db-check
python trailcode.py --workspace . --db-save-content
```

`python s17_goal_loop.py` 也组合集成工具与 Goal。默认工具可用性不表示自动启动 Workflow；模型按任务决定是否调用。`/goal <验收条件>` 由用户设置目标，目标暂停后需 `/goal resume` 显式恢复。

## 会话、取消与还原

启动后会打印会话 ID。开启 `--db-save-content` 的会话可按 ID 恢复。

```powershell
python trailcode.py --workspace . --resume '<会话 UUID>'
```

载入原记录后，输入新消息发起下一轮。无法确认的旧工具操作会带上核验状态，不会因恢复而自动重放。正文被脱敏或因大小限制未保留的记录无法完整还原。

- `Ctrl+C` 停止当前前台轮次，保留会话及已完成改动；`/exit` 退出 CLI。后台独立队友不随前台轮次取消。
- 模型取消会停止本地等待并丢弃迟到响应；远端服务是否停止计算取决于提供方。Windows Shell 停止需要核验进程树清理，清理本身可能额外耗时。
- `--max-model-calls`、`--max-tool-calls`、`--timeout` 设置每轮预算。Workflow 和同步子 Agent 使用同一轮额度，独立后台队友使用各自预算。当前没有全局模型并发信号量。
- `/context` 查看上下文使用情况，`/context pin <约束>` 固定约束，`/context pins` 查看，`/context unpin <编号>` 移除。
- `/memory` 查看记忆，`/memory diagnostics` 查看本轮召回诊断。
- `/undo` 经一次用户确认后还原最近一个有文件改动的轮次，先核对全部文件。存在冲突时保留文件，显示冲突路径。原始字节保存在 `.codeagent/checkpoints/<session>/<turn>/originals/`。还原仅覆盖自身文件工具写入的内容，Shell 改动需另行核对。

上下文默认采用接近 Pamu Code 的窗口预算：按用户要求将默认窗口从 16,384 扩大 20 倍至 327,680 tokens，输出请求默认 4,096 tokens，最多占窗口的四分之一，再预留至少 512 tokens 或窗口 5% 的安全空间。可用输入预算的 80% 触发压缩，正常目标为 60%，服务端超限时的紧急目标为 45%。这些数字为保守估算，会使用当前模型最近八次服务端输入用量校正，不能等同于精确 tokenizer 计数。摘要输出独立按可用输入预算的十分之一计算，最少 512 tokens，已取消原 2,048 token 封顶；当前默认摘要上限为 30,720 tokens，实际消耗以服务端 usage 为准。

使用 `--context-window <实际窗口>` 或环境变量 `CODEAGENT_CONTEXT_WINDOW` 明确指定窗口。没有明确启动配置时，也可用 `/context window <tokens>` 设置会话窗口并随检查点保存。窗口至少为 4,096；若系统提示和全部工具定义本身已超预算，需要按实际服务设置更大窗口，程序不会丢弃当前用户要求或静默放大窗口。`--output-tokens` 设置输出请求预算。旧 `--context-chars <数量>` 显式启用字符预算兼容模式。

窗口20倍和摘要十分之一的早期复测中，原12轮任务完成，但长历史摘要仍被结构/引用校验拒绝，历史记录见 [复测报告](docs/window20x-compaction-test-report.md)。后续规则与分段机制调整后，全新输入测试已接纳摘要：同初始长历史三轮含摘要共106,662 token，raw为261,670，减少59.24%；首轮反而增加16.19%，且摘要仍有计数错误，完整范围见 [最新测试](docs/fresh-api-test-report-20261130.md)。

压缩保留当前请求、最近两个完整工具调用批次、固定约束和原文引用。目标和约束有单独的摘要字段，其余现有摘要及纠错格式保留；旧版六字段摘要仍可读取。摘要校验错误指出字段路径及具体原因；每批首次生成失败后最多纠正重试三次（合计四次生成），输入预算不足时提前停止。每次压缩最多八次模型请求尝试，重试计入上限，且同时受整轮额度约束。失败时原历史保留；普通压缩失败但原输入仍在硬预算内时可继续，紧急压缩失败则暂停。提前压缩会增加摘要调用，也可能丢失未固定的普通要求，离线效果与开销见 [本次压缩策略对照](docs/compaction-comparison.md)。

摘要输入采用接近PamuCode的连续覆盖机制：按可用输入预算打包完整旧记录，不再固定只取每条前1,600字符；单条过长时按连续字符区间分段，标明区间与全文长度，并携带前一批摘要继续处理。选中的旧记录及完整工具批次全部处理完、且达到压缩目标后才提交摘要；中途失败或额度耗尽不提交半份摘要。现有工具结果归档预览策略保留，片段数量不代表全文总数。离线回放记录见[连续分段实施与验证](docs/pamu-style-summary-chunking.md)。后续真实API测试中，单条20,647字符记录分两批完整覆盖，末尾更正保留；默认压力摘要也完整接收92个笔记片段，但把总数误写93。输入覆盖与模型事实准确性分别统计，见[最新报告](docs/fresh-api-test-report-20261130.md)。

摘要遗漏引用时，可由模型调用 `search_context_history` 在当前会话已保留的历史中查关键词，再用 `read_context_source` 回查原文。已有条目用 `correct_summary` 更正；完全漏掉的旧内容可用 `append_summary` 追加，必须引用此前已展示的原文，且不能跨摘要边界。此机制不能保证模型主动发现所有遗漏。默认评测不预先固定测试答案，手动固定组件对照需显式开启。

队友最多同时运行 4 个。可写任务使用独立 Git worktree；只读失联任务最多尝试 3 次，每次使用新任务执行编号，旧执行者不能提交完成结果。写任务失联后交由复核，不自动重跑。

worktree 自动清理默认关闭。启用 `--auto-clean-worktrees` 后，用 `/team integrated <teamjob_ID> <整合提交>` 登记已在主工作区整合并验证的提交；工具仍会核对任务完成、执行结束和自有进程退出证明、目录干净及提交祖先关系。缺少退出证明时保留目录；`/team` 显示证明、清理状态及原因。Windows 命令使用 Job Object 管理普通派生进程，此证明不覆盖外部服务或代理副作用；其他平台目前不生成同等级证明。清理在登记后和后台周期检查中触发，保留分支。`/team keep <teamjob_ID>` 可登记保留目录。

## 本地 Web

```powershell
python trailcode.py serve --workspace . --port 8765
```

打开 `http://127.0.0.1:8765`。页面可创建或切换会话、提交消息、查看流式结果、审批具体操作和停止运行。Web 使用 HTTP 控制、SSE 接收持久化事件；刷新载入快照后按游标补发。页面断开不停止后台执行，重复提交使用相同请求 ID。前台同会话消息依次执行，队友使用独立后台运行记录。

Web 为本机单用户服务，绑定 `127.0.0.1`，使用配置的组织和用户归属校验；没有远程登录或多用户认证。Web 会保存会话正文以支持刷新恢复，保留相同的敏感内容过滤和记录大小限制。`/exit` 为 CLI 专用；Web 断开只需关闭页面。

主要接口：`POST /sessions`、`POST /sessions/<id>/messages`、`GET /sessions/<id>`、`GET /runs/<id>/events?after=<seq>`、`POST /runs/<id>/cancel`、`POST /runs/<id>/approvals/<approval_id>`。提交体为 `{"request_id":"客户端稳定 ID","message":"消息"}`，审批体为 `{"approved":true}`。

## 安全与 Skill 信任

2026-12-01 加入四项防护：项目 Skill 内容信任、Shell 风险分类、统一执行策略，以及资料与指令边界。实现、验证口径与限制见[安全防护说明](docs/security-hardening-20261201.md)。

内置 Skill 随程序提供；工作区 `.codeagent/skills` 与 `--skills-dir` 指定的外部 Skill 均需用户逐项信任。未信任内容的描述和正文不会进入模型目录。以下命令在 CLI 或本地 Web 聊天中使用：

```text
/skills
/skills inspect project/example
/skills inspect project/example references/guide.md
/skills trust project/example
```

信任前展示来源、文件列表、内容指纹与清单正文；可用 `inspect` 查看清单中的其他文本文件。确认后按工作区、技能标识、目录和整个技能文件树的 SHA-256 记录信任。正文、引用文件或其他文件的增删改都会使后续加载失效，需重新确认；新增技能需要重启发现。信任记录在用户目录 `~/.trailcode/trusted_skills.json`，不随项目复制。模型没有授予信任的工具；无交互运行只读取已有信任，不自动批准。`list_skills` 返回当前可信目录。

Shell 分类区分简单读取、需要核对和直接拒绝，分别处理 PowerShell 与 POSIX 引号、分隔符及部分嵌套命令。识别到的提权、系统管理及部分根目录递归删除调用会被拒绝；其他 Shell 调用仍沿用逐次人工审批，简单读取也不自动放行。无交互任务的 `--allow-tool` 是该次任务的预授权，但不能绕过硬性拒绝规则。

文件路径与敏感目录检查集中到 `ExecutionPolicy`，主循环、执行前 Hook、文件工具及 Shell 启动处复核。CLI、Web、同步子 Agent、队友和后台命令共用这些检查；定时任务保留只读工具集合。模型请求统一加入资料与授权边界提示，其开销计入 Token 预算；旧会话恢复也适用。提示词、内容指纹与命令文本规则不构成操作系统沙箱，不能保证识别所有注入或阻止获批 Shell 的全部文件、网络访问。

## 离线执行与评测

普通无交互执行默认只允许读取类工具；`--allow-tool` 明确配置本次任务可用工具。允许写入或命令意味着为该无交互任务预先授权对应工具，请按实际任务指定。

```powershell
python trailcode.py run --workspace . --task-file task.txt --output .codeagent/run-001
python trailcode.py run --workspace . --task-file task.txt --output .codeagent/replay-001 --replay replay.json
python trailcode.py benchmark --suite evals/review.json --output .codeagent/review-001 --offline --repetitions 2
python retrieval_eval.py --output .codeagent/recall-evaluation.json
```

输出目录必须为空，单次执行生成 `result.json` 与 `events.jsonl`，记录任务、工具 Schema、实际加载 Skill、运行代码的指纹及调用和 token 统计。Replay JSON 是响应数组，每项可含 `content` 或 `tool_calls`；`match` 可按最后一条消息子串匹配并发 Workflow 的预置响应。

审查评测去掉 `--offline`、原检索评测增加 `--live` 才会调用聊天模型，并且必须显式设置 `--max-total-model-calls`。评测入口可读取项目 `.env` 中的模型配置；交互入口仍按前述环境变量配置。离线预置响应仅验证流程；原检索评测显式保留旧候选策略用于复现历史。`evals/recall.json` 包含截断、同义表达、无相关项、中英文、多相关项及选择数量上限用例。

生产记忆检索已接入全量 BM25、兼容服务的 BGE 向量与 RRF 融合。BGE 配置从项目 `.env` 或环境变量读取，使用独立 Key；缺服务时明确标为 BM25 降级。配置模板、缓存版本及待测范围见 [混合检索实施记录](docs/hybrid-memory-retrieval.md)。`hybrid_retrieval_eval.py --output <新文件>` 默认只测离线候选，不会调用远端；真实 Embeddings 需显式 `--embedding-live --max-embedding-requests <上限>`，不等同于最终模型选择评测。

本机已按用户要求下载固定版本 `BAAI/bge-m3`，在项目 `.env` 配置 `CODEAGENT_BGE_LOCAL_PATH` 后优先本地编码，无需 BGE API Key。使用 `.\.codeagent\bge-venv\Scripts\python.exe` 运行项目以加载已验证的依赖环境。CPU 向量、七组候选及配置接入实测见 [本地 BGE 验证](docs/local-bge-validation.md)；权重位于忽略目录，未加入 Git。

改进前后比较与完整验收矩阵见 [测试计划](docs/test-plan.md)，已测变化见 [离线对照报告](docs/offline-comparison.md)。可运行 `acceptance_eval.py --output <空目录>` 导出真实 Git 基线并进行同脚本比较，运行 `context_eval.py --output <文件>` 检查固定摘要下的约束保留、旧证据和分页。故意遗漏约束的反例应被评测判失败。

## 验证

```powershell
python -B -m unittest discover -s tests -q
node --test tests/web_client.test.cjs
```

默认跳过需要专用 PostgreSQL 和进程树终止权限的测试。要运行全部测试，应设置指向**隔离测试数据库**的 `TRAILCODE_TEST_DATABASE_URL`、`TRAILCODE_TEST_PROCESS_TREE=1` 和 `TRAILCODE_TEST_CREATE_DATABASE=1`。后者允许迁移测试创建并回收随机命名的临时数据库，需要测试库用户有相应权限。数据库测试会初始化 Schema、创建测试数据并中断用例自有连接，进程树测试只启动和停止自身创建的进程。没有模型 API 时也可执行这些测试；SDK 用例仅访问本机模拟 HTTP 服务。

2026-11-28 完整离线验收为 91 项 Python 和 3 项页面脚本通过，并已执行浏览器、终端及有界负载检查。完整入口在保守 16K 窗口下可能放不下全部工具，需要按实际模型配置窗口；摘要遗漏、同义检索及累计事件成本等限制和原始记录见 [离线验收报告](docs/offline-validation-report.md)。

2026-11-29 首轮真实 DeepSeek 测试已执行 40 次请求，覆盖服务兼容、压缩、审查、记忆提取和检索的有限用例；额外 3 项评测保护专项通过。模型摘要翻译导致精确文本评分不通过、短任务压缩总 token 上升、检索候选遗漏及 Workflow 重复报告等结果保留在 [真实 API 测试报告](docs/live-api-test-report.md)。本轮额度已用完，不能将初测视为全部质量验收通过。

集中查看全部指标、bad case、已处理问题和剩余验收，见 [总体测试指标与问题汇总](docs/test-results-summary.md)。

字面匹配、行号评分、关键词及回退归因的问题与修正见 [评测审计](docs/evaluation-audit.md)。本次新增 16 项反例，相关 53 项专项通过；与历史完整回归重叠，不累计计数。位置匹配和词命中仅作诊断，语义结论须核对证据。

review-changes 采用三路初审后统一复核归并，保存原候选、来源、触发证据及待核验项，早期实施记录见 [Workflow 统一复核](docs/workflow-reconciliation.md)。当前验证结果以下方逐项触发机制及最新API测试为准。

2026-11-30后续已将Workflow初审识别的每种触发情况单独编号。统一复核必须逐项确认、驳回或保留待核验；漏号/重号/跨组借号被拒绝，最终情况描述由程序从初审记录保留。即使根因已确认，只要仍有待核验情况，review_status仍为needs_evidence，并返回unverified_triggers。旧版缺少情况字段的缓存不能复用为新版结果，同版本续跑继续支持缓存；正常仍为三次初审加一次复核。实施与Windows长路径限制见[触发情况覆盖记录](docs/workflow-trigger-coverage.md)。最新三份真实API样例找到全部3个真实根因、29个触发编号均逐项处理，但一条确认条件过宽，另有缺少测试的待核验噪声；编号覆盖不能代替语义核验。完整回归201项200通过、1个既有旧窗口断言失败、0跳过，页面3通过，见[全新测试报告](docs/fresh-api-test-report-20261130.md)。

混合检索初次接入回归为 146 项中 118 通过、28 跳过，包含新增两项未执行的 PostgreSQL 场景。正文候选覆盖及选择期间更正／删除的旧快照拦截在该阶段离线验证；后续本地实测以下段为准。

后续本地 BGE 环境最终回归为 155 项中 127 通过、28 跳过。真实 CPU 候选平均覆盖 BM25 0.833→BGE／RRF 1.000，属于小样本候选结果；最终聊天模型空选及回答质量、更多语义、数据库新增场景和 CUDA 仍待验收。

当前 MCP 仍为进程内模拟服务。容器沙箱、多模型路由、Skill 新命令和全局模型并发限制保持此前暂缓或保留现状的决定。
