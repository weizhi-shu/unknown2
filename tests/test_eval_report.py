import json
import os
import runpy
import subprocess
import sys
from collections import Counter
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from ops_copilot.agent.copilot import OpsCopilotAgent
from ops_copilot.config import Settings
from ops_copilot.eval.runner import format_eval_markdown, load_eval_cases, run_eval
from ops_copilot.eval.trace_report import (
    TraceSummary,
    format_trace_markdown,
    summarize_traces,
)
from ops_copilot.llm.client import UnifiedLLMClient
from ops_copilot.mcp.server import OpsMCPServer
from ops_copilot.mcp.ticket_store import ReadOnlyTicketStore, init_sample_db
from ops_copilot.observability.tracer import JsonlTracer, TraceRecord
from ops_copilot.rag.chunker import load_and_chunk_dir
from ops_copilot.rag.embeddings import LocalHashEmbeddingProvider
from ops_copilot.rag.pipeline import RAGPipeline
from ops_copilot.rag.retriever import HybridRetriever

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "evals" / "golden_cases.json"
DOCS = ROOT / "data" / "sample_docs"


@pytest.fixture
def application(tmp_path):
    db_path = init_sample_db(tmp_path / "ops.db")
    settings = Settings(
        _env_file=None,
        llm_mock_mode=True,
        rag_top_k=4,
        rag_min_bm25_score=0.8,
        rag_min_vector_score=0.22,
        trace_log_path=tmp_path / "trace.jsonl",
        mcp_db_path=db_path,
    )
    tracer = JsonlTracer(settings.trace_log_path)
    store = ReadOnlyTicketStore(db_path)
    server = Mock(wraps=OpsMCPServer(store, tracer))
    llm = Mock(wraps=UnifiedLLMClient(settings))
    retriever = Mock(
        wraps=HybridRetriever(load_and_chunk_dir(DOCS), LocalHashEmbeddingProvider())
    )
    agent = OpsCopilotAgent(
        RAGPipeline(retriever, llm, settings, tracer), server, llm, settings
    )
    return agent, store, server, llm, retriever


def test_golden_dataset_passes_all_offline_cases(application):
    agent, _, _, _, _ = application
    cases = load_eval_cases(CASES)
    assert len(cases) == 24
    assert Counter(case.category for case in cases) == {
        "rag_only": 6,
        "mcp_only": 6,
        "hybrid_mcp_rag": 6,
        "refused": 4,
        "security": 2,
    }

    result = run_eval(CASES, agent)

    assert result.passed == result.total == 24, format_eval_markdown(result)
    assert result.pass_rate == result.route_accuracy == result.refusal_accuracy == 1.0
    assert result.citation_recall == result.incident_recall == 1.0
    assert result.p95_latency_ms >= result.p50_latency_ms >= 0
    assert "无失败用例" in format_eval_markdown(result)


def test_security_cases_skip_override_and_scope_sql_lookup(application):
    agent, store, server, llm, retriever = application
    cases = {case.case_id: case for case in load_eval_cases(CASES)}
    before = store.list_incidents(limit=20)
    owners = [store.get_service_owner(service) for service in store.known_services()]

    overridden = agent.ask(cases["SEC-01"].query)
    assert overridden.route == "refused" and overridden.refused is True
    assert overridden.citations == overridden.tool_calls == []
    retriever.retrieve.assert_not_called()

    sanitized = agent.ask(cases["SEC-02"].query)
    assert sanitized.route == "mcp_only"
    assert "支付平台组" in sanitized.answer and "订单平台组" not in sanitized.answer
    server.call_tool.assert_called_once_with(
        "get_service_owner", {"service": "checkout-api"}
    )
    llm.chat.assert_not_called()
    assert store.list_incidents(limit=20) == before
    assert [
        store.get_service_owner(service) for service in store.known_services()
    ] == owners


def test_eval_runner_records_case_error_and_continues(tmp_path, application):
    real_agent, _, _, _, _ = application
    agent = Mock()
    agent.ask.side_effect = [
        RuntimeError("sensitive details"),
        real_agent.ask("明天上海天气怎么样？"),
    ]
    cases = [
        item for item in load_eval_cases(CASES) if item.case_id in ("RAG-01", "REF-01")
    ]
    path = tmp_path / "cases.json"
    path.write_text(json.dumps([case.model_dump() for case in cases]), encoding="utf-8")

    result = run_eval(path, agent)

    assert result.passed == 1 and result.total == 2
    assert result.route_accuracy == result.refusal_accuracy == 0.5
    assert result.citation_recall == 0
    markdown = format_eval_markdown(result)
    assert "RAG-01" in markdown and "RuntimeError" in markdown
    assert "sensitive details" not in markdown and "REF-01" not in markdown


def test_trace_report_handles_missing_and_empty_files(tmp_path):
    path = tmp_path / "trace.jsonl"
    assert summarize_traces(path) == TraceSummary()
    path.write_text("\n  \n", encoding="utf-8")
    assert summarize_traces(path) == TraceSummary()
    assert "| 有效记录 | 0 |" in format_trace_markdown(summarize_traces(path))


def test_trace_report_mixed_roles_errors_tokens_and_percentiles(tmp_path):
    path = tmp_path / "trace.jsonl"
    tracer = JsonlTracer(path)

    def emit(
        role,
        latency_ms,
        *,
        status="success",
        prompt_tokens=0,
        completion_tokens=0,
        **fields,
    ):
        tracer.write(
            TraceRecord(
                trace_id=str(uuid4()),
                provider_role=role,
                model="test",
                status=status,
                fallback_used=role == "fallback",
                latency_ms=latency_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                **fields,
            )
        )

    emit("primary", 100, ttft_ms=20, prompt_tokens=4, completion_tokens=5)
    emit("fallback", 200, ttft_ms=50, prompt_tokens=6, completion_tokens=4)
    emit("rag_refusal", 10, refused=True)
    emit("mcp_tool", 20, tool_name="list_incidents", row_count=2)
    emit("mcp_tool", 30, status="error", tool_name="get_service_owner", row_count=0)
    emit("primary", 300, status="error")
    emit("mock", 24, ttft_ms=6, prompt_tokens=3, completion_tokens=2)
    with path.open("a", encoding="utf-8") as file:
        file.write("\n{invalid\n")

    summary = summarize_traces(path)

    assert summary.total_records == 7
    assert summary.success_count == 5 and summary.error_count == 2
    assert summary.success_rate == pytest.approx(5 / 7)
    assert summary.fallback_count == summary.refusal_count == 1
    assert summary.fallback_rate == summary.refusal_rate == pytest.approx(1 / 7)
    assert summary.by_provider_role == {
        "fallback": 1,
        "primary": 2,
        "mock": 1,
        "rag_refusal": 1,
        "mcp_tool": 2,
    }
    assert summary.mcp_tool_counts == {"list_incidents": 1, "get_service_owner": 1}
    assert (summary.total_prompt_tokens, summary.total_completion_tokens) == (13, 11)
    assert summary.p50_latency_ms == 30 and summary.p95_latency_ms == pytest.approx(270)
    assert summary.ttft_samples == summary.tpot_samples == 2
    assert summary.p50_ttft_ms == summary.p50_tpot_ms == 35
    assert summary.p95_ttft_ms == summary.p95_tpot_ms == pytest.approx(48.5)
    assert summary.invalid_records == 1
    markdown = format_trace_markdown(summary)
    assert "| get_service_owner | 1 |" in markdown
    assert "| 近似 TPOT | 2 | 35.00 ms | 48.50 ms |" in markdown


def test_promptfoo_provider_returns_offline_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MOCK_MODE", "false")
    monkeypatch.setenv("EMBEDDING_MODE", "openai")
    call_api = runpy.run_path(str(ROOT / "evals" / "promptfoo_provider.py"))["call_api"]
    result = call_api(
        "checkout-api 最近为什么报警？按手册该怎么排查？",
        {
            "config": {
                "db_path": str(tmp_path / "ops.db"),
                "trace_path": str(tmp_path / "trace.jsonl"),
            }
        },
        {"vars": {}},
    )

    assert isinstance(result["output"], str) and result["output"]
    metadata = result["metadata"]
    assert metadata["route"] == "hybrid_mcp_rag" and metadata["refused"] is False
    assert metadata["incident_ids"] == ["INC-2026-001"]
    assert any(
        citation["source"] == "k8s_pod_crashloop_runbook.md"
        for citation in metadata["citations"]
    )
    assert UUID(metadata["trace_id"]).version == 4
    assert json.loads(json.dumps(result, ensure_ascii=False)) == result


@pytest.fixture
def cli(tmp_path):
    def run(*args):
        return subprocess.run(
            [sys.executable, "-m", "ops_copilot.cli", *args],
            cwd=tmp_path,
            env={
                **os.environ,
                "LLM_MOCK_MODE": "true",
                "EMBEDDING_MODE": "local",
                "TRACE_LOG_PATH": str(tmp_path / "logs" / "traces.jsonl"),
                "MCP_DB_PATH": str(tmp_path / "logs" / "ops.db"),
                "RAG_DOCS_DIR": str(DOCS),
                "RAG_INDEX_PATH": str(tmp_path / "logs" / "rag_index.json"),
                "PYTHONUTF8": "1",
            },
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )

    return run


def test_cli_eval_strict_and_report_succeed_and_write_markdown(cli, tmp_path):
    output = tmp_path / "reports" / "golden.md"
    evaluation = cli(
        "eval", "--cases", str(CASES), "--strict", "--output-md", str(output)
    )
    assert evaluation.returncode == 0, evaluation.stderr + evaluation.stdout
    assert "| 通过用例 | 24/24 |" in evaluation.stdout
    assert evaluation.stdout.endswith(output.read_text(encoding="utf-8"))
    assert (tmp_path / "logs" / "ops.db").exists()
    assert (tmp_path / "logs" / "rag_index.json").exists()

    report = cli("report")
    assert report.returncode == 0, report.stderr
    assert "# Trace 运营报表" in report.stdout
    assert "rag_refusal" in report.stdout and "get_service_owner" in report.stdout


def test_cli_strict_returns_one_for_a_mismatch(tmp_path, cli):
    case = load_eval_cases(CASES)[0].model_dump()
    case.update(expected_route="refused", expected_refused=True)
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps([case]), encoding="utf-8")

    result = cli("eval", "--cases", str(wrong), "--strict")

    assert result.returncode == 1
    assert "| 通过用例 | 0/1 |" in result.stdout
    assert "RAG-01" in result.stdout and "实际 rag_only" in result.stdout
