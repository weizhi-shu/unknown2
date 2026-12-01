import json
import os
import subprocess
import sys
from math import hypot
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from ops_copilot.config import Settings
from ops_copilot.llm.client import LLMResponse, UnifiedLLMClient
from ops_copilot.observability.tracer import TraceRecord
from ops_copilot.rag.chunker import chunk_markdown, load_and_chunk_dir
from ops_copilot.rag.embeddings import (
    LocalHashEmbeddingProvider,
    OpenAIEmbeddingProvider,
    tokenize_mixed,
)
from ops_copilot.rag.pipeline import RAGPipeline
from ops_copilot.rag.retriever import HybridRetriever

DOCS_DIR = Path(__file__).resolve().parents[1] / "data" / "sample_docs"
OUT_OF_SCOPE = "明天上海天气怎么样？"


@pytest.fixture(scope="module")
def retriever():
    return HybridRetriever(load_and_chunk_dir(DOCS_DIR), LocalHashEmbeddingProvider())


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        llm_mock_mode=True,
        rag_top_k=4,
        rag_min_bm25_score=0.8,
        rag_min_vector_score=0.22,
        trace_log_path=tmp_path / "traces.jsonl",
    )


def test_chunker_preserves_headings_ranges_fences_and_tables():
    lines = [
        "# 手册",
        "## 故障说明",
        "",
        "启动失败",
        "### 日志",
        "````bash",
        "kubectl logs checkout-api --previous",
        "",
        "## 这是代码中的注释",
        "```",
        "````",
        "",
        "状态 | 说明",
        "--- | :---:",
        "137 | 容器收到 SIGKILL，需要核对终止原因",
        "| 1 | 检查启动命令与依赖 |",
        "缺省值",
        "#### 恢复",
        "回滚",
        "## 复盘",
        "观察错误率",
    ]
    text = "\r\n".join(lines)

    chunks = chunk_markdown(text, "runbooks\\ops.md", max_chars=20)

    assert [
        (chunk.heading_path, chunk.line_start, chunk.line_end) for chunk in chunks
    ] == [
        ("手册 > 故障说明", 4, 4),
        ("手册 > 故障说明 > 日志", 6, 11),
        ("手册 > 故障说明 > 日志", 13, 17),
        ("手册 > 故障说明 > 日志 > 恢复", 19, 19),
        ("手册 > 复盘", 21, 21),
    ]
    for item in chunks:
        assert item.source == "runbooks/ops.md"
        assert item.chunk_id == f"{item.source}#L{item.line_start}-L{item.line_end}"
        assert item.text == "\n".join(lines[item.line_start - 1 : item.line_end])
    assert len(chunks[1].text) > 20
    assert len(chunks[2].text) > 20
    assert chunk_markdown(text, "runbooks/ops.md", max_chars=20) == chunks


def test_tokenizer_and_local_vectors_are_deterministic():
    text = "警告 OOMKilled Proxy_Read_Timeout Pg_Stat_Activity 504 API-Gateway"
    tokens = tokenize_mixed(text)
    assert {
        "警",
        "告",
        "警告",
        "oomkilled",
        "proxy_read_timeout",
        "pg_stat_activity",
        "504",
        "api-gateway",
    } <= set(tokens)

    [first, empty] = LocalHashEmbeddingProvider().embed([text, ""])
    assert len(first) == 256
    assert hypot(*first) == pytest.approx(1)
    assert LocalHashEmbeddingProvider().embed([text]) == [first]
    assert empty == [0.0] * 256


@pytest.mark.parametrize(
    ("query", "source"),
    [
        ("Pod 报 OOMKilled 退出码 137 怎么排查", "k8s_pod_crashloop_runbook.md"),
        ("Nginx 504 proxy_read_timeout 超时", "nginx_gateway_502_504_guide.md"),
        ("PostgreSQL pg_stat_activity 连接池打满", "postgresql_connection_pool_sop.md"),
    ],
    ids=["kubernetes", "nginx", "postgresql"],
)
def test_sample_queries_recall_correct_runbook_first(retriever, query, source):
    [hit] = retriever.retrieve(query, top_k=1)
    assert hit.chunk.source == source
    assert hit.rank == 1
    assert hit.bm25_score > 0
    assert hit.vector_score > 0


def test_rrf_counts_only_positive_scores():
    chunks = [
        *chunk_markdown("kube-probe", "lexical.md"),
        *chunk_markdown("readiness", "vector.md"),
        *chunk_markdown("unrelated", "unrelated.md"),
    ]
    provider = Mock()
    provider.embed.side_effect = [
        [[-3.0, 0.0], [5.0, 0.0], [0.0, 7.0]],
        [[2.0, 0.0]],
        [[0.0, 0.0]],
    ]
    retriever = HybridRetriever(chunks, provider)

    lexical, vector = retriever.retrieve("kube-probe")

    assert lexical.chunk.source == "lexical.md"
    assert lexical.bm25_score > 0
    assert lexical.vector_score == -1
    assert lexical.rrf_score == pytest.approx(1 / 61)
    assert vector.chunk.source == "vector.md"
    assert vector.bm25_score == 0
    assert vector.vector_score == 1
    assert vector.rrf_score == pytest.approx(1 / 61)
    assert retriever.retrieve("no-match") == []


def test_persisted_index_retrieves_identical_results_without_reembedding_docs(
    tmp_path, retriever
):
    path = tmp_path / "indexes" / "rag.json"
    query = "Nginx 504 proxy_read_timeout 超时"
    retriever.save(path)
    provider = Mock(wraps=LocalHashEmbeddingProvider())

    loaded = HybridRetriever.load(path, provider)

    provider.embed.assert_not_called()
    assert loaded.retrieve(query) == retriever.retrieve(query)
    provider.embed.assert_called_once_with([query])
    data = json.loads(path.read_text(encoding="utf-8"))
    assert len(data["chunks"]) == len(data["vectors"]) == len(data["term_counts"])
    assert data["version"] == 1


def test_grounded_question_passes_chunks_and_source_labels_to_llm(retriever, settings):
    query = "Pod 报 OOMKilled 退出码 137 怎么排查"
    llm = Mock(spec=UnifiedLLMClient)
    llm.chat.return_value = LLMResponse(
        content="核查上次终止原因。",
        model="test-model",
        provider_role="primary",
        fallback_used=False,
        latency_ms=12.0,
        ttft_ms=5.0,
        prompt_tokens=50,
        completion_tokens=12,
        trace_id=str(uuid4()),
    )

    result = RAGPipeline(retriever, llm, settings).ask(query, top_k=2, stream=True)

    assert result.refused is False
    assert result.refusal_reason is None
    assert result.answer == llm.chat.return_value.content
    assert result.trace_id == llm.chat.return_value.trace_id
    assert len(result.citations) == len(result.retrieved_chunks) == 2
    (messages,), options = llm.chat.call_args
    assert options == {"stream": True}
    assert messages[0]["role"] == "system"
    assert "仅依据" in messages[0]["content"]
    assert "[来源: source#heading_path]" in messages[0]["content"]
    submitted = json.loads(messages[1]["content"].split("\n", 1)[1])
    assert submitted["question"] == query
    for citation, hit, evidence in zip(
        result.citations, result.retrieved_chunks, submitted["references"]
    ):
        assert citation.chunk_id == hit.chunk.chunk_id
        assert citation.line_start == hit.chunk.line_start
        assert citation.line_end == hit.chunk.line_end
        assert citation.rrf_score == hit.rrf_score
        assert evidence == {
            "citation": f"[来源: {citation.source}#{citation.heading_path}]",
            "text": hit.chunk.text,
        }


@pytest.mark.parametrize(
    ("query", "reason"),
    [(OUT_OF_SCOPE, "low_relevance"), ("", "no_hits")],
    ids=["weather", "empty_query"],
)
def test_refusal_skips_llm_and_writes_trace(retriever, settings, query, reason):
    llm = Mock(spec=UnifiedLLMClient)

    result = RAGPipeline(retriever, llm, settings).ask(query)

    assert result.refused is True
    assert result.refusal_reason == reason
    assert result.citations == []
    assert result.llm_response is None
    assert "补充服务名称" in result.answer
    llm.chat.assert_not_called()
    [line] = settings.trace_log_path.read_text(encoding="utf-8").splitlines()
    trace = TraceRecord.model_validate_json(line)
    assert trace.trace_id == result.trace_id
    assert trace.provider_role == "rag_refusal"
    assert trace.status == "success"
    assert trace.refused is True
    assert trace.retrieved_count == len(result.retrieved_chunks)
    assert trace.top_score == (
        result.retrieved_chunks[0].rrf_score if result.retrieved_chunks else None
    )
    assert trace.prompt_tokens == trace.completion_tokens == 0


def test_openai_embedding_provider_uses_injected_client_and_input_order():
    client = Mock()
    client.embeddings.create.return_value = SimpleNamespace(
        data=[
            SimpleNamespace(index=1, embedding=[0.0, 1.0]),
            SimpleNamespace(index=0, embedding=[1.0, 0.0]),
        ]
    )
    provider = OpenAIEmbeddingProvider("test-embeddings", client=client)

    assert provider.embed(["故障", "日志"]) == [[1.0, 0.0], [0.0, 1.0]]
    assert provider.embed([]) == []
    client.embeddings.create.assert_called_once_with(
        model="test-embeddings", input=["故障", "日志"], encoding_format="float"
    )


def test_cli_indexes_and_answers_offline(tmp_path):
    index_path = tmp_path / "cache" / "index.json"
    trace_path = tmp_path / "traces.jsonl"
    env = {
        **os.environ,
        "LLM_MOCK_MODE": "true",
        "EMBEDDING_MODE": "local",
        "TRACE_LOG_PATH": str(trace_path),
        "PYTHONUTF8": "1",
    }
    command = [sys.executable, "-m", "ops_copilot.cli"]

    indexed = subprocess.run(
        [
            *command,
            "index",
            "--docs-dir",
            str(DOCS_DIR),
            "--index-path",
            str(index_path),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert indexed.returncode == 0, indexed.stderr
    assert "已索引 3 份文档" in indexed.stdout
    assert index_path.is_file()

    answered = subprocess.run(
        [
            *command,
            "ask",
            "Pod 出现 OOMKilled 退出码 137 怎么排查？",
            "--index-path",
            str(index_path),
            "--top-k",
            "1",
            "--stream",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert answered.returncode == 0, answered.stderr
    assert "已回答" in answered.stdout
    assert "离线检索摘要" in answered.stdout
    assert "k8s_pod_crashloop_runbook.md" in answered.stdout
    assert "rrf_score=" in answered.stdout
    [line] = trace_path.read_text(encoding="utf-8").splitlines()
    trace = TraceRecord.model_validate_json(line)
    assert trace.provider_role == "mock"
    assert trace.trace_id in answered.stdout
