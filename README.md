# Enterprise Ops Copilot

Enterprise Ops Copilot 是一个面向企业内部技术文档与运维工单的 AI 助手项目。从 FDE（Forward Deployed Engineer）的交付视角出发，项目先建立统一的模型访问、故障切换和请求追踪，再接入知识库与工单系统，最后验证自建推理环境的迁移路径。

项目提供统一模型客户端、带行号引用的运维手册问答，以及可独立接入的只读工单 MCP Server。Copilot 根据问题选择查工单、查手册或串联两者。默认使用 Mock 和本地向量，安装依赖后即可离线运行。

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
    AGENT --> MCP
    MCP -->|工单故障信号| RAG
    MCP --> TRACE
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
python -m ops_copilot.cli init-db
python -m ops_copilot.cli copilot "checkout-api 最近为什么报警？按手册该怎么排查？"
python -m ops_copilot.cli copilot "checkout-api 的负责人是谁？"
python -m ops_copilot.cli eval --strict --output-md logs/golden-report.md
python -m ops_copilot.cli report
python -m ops_copilot.cli serve --port 8000
```

在 macOS 或 Linux 上，用 `cp .env.example .env` 复制模板。聊天示例输出回复和模型指标。RAG 命令输出回答或拒答状态、引用与请求 ID，可在 `logs/traces.jsonl` 中按 ID 查看记录。

启动 `serve` 后打开 [本地演示台](http://127.0.0.1:8000)，可一键体验四种问答路由、回看历史回复的执行证据、运行黄金评测和查看 Trace 运营报表。演示台默认监听本机回环地址并自动初始化缺失的索引和工单库。按 `Ctrl+C` 退出。

`index` 默认读取 `data/sample_docs/` 并保存索引到 `logs/rag_index.json`。`ask` 读取该索引，缺失时自动构建。两个子命令都支持 `--docs-dir` 和 `--index-path`，问答还支持 `--top-k` 与 `--stream`。修改文档或切换 Embedding 配置后，重新运行 `index`。

`init-db` 将样例服务和工单写入 `logs/ops_tickets.db`。重复运行保留已存在的记录，`--overwrite` 重建两张样例表。工单库或索引缺失时，`copilot` 会自动创建，并在回答中展示路由、工具审计、关联工单和手册引用。

外部 MCP 客户端可将下面的命令作为 stdio 子进程启动，工作目录设为项目根目录。使用其他数据库文件时可传入 `--db-path`。

```powershell
python -m ops_copilot.cli mcp-serve
```

如需接入真实端点，将 `LLM_MOCK_MODE` 设为 `false` 并填写 `PRIMARY_BASE_URL`、`PRIMARY_API_KEY`、`PRIMARY_MODEL`。备用端点可通过相应的 `FALLBACK_*` 变量启用。主备端点分别配置 SDK 超时。

## 评测与运营

`eval --strict` 回归 24 条黄金用例，存在失败时返回退出码 1。`report` 默认汇总当前 Trace 文件，也可用 `--trace-path` 指向独立测量日志。在真实模型环境增加 `eval --stream` 可采集流式延迟。

安装项目的 Python 环境可供 Promptfoo Provider 复用。使用 Node.js 和 npx 运行代表性离线回归，必要时设置 `PROMPTFOO_PYTHON` 指向对应解释器。[Promptfoo Python Provider](https://www.promptfoo.dev/docs/providers/python/)

```powershell
npx promptfoo eval -c evals/promptfooconfig.yaml
```

实测指标、安全边界与 Phase 2 迁移指南见 [交付报告](docs/delivery-report.md)。

## 运维样例

- [Kubernetes Pod CrashLoopBackOff 与 OOMKilled 排查手册](data/sample_docs/k8s_pod_crashloop_runbook.md)
- [Nginx / API 网关 502 与 504 故障定位指南](data/sample_docs/nginx_gateway_502_504_guide.md)
- [PostgreSQL 连接池打满与慢查询应急 SOP](data/sample_docs/postgresql_connection_pool_sop.md)

## 里程碑

| 里程碑 | 交付范围 | 状态 |
| --- | --- | --- |
| M1 工程骨架与统一模型底座 | 模型适配、主备切换、Mock、JSONL 追踪、离线测试 | 已完成 |
| M2 运维文档 RAG | 结构化切分、BM25 与向量混合检索、引用及低相关度拒答 | 已完成 |
| M3 工单 MCP 集成 | SQLite 只读工具、stdio MCP 服务、工单与手册联合问答 | 已完成 |
| M4 推理迁移与评测 | 黄金集回归、Promptfoo、Trace 运营报表、LiteLLM 模板和交付报告 | 已完成 |
| M5 本地 Web 演示台 | 值班问答、执行证据透视、黄金评测与 Trace 大盘 | 已完成 |

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
