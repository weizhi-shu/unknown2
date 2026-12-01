# Enterprise Ops Copilot

Enterprise Ops Copilot 是一个面向企业内部技术文档与运维工单的 AI 助手项目。从 FDE（Forward Deployed Engineer）的交付视角出发，项目先建立统一的模型访问、故障切换和请求追踪，再接入知识库与工单系统，最后验证自建推理环境的迁移路径。

M1 提供统一模型客户端和请求级 JSONL 日志。M2 支持检索三份中文运维手册，回答附带来源和行号，证据不足时直接拒答。默认使用 Mock 和本地向量，安装依赖后即可离线运行。

## 架构

```mermaid
flowchart LR
    AGENT["客户端 / Agent"]
    GATEWAY["统一 LLM 网关层<br/>主备 Failover（M1）"]

    subgraph INFERENCE["推理接入"]
        PHASE1["一期 · 云端 API / 离线 Mock（M1）"]
        LITELLM["二期 · LiteLLM 推理网关（M4）"]
        ENGINES["自建 vLLM / SGLang"]
        LITELLM --> ENGINES
    end

    subgraph DATA["数据集成层"]
        RAG["RAG · 内部文档检索（M2）"]
        MCP["MCP · 运维工单工具（M3）"]
    end

    subgraph OBS["可观测与评测层"]
        TRACE["JSONL Tracer（M1）"]
        EVAL["Promptfoo（M4）"]
    end

    AGENT --> GATEWAY
    GATEWAY --> PHASE1
    GATEWAY -.-> LITELLM
    AGENT --> RAG
    RAG --> GATEWAY
    AGENT -.-> MCP
    GATEWAY --> TRACE
    EVAL -.-> AGENT
```

详细设计见 [架构说明](docs/architecture.md)。

## Quick Start

在项目根目录使用 Python 3.10 或更高版本。

```powershell
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
python -m pytest -v
python examples/chat_demo.py
python -m ops_copilot.cli index
python -m ops_copilot.cli ask "Pod 出现 OOMKilled 退出码 137 怎么排查？"
```

在 macOS 或 Linux 上，用 `cp .env.example .env` 复制模板。聊天示例输出回复和模型指标。RAG 命令输出回答或拒答状态、引用与请求 ID，可在 `logs/traces.jsonl` 中按 ID 查看记录。

`index` 默认读取 `data/sample_docs/` 并保存索引到 `logs/rag_index.json`。`ask` 读取该索引，缺失时自动构建。两个子命令都支持 `--docs-dir` 和 `--index-path`，问答还支持 `--top-k` 与 `--stream`。修改文档或切换 Embedding 配置后，重新运行 `index`。

如需接入真实端点，将 `LLM_MOCK_MODE` 设为 `false` 并填写 `PRIMARY_BASE_URL`、`PRIMARY_API_KEY`、`PRIMARY_MODEL`。备用端点可通过相应的 `FALLBACK_*` 变量启用。主备端点分别配置 SDK 超时。

## 运维样例

- [Kubernetes Pod CrashLoopBackOff 与 OOMKilled 排查手册](data/sample_docs/k8s_pod_crashloop_runbook.md)
- [Nginx / API 网关 502 与 504 故障定位指南](data/sample_docs/nginx_gateway_502_504_guide.md)
- [PostgreSQL 连接池打满与慢查询应急 SOP](data/sample_docs/postgresql_connection_pool_sop.md)

## 里程碑

| 里程碑 | 交付范围 | 状态 |
| --- | --- | --- |
| M1 工程骨架与统一模型底座 | 模型适配、主备切换、Mock、JSONL 追踪、离线测试 | 已完成 |
| M2 运维文档 RAG | 结构化切分、BM25 与向量混合检索、引用及低相关度拒答 | 已完成 |
| M3 工单 MCP 集成 | 运维工单工具、调用权限及审计 | 待开始 |
| M4 推理迁移与评测 | LiteLLM 对接自建 vLLM / SGLang、Promptfoo 回归评测 | 待开始 |

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
