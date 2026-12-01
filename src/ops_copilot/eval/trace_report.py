from collections import Counter
from contextlib import suppress
from math import isfinite
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from ops_copilot.eval import latency_percentiles, markdown_cell
from ops_copilot.observability.tracer import TraceRecord


class TraceSummary(BaseModel):
    total_records: int = 0
    success_count: int = 0
    error_count: int = 0
    success_rate: float = 0.0
    fallback_count: int = 0
    fallback_rate: float = 0.0
    refusal_count: int = 0
    refusal_rate: float = 0.0
    by_provider_role: dict[str, int] = Field(default_factory=dict)
    mcp_tool_counts: dict[str, int] = Field(default_factory=dict)
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    invalid_records: int = 0
    ttft_samples: int = 0
    p50_ttft_ms: float = 0.0
    p95_ttft_ms: float = 0.0
    tpot_samples: int = 0
    p50_tpot_ms: float = 0.0
    p95_tpot_ms: float = 0.0


def summarize_traces(trace_path: str | Path) -> TraceSummary:
    summary = TraceSummary()
    roles: Counter[str] = Counter()
    tools: Counter[str] = Counter()
    latencies: list[float] = []
    ttft_samples: list[float] = []
    tpot_samples: list[float] = []
    with suppress(FileNotFoundError), Path(trace_path).open("rb") as source:
        for line in source:
            if not line.strip():
                continue
            try:
                record = TraceRecord.model_validate_json(line)
            except ValidationError:
                summary.invalid_records += 1
                continue
            if not isfinite(record.latency_ms) or record.latency_ms < 0:
                summary.invalid_records += 1
                continue

            roles[record.provider_role] += 1
            if record.provider_role == "mcp_tool" and record.tool_name:
                tools[record.tool_name] += 1
            latencies.append(record.latency_ms)
            summary.success_count += record.status == "success"
            summary.fallback_count += record.fallback_used
            summary.refusal_count += (
                record.refused is True or record.provider_role == "rag_refusal"
            )
            summary.total_prompt_tokens += record.prompt_tokens
            summary.total_completion_tokens += record.completion_tokens

            ttft = record.ttft_ms
            if (
                record.status == "success"
                and record.provider_role in ("primary", "fallback")
                and ttft is not None
                and 0 <= ttft <= record.latency_ms
            ):
                ttft_samples.append(ttft)
                if record.completion_tokens > 1:
                    tpot_samples.append(
                        (record.latency_ms - ttft) / (record.completion_tokens - 1)
                    )

    summary.total_records = total = len(latencies)
    summary.error_count = total - summary.success_count
    if total:
        summary.success_rate = summary.success_count / total
        summary.fallback_rate = summary.fallback_count / total
        summary.refusal_rate = summary.refusal_count / total
    summary.by_provider_role = dict(sorted(roles.items()))
    summary.mcp_tool_counts = dict(sorted(tools.items()))
    summary.p50_latency_ms, summary.p95_latency_ms = latency_percentiles(latencies)
    summary.ttft_samples = len(ttft_samples)
    summary.p50_ttft_ms, summary.p95_ttft_ms = latency_percentiles(ttft_samples)
    summary.tpot_samples = len(tpot_samples)
    summary.p50_tpot_ms, summary.p95_tpot_ms = latency_percentiles(tpot_samples)
    return summary


def format_trace_markdown(summary: TraceSummary) -> str:
    lines = [
        "# Trace 运营报表",
        "",
        "| 指标 | 结果 |",
        "| --- | ---: |",
        f"| 有效记录 | {summary.total_records} |",
        f"| 成功 / 错误 | {summary.success_count} / {summary.error_count} |",
        f"| 成功率 | {summary.success_rate:.2%} |",
        f"| 应用主备切换 | {summary.fallback_count}（{summary.fallback_rate:.2%}） |",
        f"| 拒答 | {summary.refusal_count}（{summary.refusal_rate:.2%}） |",
        f"| P50 记录耗时 | {summary.p50_latency_ms:.2f} ms |",
        f"| P95 记录耗时 | {summary.p95_latency_ms:.2f} ms |",
        f"| Prompt Tokens | {summary.total_prompt_tokens} |",
        f"| Completion Tokens | {summary.total_completion_tokens} |",
        f"| 已跳过无效记录 | {summary.invalid_records} |",
        "",
        "成功、切换与拒答比例均以有效 trace 记录为分母。",
        "",
        "## 真实模型流式指标",
        "",
        "| 指标 | 样本 | P50 | P95 |",
        "| --- | ---: | ---: | ---: |",
    ]
    for label, count, p50, p95 in (
        ("TTFT", summary.ttft_samples, summary.p50_ttft_ms, summary.p95_ttft_ms),
        ("近似 TPOT", summary.tpot_samples, summary.p50_tpot_ms, summary.p95_tpot_ms),
    ):
        values = f"{p50:.2f} ms | {p95:.2f} ms" if count else "— | —"
        lines.append(f"| {label} | {count} | {values} |")
    for heading, counts in (
        ("按 Provider Role", summary.by_provider_role),
        ("MCP 工具调用（含失败）", summary.mcp_tool_counts),
    ):
        lines.extend(["", f"## {heading}", "", "| 名称 | 次数 |", "| --- | ---: |"])
        lines.extend(
            f"| {markdown_cell(name)} | {count} |" for name, count in counts.items()
        )
        if not counts:
            lines.append("| — | 0 |")
    return "\n".join(lines) + "\n"
