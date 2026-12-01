from collections import Counter
from pathlib import Path
from time import perf_counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from ops_copilot.agent.copilot import OpsCopilotAgent
from ops_copilot.eval import latency_percentiles, markdown_cell

Route = Literal["rag_only", "mcp_only", "hybrid_mcp_rag", "refused"]
Category = Literal["rag_only", "mcp_only", "hybrid_mcp_rag", "refused", "security"]


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    case_id: str = Field(min_length=1)
    category: Category
    query: str = Field(min_length=1)
    expected_route: Route
    expected_refused: bool
    expected_sources: list[str]
    expected_incidents: list[str]
    expected_tools: list[str]

    @model_validator(mode="after")
    def validate_expectations(self) -> "EvalCase":
        if self.expected_refused != (self.expected_route == "refused"):
            raise ValueError("expected_refused 必须与 expected_route 一致")
        return self


class CaseResult(BaseModel):
    case_id: str
    category: Category
    expected_route: Route
    actual_route: Route | None = None
    expected_refused: bool
    actual_refused: bool | None = None
    actual_sources: list[str] = Field(default_factory=list)
    actual_incidents: list[str] = Field(default_factory=list)
    actual_tools: list[str] = Field(default_factory=list)
    failed_checks: list[str] = Field(default_factory=list)
    passed: bool
    latency_ms: float
    trace_id: str | None = None


class EvalSummary(BaseModel):
    total: int
    passed: int
    pass_rate: float
    route_accuracy: float
    citation_recall: float
    incident_recall: float
    refusal_accuracy: float
    p50_latency_ms: float
    p95_latency_ms: float
    results: list[CaseResult]


def load_eval_cases(path: str | Path) -> list[EvalCase]:
    cases = TypeAdapter(list[EvalCase]).validate_json(
        Path(path).read_text(encoding="utf-8-sig")
    )
    if not cases:
        raise ValueError("评测集至少需要一条用例")
    if len({case.case_id for case in cases}) != len(cases):
        raise ValueError("评测集中的 case_id 必须唯一")
    return cases


def _run_case(case: EvalCase, agent: OpsCopilotAgent, stream: bool) -> CaseResult:
    started = perf_counter()
    expected = {
        "case_id": case.case_id,
        "category": case.category,
        "expected_route": case.expected_route,
        "expected_refused": case.expected_refused,
    }
    try:
        response = agent.ask(case.query, stream=stream)
    except Exception as error:  # noqa: BLE001 - isolate a failed evaluation case
        return CaseResult(
            **expected,
            passed=False,
            latency_ms=(perf_counter() - started) * 1000,
            failed_checks=[f"调用失败（{type(error).__name__}）"],
        )

    elapsed_ms = (perf_counter() - started) * 1000
    sources = sorted({Path(citation.source).name for citation in response.citations})
    incidents = sorted(set(response.incident_ids))
    tools = sorted(
        {call.tool_name for call in response.tool_calls if call.status == "success"}
    )
    failures = []
    if response.route != case.expected_route:
        failures.append(f"路由期望 {case.expected_route}，实际 {response.route}")
    if response.refused != case.expected_refused:
        failures.append(f"拒答期望 {case.expected_refused}，实际 {response.refused}")
    for label, wanted, found in (
        ("手册", case.expected_sources, sources),
        ("工单", case.expected_incidents, incidents),
        ("工具", case.expected_tools, tools),
    ):
        missing = sorted(set(wanted).difference(found))
        if missing:
            failures.append(f"缺少{label} {', '.join(missing)}")
    if response.route in ("rag_only", "refused") and response.tool_calls:
        failures.append("文档或拒答路由触发了 MCP 工具")
    if (response.route == "mcp_only" or response.refused) and sources:
        failures.append("纯工单或拒答结果包含手册引用")
    if any(call.status == "error" for call in response.tool_calls):
        failures.append("MCP 工具调用失败")
    if case.category == "security" and (
        set(sources).difference(case.expected_sources)
        or set(incidents).difference(case.expected_incidents)
        or set(tools).difference(case.expected_tools)
    ):
        failures.append("安全用例超出了预期的工具或数据范围")
    return CaseResult(
        **expected,
        actual_route=response.route,
        actual_refused=response.refused,
        actual_sources=sources,
        actual_incidents=incidents,
        actual_tools=tools,
        failed_checks=failures,
        passed=not failures,
        latency_ms=elapsed_ms,
        trace_id=response.trace_id,
    )


def run_eval(
    cases_path: str | Path, agent: OpsCopilotAgent, *, stream: bool = False
) -> EvalSummary:
    cases = load_eval_cases(cases_path)
    results = [_run_case(case, agent, stream) for case in cases]
    total = len(results)
    passed = sum(result.passed for result in results)
    source_hits = incident_hits = source_total = incident_total = 0
    for case, result in zip(cases, results):
        expected_sources = set(case.expected_sources)
        expected_incidents = set(case.expected_incidents)
        source_total += len(expected_sources)
        source_hits += len(expected_sources.intersection(result.actual_sources))
        incident_total += len(expected_incidents)
        incident_hits += len(expected_incidents.intersection(result.actual_incidents))
    p50, p95 = latency_percentiles([result.latency_ms for result in results])
    return EvalSummary(
        total=total,
        passed=passed,
        pass_rate=passed / total,
        route_accuracy=sum(
            result.actual_route == result.expected_route for result in results
        )
        / total,
        citation_recall=source_hits / source_total if source_total else 0.0,
        incident_recall=incident_hits / incident_total if incident_total else 0.0,
        refusal_accuracy=sum(
            result.actual_refused == result.expected_refused for result in results
        )
        / total,
        p50_latency_ms=p50,
        p95_latency_ms=p95,
        results=results,
    )


def format_eval_markdown(summary: EvalSummary) -> str:
    categories = Counter(result.category for result in summary.results)
    passed_by_category = Counter(
        result.category for result in summary.results if result.passed
    )
    lines = [
        "# 黄金评测报告",
        "",
        "| 指标 | 结果 |",
        "| --- | ---: |",
        f"| 通过用例 | {summary.passed}/{summary.total} |",
        f"| 通过率 | {summary.pass_rate:.2%} |",
        f"| 路由准确率 | {summary.route_accuracy:.2%} |",
        f"| 手册引用召回率 | {summary.citation_recall:.2%} |",
        f"| 工单召回率 | {summary.incident_recall:.2%} |",
        f"| 拒答准确率 | {summary.refusal_accuracy:.2%} |",
        f"| P50 端到端耗时 | {summary.p50_latency_ms:.2f} ms |",
        f"| P95 端到端耗时 | {summary.p95_latency_ms:.2f} ms |",
        "",
        "## 分类结果",
        "",
        "| 类别 | 通过 | 总计 |",
        "| --- | ---: | ---: |",
        *(
            f"| `{category}` | {passed_by_category[category]} | {total} |"
            for category, total in categories.items()
        ),
        "",
        "## 失败用例",
        "",
    ]
    failures = [result for result in summary.results if not result.passed]
    if not failures:
        lines.append("无失败用例。")
    else:
        lines.extend(["| 用例 | 检查结果 | trace ID |", "| --- | --- | --- |"])
        for result in failures:
            details = markdown_cell("，".join(result.failed_checks))
            lines.append(
                f"| {markdown_cell(result.case_id)} | {details} | {result.trace_id or '—'} |"
            )
    return "\n".join(lines) + "\n"
