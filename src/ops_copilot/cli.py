import argparse
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path

from openai import APIError

from ops_copilot.agent.copilot import OpsCopilotAgent
from ops_copilot.config import get_settings
from ops_copilot.eval.runner import format_eval_markdown, run_eval
from ops_copilot.eval.trace_report import format_trace_markdown, summarize_traces
from ops_copilot.llm.client import LLMCallError, UnifiedLLMClient
from ops_copilot.mcp.server import OpsMCPServer
from ops_copilot.mcp.ticket_store import ReadOnlyTicketStore, init_sample_db
from ops_copilot.rag.chunker import load_and_chunk_dir
from ops_copilot.rag.embeddings import create_embedding_provider
from ops_copilot.rag.models import Citation
from ops_copilot.rag.pipeline import RAGPipeline
from ops_copilot.rag.retriever import HybridRetriever
from ops_copilot.web.server import create_web_server


def _print_citations(citations: list[Citation]) -> None:
    print("引用来源：")
    if not citations:
        print("  无")
    for citation in citations:
        print(
            f"  - {citation.source} | {citation.heading_path} | "
            f"L{citation.line_start}-L{citation.line_end} | "
            f"rrf_score={citation.rrf_score:.6f}"
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enterprise Ops Copilot 运维文档问答")
    commands = parser.add_subparsers(dest="command", required=True)
    index = commands.add_parser("index", help="构建并保存 Markdown 检索索引")
    ask = commands.add_parser("ask", help="检索运维文档并生成带来源的回答")
    init_db = commands.add_parser("init-db", help="初始化 SQLite 模拟工单库")
    copilot = commands.add_parser("copilot", help="联合查询工单与运维手册")
    mcp_serve = commands.add_parser("mcp-serve", help="启动 stdio MCP Server")
    evaluate = commands.add_parser("eval", help="运行黄金用例评测")
    report = commands.add_parser("report", help="汇总 JSONL Trace 运营指标")
    serve = commands.add_parser("serve", help="启动 Enterprise Ops Copilot 本地演示台")
    for command in (index, ask, copilot, evaluate, serve):
        command.add_argument("--docs-dir", type=Path, help="Markdown 文档所在目录")
        command.add_argument("--index-path", type=Path, help="索引 JSON 路径")
    for command in (ask, copilot):
        command.add_argument("query", metavar="问题")
        command.add_argument("--top-k", type=int, help="最多召回的切块数")
        command.add_argument(
            "--stream", action="store_true", help="以流式模式读取并聚合模型文本"
        )
    for command in (init_db, copilot, mcp_serve, evaluate, serve):
        command.add_argument("--db-path", type=Path, help="SQLite 工单库路径")
    init_db.add_argument("--overwrite", action="store_true", help="重建两张样例工单表")
    evaluate.add_argument(
        "--cases",
        type=Path,
        default=Path("evals/golden_cases.json"),
        help="黄金用例 JSON",
    )
    evaluate.add_argument("--output-md", type=Path, help="可选的 Markdown 报告输出路径")
    evaluate.add_argument("--strict", action="store_true", help="用例失败时退出码为 1")
    evaluate.add_argument(
        "--stream", action="store_true", help="启用流式模型调用并采集 TTFT"
    )
    report.add_argument("--trace-path", type=Path, help="默认为 TRACE_LOG_PATH")
    serve.add_argument("--host", default="127.0.0.1", help="监听地址")
    serve.add_argument("--port", type=int, default=8000, help="监听端口")
    serve.add_argument(
        "--cases",
        type=Path,
        default=Path("evals/golden_cases.json"),
        help="黄金用例 JSON",
    )
    args = parser.parse_args(argv)
    if (
        args.command in ("ask", "copilot")
        and args.top_k is not None
        and args.top_k <= 0
    ):
        parser.error("--top-k 必须大于 0")
    if args.command == "serve" and not 0 <= args.port <= 65535:
        parser.error("--port 必须在 0 到 65535 之间")

    try:
        settings = get_settings()
        if args.command == "report":
            summary = summarize_traces(args.trace_path or settings.trace_log_path)
            print(format_trace_markdown(summary), end="")
            return 0
        db_path = getattr(args, "db_path", None) or settings.mcp_db_path
        if args.command == "init-db":
            init_sample_db(db_path, overwrite=args.overwrite)
            services, incidents = ReadOnlyTicketStore(db_path).counts()
            print(f"工单库已初始化，共 {services} 项服务和 {incidents} 条工单。")
            print(f"工单库路径：{db_path}")
            return 0
        if args.command == "mcp-serve":
            OpsMCPServer(ReadOnlyTicketStore(db_path)).serve_stdio()
            return 0
        if args.command == "serve":
            with create_web_server(
                args.host,
                args.port,
                settings=settings,
                docs_dir=args.docs_dir,
                index_path=args.index_path,
                db_path=db_path,
                cases_path=args.cases,
            ) as server:
                mode = "OFFLINE MOCK" if settings.llm_mock_mode else "LIVE LLM"
                print(f"Enterprise Ops Copilot · {mode}", flush=True)
                print(f"访问地址 http://{args.host}:{server.server_port}", flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    print("\nWeb UI 已停止。")
            return 0

        docs_dir = args.docs_dir or settings.rag_docs_dir
        index_path = args.index_path or settings.rag_index_path
        provider = create_embedding_provider(settings)

        if args.command == "index" or not index_path.exists():
            chunks = load_and_chunk_dir(docs_dir)
            retriever = HybridRetriever(chunks, provider)
            retriever.save(index_path)
            document_count = len({chunk.source for chunk in chunks})
            print(f"已索引 {document_count} 份文档，共 {len(chunks)} 个切块。")
            print(f"索引路径：{index_path}")
        else:
            retriever = HybridRetriever.load(index_path, provider)

        if args.command == "index":
            return 0
        llm_client = UnifiedLLMClient(settings)
        pipeline = RAGPipeline(retriever, llm_client, settings)
        if args.command in ("copilot", "eval"):
            if not db_path.exists():
                init_sample_db(db_path)
            agent = OpsCopilotAgent(
                pipeline,
                OpsMCPServer(ReadOnlyTicketStore(db_path)),
                llm_client,
                settings,
            )
            if args.command == "eval":
                summary = run_eval(args.cases, agent, stream=args.stream)
                markdown = format_eval_markdown(summary)
                print(markdown, end="")
                if args.output_md is not None:
                    args.output_md.parent.mkdir(parents=True, exist_ok=True)
                    args.output_md.write_text(markdown, encoding="utf-8")
                return int(args.strict and summary.passed < summary.total)
            result = agent.ask(args.query, top_k=args.top_k, stream=args.stream)
            print(f"route: {result.route}")
            print(f"\n{result.answer}\n")
            print("MCP 工具审计：")
            if not result.tool_calls:
                print("  无")
            for call in result.tool_calls:
                print(
                    f"  - {call.tool_name} {call.arguments} | {call.status} | "
                    f"row_count={call.row_count} | latency_ms={call.latency_ms:.3f}"
                )
            print(f"关联工单：{', '.join(result.incident_ids) or '无'}")
        else:
            result = pipeline.ask(args.query, top_k=args.top_k, stream=args.stream)
            print(f"状态：{'已拒答' if result.refused else '已回答'}")
            print(f"\n{result.answer}\n")
        _print_citations(result.citations)
        print(f"trace_id: {result.trace_id}")
    except APIError as error:
        print(f"Embedding 请求失败（{type(error).__name__}）", file=sys.stderr)
        return 1
    except (LLMCallError, OSError, ValueError, sqlite3.Error) as error:
        print(f"执行失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
