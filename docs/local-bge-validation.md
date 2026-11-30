# BGE-M3 下载、本地接入与真实向量验证

2026-11-29，用户要求下载并验证。已从 Hugging Face 下载固定版本，在项目独立环境中完成真实 CPU 推理、七组候选对照及配置接入验证。聊天模型与远端 Embeddings API 请求均为 0。

## 下载及环境

| 项目 | 实际值 |
| --- | --- |
| 官方模型 | [BAAI/bge-m3](https://huggingface.co/BAAI/bge-m3) |
| 固定提交 | `5617a9f61b028005a4858fdac845db406aefb181` |
| 目录 | `.codeagent/models/bge-m3-5617a9f61b02/` |
| 主权重大小 | 2,271,145,830 字节 |
| 本次十个模型／分词文件合计 | 2,293,315,801 字节，约 2.29 GB；未另下 ONNX、副检索头或图片 |
| 主权重 SHA-256 | `b5e0ce3470abf5ef3831aa1bd5553b486803e83251590ab7ff35a117cf6aad38` |
| 下载核验 | LFS 文件核对 Hub SHA-256；其他文件核对 Git blob ID，各文件另存 SHA-256 |
| 实测设备 | CPU，float32；启动设置 OMP／MKL 线程数 4，未验证 CUDA |
| Python／PyTorch | 3.11.7／2.15.0+cpu |
| Sentence Transformers／Transformers | 3.4.1／4.48.3 |
| Hugging Face Hub／NumPy | 0.36.2／1.26.4 |

下载脚本 `evals/download_bge.py` 固定提交、限制文件清单，支持断点续传及有限重试。模型加载前再次核对本地清单及文件校验和，使用 `local_files_only=True`、`trust_remote_code=False`。本地模型目录只读加载，验证时设置 Hub／Transformers 离线模式，没有向服务发送记忆内容。

独立环境为 `.codeagent/bge-venv/`，基础依赖通过 system-site-packages 复用，BGE、兼容 PyTorch 和项目所需 SDK 在此环境单独安装。系统环境仍为原 Torch 2.3.1／NumPy 2.4.6，没有升级旧项目或全局包。原 Adaptive-RAG 虚拟环境指向不存在的 Administrator Python，未修改该环境。

安装日志包含继承的无关全局包依赖冲突提示；BGE 相关模块导入、真实推理及本环境项目回归已通过，未声称整个继承环境的 pip check 零冲突。实际版本与安装记录保留。

## 实际向量与候选效果

四条中文／英文输入均生成 1024 维有限向量，归一化范数为 1。中文“登录失败时如何排查？”与对应英文问题的余弦相似度约 **0.8552**，与烤面包问题约 **0.3585**。这是一个双语示例，不能当作大规模语义准确率。

使用原有 `evals/hybrid_recall.json` 七组构造输入，每种策略一次；六组存在相关记忆，一组无相关记忆。评分依据私有标注中的稳定记录 ID。没有修改题目、注入同义词映射、调用聊天模型或使用测试假向量替代 BGE。

| 策略 | 目录预算后平均候选覆盖 | 候选前五平均覆盖 | 候选 MRR |
| --- | --- | --- | --- |
| 名称排列，旧上限 | 0.1667 | 0.1389 | 0.1667 |
| 旧关键词优先 | 0.6667 | 0.6389 | 0.6667 |
| BM25 | 0.8333 | 0.8056 | 0.8333 |
| 本地 BGE dense | **1.0000** | **0.9722** | **1.0000** |
| BGE＋BM25＋RRF | **1.0000** | **0.9722** | **1.0000** |

`sign-in failure` 同义用例：BM25 无命中；真实 BGE 与 RRF 均将 `memory-074` 放在首位，候选覆盖 0→1。此前人工补入候选的诊断没有参与本次生成，本次相关项由实际向量检索取得。

候选前五覆盖不是模型最终 Recall@5。六条相关记忆但最多选五条的场景，其前五覆盖上限就是 5/6，不能写成评分失败。全目录覆盖、候选前五和模型最终注入是不同阶段。

本集 RRF 与单独 BGE 的指标相同，未体现额外质量提升。无相关记忆的 shipping address 查询，BM25 无候选，BGE／RRF 仍返回 20 条近邻；这些均为无关候选，不是已经发生的无关注入。后续必须检验真实模型能否空选，没有擅自根据单个负例设相似度阈值。

## 耗时、调用与集成边界

同一验证进程首次模型加载（含校验及构建）约 **13.672 秒**；四条 smoke 输入含加载共 **14.047 秒**。完整脚本共 **28 次本地 encode**、2,249 个实际分词 token，累计 encode 阶段约 **8.922 秒**。这些是本机单次诊断，不是 P50／P95 或生产容量指标，也不是 API 计费 token。

对照按策略顺序运行，dense 首次可能建立文档缓存，紧随的 hybrid 可复用，缓存命中数在逐条记录中保存。不能把这些不同冷热条件的耗时直接解释为算法加速。

已验证真实 `ProjectMemory` 候选→固定选择第 0 项→本地注入，以及同轮重复使用不新增编码。另通过项目 `.env` 默认工厂加载，确认 `effective_mode=hybrid`，没有退回 BM25。这里的选择是固定夹具，不证明聊天模型会自主选对。

配置接入首次出现默认 Hugging Face 缓存位置不可写的提示；已为未指定 HF_HOME 的本地加载设置项目内缓存路径，复测没有该提示，仍完全离线。第一次日志保留，没有将缓存提示当作语义模型失败。

本次添加 `local_bge.py`，按批次检查取消；超出 token 上限时明确失败，不静默截断。模型快照身份包含提交、权重指纹、精度及长度设置，沿用现有内容／revision 缓存核验。远端请求数保持 0，本地 encode 另计，不把本机推理冒充 API 调用。

新增 9 项本地后端及评测模式检查，与此前混合检索专项共 27 项通过。收尾检查明确阻止 `--embedding-live` 在本地配置优先时悄悄变成离线推理，应使用 `--local-model` 明确选择本地。在独立 BGE 环境最终回归：**155 项中 127 通过、28 跳过**，31.791 秒。数据库／进程专项未启用，两个新增 PostgreSQL 场景仍在跳过范围；历史全量 91 项属于不同配置，不累计。

## 启用和复现

项目 `.env` 已追加本地路径、CPU、batch_size=4、max_length=8192；原文件已有内容逐字节保留，未复制或输出原密钥。显式本地路径优先于远端 Embeddings 配置。

使用本项目独立环境启动，避免系统旧 Python 缺少本地模型依赖而降级：

```powershell
.\.codeagent\bge-venv\Scripts\python.exe trailcode.py
```

只复现本地候选验证（输出使用新目录）：

```powershell
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'
$env:OMP_NUM_THREADS = '4'
$env:MKL_NUM_THREADS = '4'
.\.codeagent\bge-venv\Scripts\python.exe -B evals/validate_local_bge.py --model .codeagent/models/bge-m3-5617a9f61b02 --device cpu --output .codeagent/bge-local-validation-new
```

模型与依赖保存在 Git 忽略目录，没有将 2.29 GB 权重加入仓库。离线回归继续不加载真实模型；真实向量验证单独运行、单独留证。

## 原始产物与剩余工作

- 模型目录内 `download-manifest.json`、`hub-metadata.json`：来源、版本及文件指纹。
- `.codeagent/bge-local-validation/`：smoke、35 条候选策略记录、固定选择集成及 summary。
- `.codeagent/bge-configured-integration-final.json`：从 `.env` 默认接入的真实后端复测；初次记录另存保留。
- `.codeagent/bge-download.log`、`bge-install.log`、`bge-torch-install.log`、`bge-runtime-install.log`：下载与依赖安装。
- `.codeagent/local-bge-unit.log`、`local-bge-offline-release.log`：专项与最终扩大回归；前两次 154 项记录另存保留。
- `.codeagent/local-bge-config-change.json`：追加配置键名及原文件前缀指纹，不含密钥正文。

仍待验证：真实聊天模型空选及最终注入质量、更丰富且更难的语义集合、新增 PostgreSQL 集成场景、CUDA、生产启动负载与多轮总成本。本轮只完成本地 BGE 与已列出的检索范围，原 40 次聊天 API 记录保持不变。
