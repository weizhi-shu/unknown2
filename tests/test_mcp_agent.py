import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from ops_copilot.agent.copilot import OpsCopilotAgent
from ops_copilot.config import Settings
from ops_copilot.llm.client import LLMResponse, UnifiedLLMClient
from ops_copilot.mcp.server import OpsMCPServer
from ops_copilot.mcp.ticket_store import ReadOnlyTicketStore, init_sample_db
from ops_copilot.observability.tracer import JsonlTracer, TraceRecord
from ops_copilot.rag.chunker import load_and_chunk_dir
from ops_copilot.rag.embeddings import LocalHashEmbeddingProvider
from ops_copilot.rag.pipeline import RAGPipeline
from ops_copilot.rag.retriever import HybridRetriever

DOCS = Path(__file__).resolve().parents[1] / "data" / "sample_docs"
K8S_RUNBOOK = "k8s_pod_crashloop_runbook.md"
OWNER_QUERY = "checkout-api 的负责人是谁？"
HYBRID_QUERY = "checkout-api 最近为什么报警？按手册该怎么排查？"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        llm_mock_mode=True,
        rag_top_k=4,
        rag_min_bm25_score=0.8,
        rag_min_vector_score=0.22,
        mcp_db_path=tmp_path / "样例工单 #1.db",
        trace_log_path=tmp_path / "trace.jsonl",
    )


@pytest.fixture
def store(settings):
    return ReadOnlyTicketStore(init_sample_db(settings.mcp_db_path))


@pytest.fixture
def server(store, settings):
    return OpsMCPServer(store, JsonlTracer(settings.trace_log_path))


@pytest.fixture(scope="module")
def retriever():
    return HybridRetriever(load_and_chunk_dir(DOCS), LocalHashEmbeddingProvider())


@pytest.fixture
def agent_stack(server, settings, retriever):
    llm = Mock(wraps=UnifiedLLMClient(settings))
    rag = Mock(wraps=RAGPipeline(retriever, llm, settings))
    return OpsCopilotAgent(rag, server, llm, settings), rag, llm


def _traces(settings):
    return [
        TraceRecord.model_validate_json(line)
        for line in settings.trace_log_path.read_text(encoding="utf-8").splitlines()
    ]


def _rpc(method, params=None, request_id=1):
    request = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        request["params"] = params
    return request


def test_ticket_seed_is_idempotent_and_only_overwrites_on_request(store, settings):
    assert store.counts() == (3, 6)
    assert store.known_services() == ["billing-db", "checkout-api", "orders-api"]

    with closing(sqlite3.connect(settings.mcp_db_path)) as writable, writable:
        writable.execute(
            "UPDATE services SET owner = ? WHERE service = ?",
            ("临时交接组", "checkout-api"),
        )
    assert init_sample_db(settings.mcp_db_path) == settings.mcp_db_path
    assert store.counts() == (3, 6)
    assert store.get_service_owner("checkout-api")["owner"] == "临时交接组"
    init_sample_db(settings.mcp_db_path, overwrite=True)
    assert store.counts() == (3, 6)
    assert store.get_service_owner("checkout-api")["owner"] == "支付平台组"


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM incidents",
        "UPDATE incidents SET status = 'resolved'",
        """INSERT INTO services
           SELECT 'test-api', owner, oncall_channel, tier, runbook_hint, description
           FROM services WHERE service = 'checkout-api'""",
        "DROP TABLE incidents",
    ],
    ids=["delete", "update", "insert", "drop"],
)
def test_sqlite_readonly_uri_and_query_only_block_writes(store, statement):
    with store._connect() as connection:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute(statement)
        # The URI remains read-only if a connection-level pragma is changed.
        connection.execute("PRAGMA query_only = OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute(statement)
    assert store.counts() == (3, 6)


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("get_service_owner", {"service": "checkout-api' OR '1'='1"}),
        ("get_incident_detail", {"incident_id": "INC-2026-001;"}),
        ("list_incidents", {"status": "invalid"}),
        ("list_incidents", {"limit": 21}),
        ("list_incidents", {"limit": "2"}),
        ("list_incidents", {"prefix": "checkout"}),
    ],
    ids=[
        "injection",
        "incident_format",
        "status",
        "limit",
        "strict_type",
        "extra_field",
    ],
)
def test_tool_validation_rejects_bad_arguments_before_select(
    store, settings, tool_name, arguments
):
    observed_store = Mock(wraps=store)
    server = OpsMCPServer(observed_store, JsonlTracer(settings.trace_log_path))

    with pytest.raises(ValidationError):
        server.call_tool(tool_name, arguments)

    getattr(observed_store, tool_name).assert_not_called()
    [trace] = _traces(settings)
    assert trace.provider_role == "mcp_tool"
    assert trace.tool_name == tool_name
    assert trace.status == "error"
    assert trace.row_count == 0
    assert trace.error_message == "工具参数校验失败"
    assert trace.latency_ms >= 0


def test_jsonrpc_negotiates_lists_calls_and_audits_tools(server, settings):
    response = server.handle_jsonrpc(
        _rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "offline-test", "version": "1"},
            },
            request_id="init",
        )
    )
    assert response["jsonrpc"] == "2.0"
    assert response["id"] == "init"
    assert response["result"]["protocolVersion"] == "2025-06-18"
    assert response["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert (
        server.handle_jsonrpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
        is None
    )

    listed = server.handle_jsonrpc(_rpc("tools/list"))["result"]["tools"]
    schemas = {item["name"]: item["inputSchema"] for item in listed}
    assert set(schemas) == {
        "list_incidents",
        "get_incident_detail",
        "get_service_owner",
    }
    assert (
        schemas["get_service_owner"]["properties"]["service"]["pattern"]
        == "^[a-z0-9-]+$"
    )
    assert schemas["list_incidents"]["properties"]["limit"]["maximum"] == 20
    assert all(
        schema["type"] == "object" and not schema["additionalProperties"]
        for schema in schemas.values()
    )

    def call(name, arguments):
        return server.handle_jsonrpc(
            _rpc("tools/call", {"name": name, "arguments": arguments})
        )

    incidents = call("list_incidents", {"service": "checkout-api", "status": "open"})
    detail = call("get_incident_detail", {"incident_id": "INC-2026-001"})
    owner = call("get_service_owner", {"service": "checkout-api"})
    for reply in (incidents, detail, owner):
        assert reply["id"] == 1 and reply["result"]["isError"] is False
        assert reply["result"]["content"][0]["type"] == "text"
    [incident] = json.loads(incidents["result"]["content"][0]["text"])
    assert incident["incident_id"] == "INC-2026-001"
    assert json.loads(detail["result"]["content"][0]["text"]) == incident
    assert json.loads(owner["result"]["content"][0]["text"])["owner"] == "支付平台组"

    bad_value = call("list_incidents", {"limit": 0})
    assert bad_value["result"]["isError"] is True
    assert "limit" in bad_value["result"]["content"][0]["text"]
    assert call("list_incidents", [])["error"]["code"] == -32602
    assert call("unavailable_tool", {})["error"]["code"] == -32602
    assert server.handle_jsonrpc(_rpc("unknown/method"))["error"]["code"] == -32601
    assert server.handle_jsonrpc({"method": "tools/list"})["error"]["code"] == -32600

    traces = _traces(settings)
    assert all(trace.provider_role == "mcp_tool" for trace in traces)
    assert [(t.tool_name, t.status, t.row_count) for t in traces] == [
        ("list_incidents", "success", 1),
        ("get_incident_detail", "success", 1),
        ("get_service_owner", "success", 1),
        ("list_incidents", "error", 0),
        ("list_incidents", "error", 0),
        ("unavailable_tool", "error", 0),
    ]


def test_agent_routes_owner_question_to_mcp_without_rag(agent_stack, settings):
    agent, rag, llm = agent_stack
    result = agent.ask(OWNER_QUERY)

    assert result.route == "mcp_only"
    assert "支付平台组" in result.answer and "#oncall-payments" in result.answer
    assert result.citations == result.incident_ids == []
    [call] = result.tool_calls
    assert call.tool_name == "get_service_owner"
    assert call.arguments == {"service": "checkout-api"}
    assert call.row_count == 1
    rag.ask.assert_not_called()
    llm.chat.assert_not_called()
    [trace] = _traces(settings)
    assert trace.trace_id == result.trace_id


def test_agent_routes_incident_detail_to_mcp(agent_stack):
    agent, rag, llm = agent_stack
    result = agent.ask("查询工单 inc-2026-002 的详情")

    assert result.route == "mcp_only"
    assert result.incident_ids == ["INC-2026-002"]
    assert "proxy_read_timeout" in result.answer
    [tool] = result.tool_calls
    assert tool.tool_name == "get_incident_detail"
    rag.ask.assert_not_called()
    llm.chat.assert_not_called()


def test_agent_routes_manual_question_to_rag_only(agent_stack, settings):
    agent, rag, _ = agent_stack
    query = "Pod 出现 OOMKilled 退出码 137 怎么排查？"
    result = agent.ask(query, top_k=1, stream=True)

    assert result.route == "rag_only"
    assert result.citations[0].source == K8S_RUNBOOK
    assert result.incident_ids == result.tool_calls == []
    rag.ask.assert_called_once_with(query, top_k=1, stream=True)
    [trace] = _traces(settings)
    assert trace.provider_role == "mock" and trace.trace_id == result.trace_id


def test_agent_augments_runbook_search_with_ticket_signal(agent_stack, settings):
    agent, rag, _ = agent_stack
    result = agent.ask(HYBRID_QUERY)

    assert result.route == "hybrid_mcp_rag"
    assert result.incident_ids == ["INC-2026-001"]
    assert result.citations[0].source == K8S_RUNBOOK
    assert "[工单: INC-2026-001]" in result.answer
    assert f"[来源: {K8S_RUNBOOK}#" in result.answer
    assert "支付平台组" in result.answer
    assert [call.tool_name for call in result.tool_calls] == [
        "list_incidents",
        "get_service_owner",
    ]
    rag.ask.assert_called_once()
    (augmented,), options = rag.ask.call_args
    assert augmented.startswith(HYBRID_QUERY + "\nCrashLoopBackOff OOMKilled 137\n")
    assert "内存峰值" in augmented
    assert options == {"top_k": None, "stream": False}
    assert "同节点受影响副本" in result.answer
    traces = _traces(settings)
    assert [trace.provider_role for trace in traces] == ["mcp_tool", "mcp_tool", "mock"]
    assert traces[-1].trace_id == result.trace_id


def test_agent_real_mode_passes_ticket_and_manual_evidence_to_synthesis(
    settings, retriever, server
):
    settings.llm_mock_mode = False
    llm = Mock(spec=UnifiedLLMClient)
    reply = LLMResponse(
        content="请核对容器上一次终止原因。",
        model="test",
        provider_role="primary",
        fallback_used=False,
        latency_ms=1.0,
        ttft_ms=None,
        prompt_tokens=3,
        completion_tokens=3,
        trace_id=str(uuid4()),
    )
    synthesis = reply.model_copy(update={"trace_id": str(uuid4())})
    llm.chat.side_effect = [reply, synthesis]
    agent = OpsCopilotAgent(
        RAGPipeline(retriever, llm, settings), server, llm, settings
    )

    result = agent.ask(HYBRID_QUERY, stream=True)

    assert llm.chat.call_count == 2
    args, kwargs = llm.chat.call_args
    assert kwargs["stream"] is True
    evidence = json.loads(args[0][1]["content"])
    assert evidence["incidents"][0]["incident_id"] == "INC-2026-001"
    assert evidence["service_owners"][0]["owner"] == "支付平台组"
    assert evidence["references"][0]["citation"].startswith(f"[来源: {K8S_RUNBOOK}#")
    assert "OOMKilled" in evidence["references"][0]["text"]
    assert result.answer.startswith(synthesis.content)
    assert (
        "[工单: INC-2026-001]" in result.answer
        and f"[来源: {K8S_RUNBOOK}#" in result.answer
    )
    assert result.trace_id == synthesis.trace_id


def test_agent_refuses_unrelated_question(agent_stack, settings):
    agent, _, llm = agent_stack
    result = agent.ask("明天上海天气怎么样？")

    assert result.route == "refused" and result.refused is True
    assert result.citations == result.incident_ids == result.tool_calls == []
    llm.chat.assert_not_called()
    [trace] = _traces(settings)
    assert trace.provider_role == "rag_refusal" and trace.trace_id == result.trace_id


@pytest.fixture
def cli(tmp_path, settings):
    def run(*args, stdin=None):
        return subprocess.run(
            [sys.executable, "-m", "ops_copilot.cli", *args],
            input=stdin,
            cwd=tmp_path,
            env={
                **os.environ,
                "LLM_MOCK_MODE": "true",
                "EMBEDDING_MODE": "local",
                "MCP_DB_PATH": str(settings.mcp_db_path),
                "TRACE_LOG_PATH": str(settings.trace_log_path),
                "RAG_DOCS_DIR": str(DOCS),
                "RAG_INDEX_PATH": str(tmp_path / "rag" / "index.json"),
                "PYTHONUTF8": "1",
            },
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )

    return run


def test_cli_initializes_database_and_answers_hybrid_question(cli, settings):
    created = cli("init-db")
    assert created.returncode == 0, created.stderr
    assert "3 项服务和 6 条工单" in created.stdout
    assert settings.mcp_db_path.exists()

    result = cli("copilot", HYBRID_QUERY, "--top-k", "1", "--stream")
    assert result.returncode == 0, result.stderr
    assert "route: hybrid_mcp_rag" in result.stdout
    assert "关联工单：INC-2026-001" in result.stdout and K8S_RUNBOOK in result.stdout
    assert "row_count=1" in result.stdout and "trace_id:" in result.stdout


def test_stdio_cli_writes_only_utf8_protocol_responses(cli, store):
    assert store.counts() == (3, 6)
    requests = [
        _rpc("initialize", {"protocolVersion": "2025-11-25"}, request_id=1),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        _rpc("tools/list", request_id=2),
        _rpc(
            "tools/call",
            {"name": "get_service_owner", "arguments": {"service": "checkout-api"}},
            3,
        ),
    ]
    wire = "".join(json.dumps(request) + "\n" for request in requests)
    result = cli("mcp-serve", stdin=wire + "{invalid\n")

    assert result.returncode == 0, result.stderr
    replies = [json.loads(line) for line in result.stdout.splitlines()]
    assert [reply["id"] for reply in replies] == [1, 2, 3, None]
    assert len(replies[1]["result"]["tools"]) == 3
    assert "支付平台组" in replies[2]["result"]["content"][0]["text"]
    assert replies[3]["error"]["code"] == -32700
