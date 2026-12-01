import json
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

import pytest

from ops_copilot.config import Settings
from ops_copilot.web.server import create_web_server

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def web(tmp_path):
    index_path = tmp_path / "indexes" / "rag.json"
    db_path = tmp_path / "tickets" / "ops.db"
    settings = Settings(
        _env_file=None,
        llm_mock_mode=True,
        embedding_mode="local",
        rag_top_k=4,
        rag_min_bm25_score=0.8,
        rag_min_vector_score=0.22,
        trace_log_path=tmp_path / "traces.jsonl",
    )
    with create_web_server(
        "127.0.0.1",
        0,
        settings=settings,
        docs_dir=ROOT / "data" / "sample_docs",
        index_path=index_path,
        db_path=db_path,
        cases_path=ROOT / "evals" / "golden_cases.json",
    ) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()

        def request(method, path, data=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            try:
                if isinstance(data, dict):
                    data = json.dumps(data, ensure_ascii=False).encode("utf-8")
                conn.request(
                    method,
                    path,
                    body=data,
                    headers={"Content-Type": "application/json"},
                )
                reply = conn.getresponse()
                return reply.status, reply.getheader("Content-Type"), reply.read()
            finally:
                conn.close()

        try:
            assert index_path.is_file() and db_path.is_file()
            yield request
        finally:
            server.shutdown()
            thread.join(timeout=10)


@pytest.mark.parametrize(
    ("path", "content_type", "marker"),
    [
        ("/", "text/html", "Enterprise Ops Copilot"),
        ("/styles.css", "text/css", "--bg-canvas: #0B0F17"),
        ("/app.js", "text/javascript", "/api/ask"),
    ],
)
def test_web_serves_allowlisted_static_assets(web, path, content_type, marker):
    status, mime, body = web("GET", path)
    assert status == 200
    assert mime == f"{content_type}; charset=utf-8"
    assert marker in body.decode("utf-8")


@pytest.mark.parametrize(
    "path", ["/../config.py", "/%2e%2e/config.py", "/static/app.js"]
)
def test_web_rejects_paths_outside_allowlist(web, path):
    status, mime, body = web("GET", path)
    assert status == 404
    assert mime == "application/json; charset=utf-8"
    assert "error" in json.loads(body)


def test_web_health_reports_index_mode_and_services(web):
    status, mime, body = web("GET", "/api/health")
    health = json.loads(body)
    assert status == 200 and mime == "application/json; charset=utf-8"
    assert health["status"] == "ok" and health["mock_mode"] is True
    assert health["embedding_mode"] == "local" and health["model"] == "ops-copilot-mock"
    assert health["doc_chunks"] > 0
    assert health["services"] == ["billing-db", "checkout-api", "orders-api"]


@pytest.mark.parametrize(
    ("query", "route", "refused"),
    [
        ("checkout-api 最近为什么报警？按手册该怎么排查？", "hybrid_mcp_rag", False),
        ("Pod 出现 OOMKilled 退出码 137 怎么排查？", "rag_only", False),
        ("checkout-api 的负责人是谁？", "mcp_only", False),
        ("明天上海天气怎么样？", "refused", True),
    ],
)
def test_web_ask_preserves_routes_and_evidence(web, query, route, refused):
    status, mime, body = web(
        "POST", "/api/ask", {"query": query, "top_k": 1, "stream": True}
    )
    assert status == 200 and mime == "application/json; charset=utf-8"
    result = json.loads(body)
    assert result["route"] == route and result["refused"] is refused
    assert result["answer"] and result["trace_id"] and result["latency_ms"] >= 0
    assert bool(result["tool_calls"]) is (route in ("hybrid_mcp_rag", "mcp_only"))
    assert bool(result["citations"]) is (route in ("hybrid_mcp_rag", "rag_only"))
    if route == "hybrid_mcp_rag":
        assert result["incident_ids"] == ["INC-2026-001"]
        assert result["citations"][0]["source"] == "k8s_pod_crashloop_runbook.md"


@pytest.mark.parametrize(
    "data",
    [{"query": " \n "}, b"{bad", b'["not an object"]', {"query": "Pod", "top_k": 0}],
    ids=["blank", "malformed", "non_object", "invalid_parameters"],
)
def test_web_ask_rejects_invalid_requests(web, data):
    status, mime, body = web("POST", "/api/ask", data)
    assert status == 400 and mime == "application/json; charset=utf-8"
    assert "error" in json.loads(body)


def test_web_limits_request_body(web):
    status, _, body = web("POST", "/api/ask", b"x" * (64 * 1024 + 1))
    assert status == 413
    assert "64 KB" in json.loads(body)["error"]


def test_web_eval_and_report_expose_full_summaries(web):
    status, _, body = web("GET", "/api/report")
    assert status == 200 and json.loads(body)["total_records"] == 0

    status, mime, body = web("POST", "/api/eval")
    assert status == 200 and mime == "application/json; charset=utf-8"
    summary = json.loads(body)
    assert summary["passed"] == summary["total"] == len(summary["results"]) == 24
    assert summary["pass_rate"] == summary["route_accuracy"] == 1

    status, mime, body = web("GET", "/api/report")
    assert status == 200 and mime == "application/json; charset=utf-8"
    report = json.loads(body)
    assert report["success_count"] == report["total_records"] > 0
    assert report["by_provider_role"]["rag_refusal"] == report["refusal_count"] == 5
    assert report["mcp_tool_counts"]["get_service_owner"] > 0
