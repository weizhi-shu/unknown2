# 架构说明

## FDE 交付边界

客户端通过 `UnifiedLLMClient.chat()` 提交 OpenAI Chat Completions 格式的消息，获得包含回复文本、最终模型、端点角色、耗时、Token 用量和请求 ID 的 `LLMResponse`。M1 涵盖模型请求、故障切换和 JSONL 追踪，M2 增加运维手册索引与引用，M3 把服务目录和工单事实接入问答。

## 主备 Failover

企业运维请求常集中在故障窗口，模型限流、网络故障和端点超时会直接影响值班响应。将主备切换收敛到模型客户端，应用可通过固定的接口提交请求，并从响应判断是否已经降级。备用端点宜选择独立故障域，且须满足与主端点相同的数据处理要求。

真实调用优先访问主端点。请求发起或读取响应失败后，客户端在备用端点配置完整时重新发送同一组消息和生成参数。客户端创建的 SDK 实例关闭自动重试，每个端点最多尝试一次。主备超时分别由 SDK 执行，整个请求的耗时会累积两次尝试以及流式读取时间。

流式模式在客户端内部读取 SSE 并聚合文本，调用方收到完整结果。若主端点中途断流，客户端关闭该流，并由备用端点重新生成完整响应。请求最终失败时，错误包含 trace ID、尝试过的端点角色和经过筛选的错误类别，便于通过日志定位。

## M1 观测口径

从 M1 开始记录响应指标，可以用同一接口对比云端与自建推理的表现，并在接入 RAG 后判断上下文增长对延迟和 Token 用量的影响。

| 字段 | 采集方式 | 交付用途 |
| --- | --- | --- |
| `latency_ms` | 用单调时钟测量整次模型调用，包括主备尝试和流式聚合，计时在写日志前结束 | 统计端到端延迟和切换开销 |
| `ttft_ms` | 从调用开始计到最终成功流的首个非空文本块。非流式、没有文本的流和失败调用写入 `null` | 对比流式首块响应速度 |
| `prompt_tokens` / `completion_tokens` | 采用最终端点返回的 usage。流式请求显式请求 usage，可能从独立的尾块读取。未收到 usage 时写入 `0` | 评估上下文开销和输出规模 |
| `status` / `provider_role` / `fallback_used` | 每次调用记一条最终结果。最终失败时记录最后尝试的端点 | 统计错误率和切换率 |

Mock 使用固定回复、模拟耗时和估算 Token，可单独按 `provider_role=mock` 查看。trace ID 采用 UUID，时间戳采用 UTC。JSONL 支持同一进程内多线程追加。[OpenAI Chat Completions 流式接口](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)

## 安全与配置隔离

- 默认启动离线 Mock。真实主备端点各自拥有根地址、密钥、模型和超时配置。进程环境变量优先于项目根目录的 `.env`，部署时通过环境变量注入密钥。
- JSONL 记录模型和运行指标。错误字段仅保留端点角色、错误类型和可用的 HTTP 状态码。访问日志应沿用部署环境的权限、保留期和轮转策略。
- 主备配置决定消息可发往的端点，生产部署应依据数据分级审核这两条路由。接入不同文档权限的用户时，应按权限提供检索范围。工单工具调用权限由业务系统执行。

## M2 运维文档检索与问答

### 结构化切分与定位

索引按文件名顺序读取 Markdown，用一至四级标题建立章节路径。片段正文保留原始行；标题路径随片段存储并参与检索。默认每片段最多 800 字符，围栏代码块和连续表格作为整体保留，超长原子块或单行可超过限制。每条引用包含相对路径、标题路径与原始行号区间，可直接回到手册核对。[GitHub Flavored Markdown 规范](https://github.github.com/gfm/)

### BM25、向量与 RRF

BM25 识别完整的英文与数字标识符。多字符查询的中文部分优先用双字词元，减少常见单字造成的误召回。本地哈希向量同时使用中文单字和双字词元，支持离线计算余弦相似度。两个通道各自按正分结果排名，RRF 将同一切块在各通道的 `1 / (60 + rank)` 相加后取 Top-K。[RRF 原始论文](https://cormack.uwaterloo.ca/cormacksigir09-rrf.pdf)

索引以 UTF-8 JSON 保存切块、向量和词频统计。纯 Python 实现适用于本地样例和小规模文档集，可在 Windows 上构建与回放。相似度计算目前需要遍历索引。语料扩大后可在检索层接入 ChromaDB 或外部向量索引，由 `retrieve(query, top_k)` 继续返回 `RetrievedChunk`。Embedding 层可通过 `EmbeddingProvider` 切换到 OpenAI 兼容端点。该模式会把片段和查询发送至配置的端点，切换模型、端点或语料后应重建索引。[OpenAI Embeddings API](https://developers.openai.com/api/reference/resources/embeddings/methods/create)

### 引用与拒答

检索为空，或排名第一的片段同时低于 BM25 与余弦阈值时，问答层直接拒答并写入 `rag_refusal` trace，模型用量为零。有依据时将片段正文与来源一起交给 M1 模型客户端，要求每个关键结论附上提供的来源标记。响应同时返回检索层生成的引用列表。离线 Mock 展示命中片段中的原文摘录。

## M3 工单 MCP Server 与联合问答

### SQLite 只读边界

`init-db` 负责在独立写入事务中创建两张样例表并填充数据。运行中的 MCP 工具只通过 `mode=ro` URI 打开数据库，每次连接同时启用 `PRAGMA query_only=ON`。三个工具仅调用固定的参数化 SELECT。服务名、工单号、工单状态和查询条数通过严格的 Pydantic Schema 校验，未知参数会被拒绝。[SQLite URI 模式](https://sqlite.org/uri.html) · [SQLite query_only](https://sqlite.org/pragma.html#pragma_query_only)

### MCP stdio 与审计

`mcp-serve` 按行收发 UTF-8 JSON-RPC 2.0 消息。客户端通过 `initialize` 协商版本，通过 `tools/list` 发现三个工具，通过 `tools/call` 获取查询结果。工具参数违反 Schema 时返回带 `isError` 的工具结果，请求结构错误和未知工具使用 JSON-RPC 错误响应。审计写入 JSONL，记录工具名、状态、命中行数和耗时。stdout 仅承载协议消息。[MCP stdio 传输](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports#stdio) · [MCP 工具协议](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)

### Agent 路由

| 路由 | 请求与数据路径 |
| --- | --- |
| `mcp_only` | 负责人、工单详情或历史查询直接用工单工具生成回答。 |
| `hybrid_mcp_rag` | 先读取工单及负责人，再用故障信号和已记录的处置增强手册检索，输出工单号和手册引用。 |
| `rag_only` | 纯手册问题交给 M2，返回文档引用。 |
| `refused` | 无足够路由与文档证据的问题沿用 M2 的低相关度拒答。 |

在复合路由中，离线 Mock 组合工单事实和手册原文摘录。真实模式由统一模型客户端综合工单、负责人和召回片段。手册检索拒答时，仍展示已查到的工单事实和证据不足说明。每次 MCP 调用有独立的审计 trace。回复的 trace ID 对应最终工具调用、手册问答或模型综合步骤。

## Phase 2 迁移到 vLLM 与 LiteLLM

在 LiteLLM 上配置对外模型别名和鉴权，后端使用 vLLM 的 OpenAI 兼容服务，也可评估 SGLang 作为推理后端。客户端保留 Chat Completions 请求契约，在部署环境替换 `PRIMARY_BASE_URL`、`PRIMARY_MODEL` 和 `PRIMARY_API_KEY` 即可切换路由。示例配置如下。[vLLM OpenAI 兼容服务](https://docs.vllm.ai/en/latest/serving/online_serving/openai_compatible_server/) · [LiteLLM 网关](https://docs.litellm.ai/docs/simple_proxy)

```dotenv
LLM_MOCK_MODE=false
PRIMARY_BASE_URL=https://llm-gateway.example.internal/v1
PRIMARY_API_KEY=<由部署环境注入>
PRIMARY_MODEL=ops-chat
PRIMARY_TIMEOUT_S=30
```

迁移时先用相同消息验证普通响应、SSE 文本尾块和流式 usage，再对比时延、Token 用量与错误率。确认数据可外发时可将原端点配置为独立备用。若 LiteLLM 也启用重试或故障切换，需将它计入应用请求预算，避免多个层级的重试放大延迟。M4 计划用 Promptfoo 对代表性问题运行回归评测。
