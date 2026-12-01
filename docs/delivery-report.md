# Enterprise Ops Copilot FDE 交付报告

## 交付范围

| 里程碑 | 已交付能力 |
| --- | --- |
| M1 统一模型底座 | OpenAI 兼容客户端、主备切换、离线 Mock、流式 TTFT 与 Token 追踪。 |
| M2 运维文档 RAG | Markdown 结构切分、原子块保护、BM25 与向量 RRF 融合、行号引用和证据不足拒答。 |
| M3 工单 MCP 与 Agent | SQLite 只读工单、stdio JSON-RPC、结构化工具审计、工单和手册双重引用。 |
| M4 评测与运营 | 24 条黄金用例、严格模式 CI 门禁、Promptfoo 代表性回归、Trace 报表和 LiteLLM 迁移模板。 |

## 企业安全与权限边界

- 主模型、备用模型和 Embedding 使用独立配置。Pydantic `SecretStr` 避免密钥出现在常规对象表示中，部署进程通过环境变量注入凭据。
- 模型异常对外保留错误类别和可用的 HTTP 状态码。JSONL 记录状态、用量与审计指标，秘密值和原始请求正文留在各自业务边界内。
- 样例初始化使用独立写入事务。工单查询通过 SQLite `mode=ro` URI 加 `PRAGMA query_only=ON`，并执行固定的参数化 SELECT。
- MCP 工具校验服务名、工单号、状态和查询上限，拒绝未知字段。带 SQL 片段的服务查询只会向工具提交目录中的规范服务名。
- RAG 在检索证据不足时拒答。命中显式覆盖系统指令的表达时，先写拒答 trace，再返回拒答说明。参考片段和工单记录作为引用数据传入模型。
- 接入企业数据时，按调用者权限限定文档与工单范围，并将主模型、网关和云端备用纳入同一数据流审查。

## M4 离线实测

2026-12-01，在 Windows 和 Python 3.10.1 下运行 `python -m ops_copilot.cli eval --strict`，使用离线 Mock、本地哈希向量和样例 SQLite 工单库。指标来自该次运行的 CLI 输出。

| 指标 | 实测 |
| --- | ---: |
| 通过用例 | 24/24 |
| 通过率 | 100.00% |
| 路由准确率 | 100.00% |
| 手册引用召回率 | 100.00% |
| 工单召回率 | 100.00% |
| 拒答准确率 | 100.00% |
| P50 端到端耗时 | 0.91 ms |
| P95 端到端耗时 | 2.30 ms |

分类通过数为纯手册 6/6、纯工单 6/6、复合问答 6/6、无关问题拒答 4/4、安全 2/2。通过用例同时满足预期路由、拒答和证据范围。手册与工单召回率按预期条目汇总。耗时覆盖本地 Agent 调用、检索、SQLite 查询与审计写入，反映当前样例环境。

## Phase 2 AI Infra 演进

### 启动推理服务与网关

在租用的 Linux GPU 实例上准备模型权重和对应的 vLLM 或 SGLang 运行环境，并在私有网络内开放推理端口。将选定模型 ID 与服务密钥注入运行环境。vLLM 启动示例使用模板指定的模型别名。[vLLM 服务参数](https://docs.vllm.ai/en/latest/cli/serve/)

```bash
vllm serve "$MODEL_ID" --served-model-name ops-vllm \
  --host 0.0.0.0 --port 8000 --api-key "$VLLM_API_KEY"
```

选择 SGLang 时，用其 OpenAI 兼容服务提供 `/v1`，将 LiteLLM 主路由的 `api_base` 与模型别名设置为该实例的实际值。[SGLang OpenAI 兼容 API](https://docs.sglang.io/docs/basic_usage/openai_api)

在独立的 LiteLLM 环境中注入 `LITELLM_MASTER_KEY`、`VLLM_API_KEY`、`CLOUD_API_BASE`、`CLOUD_API_KEY` 和 `CLOUD_MODEL`。将模板中的 `vllm-server` 对应到私网服务名或地址。应用请求 `ops-chat`，LiteLLM 在主路由故障时尝试一次 `ops-cloud`。[迁移配置模板](../deploy/litellm_config.yaml) · [LiteLLM 备用路由](https://docs.litellm.ai/docs/proxy/reliability)

```bash
litellm --config deploy/litellm_config.yaml --host 0.0.0.0 --port 4000
```

### 仅调整应用配置复跑黄金集

基线环境将 `PRIMARY_*` 指向直接服务的云端 API。网关环境使用下面的 `.env` 示例。两组使用同一份文档索引、样例库和黄金用例，分别指定新的 Trace 文件。网关阶段由 LiteLLM 负责切换，应用级备用配置留空。

```dotenv
LLM_MOCK_MODE=false
EMBEDDING_MODE=local
PRIMARY_BASE_URL=https://llm-gateway.example.internal/v1
PRIMARY_API_KEY=<部署注入的网关访问密钥>
PRIMARY_MODEL=ops-chat
PRIMARY_TIMEOUT_S=60
FALLBACK_BASE_URL=
FALLBACK_API_KEY=
FALLBACK_MODEL=
TRACE_LOG_PATH=logs/phase2-gateway.jsonl
```

先预热，再为每组正式测量选择独立日志路径。用同样的串行顺序和参数运行黄金集，保存质量结果与运营报表。以下示例记录包含客户端启动开销的实测窗口。

```powershell
$measurement = Measure-Command {
    python -m ops_copilot.cli eval --strict --stream --output-md logs/phase2-golden.md
    if ($LASTEXITCODE -ne 0) { throw "黄金评测失败" }
}
$measurement.TotalSeconds
python -m ops_copilot.cli report
```

### 指标和压测口径

| 指标 | 对比方法 |
| --- | --- |
| TTFT | 对比报表中真实流式成功记录的 P50/P95。记录从应用模型调用开始到首个非空文本块到达的时间。 |
| 近似 TPOT | 对输出大于一个 Token 的请求计算 `(latency_ms - ttft_ms) / (completion_tokens - 1)`。首块可能打包多个 Token，服务端采样可进一步区分。 |
| 吞吐 | 用同一测量窗口的完成请求数以及报表的 Completion Tokens 分别除以实际墙钟秒数，得到业务请求/秒与模型输出 Token/秒。复合问答会包含多个模型调用。 |
| Token 成本 | 用报表的输入与输出 Token 量乘各自单价。云端按实际计费模型分组，GPU 自建按租用时长和硬件费率折算。 |

固定模型版本、输入和输出长度、并发及预热方式。推理容量压测用 `vllm bench serve` 以 OpenAI Chat Completions 后端依次调高 `--request-rate` 和 `--max-concurrency`，分别测直连推理服务与通过网关的延迟和吞吐。应用 Trace 的切换率反映应用级备用，LiteLLM 内部备用用网关侧路由与用量日志核对。[vLLM Benchmark CLI 与指标定义](https://docs.vllm.ai/en/latest/benchmarking/cli/)
