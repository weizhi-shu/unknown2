import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from openai import APIError

from ops_copilot.config import get_settings
from ops_copilot.llm.client import LLMCallError, UnifiedLLMClient
from ops_copilot.rag.chunker import load_and_chunk_dir
from ops_copilot.rag.embeddings import (
    EmbeddingProvider,
    LocalHashEmbeddingProvider,
    OpenAIEmbeddingProvider,
)
from ops_copilot.rag.pipeline import RAGPipeline
from ops_copilot.rag.retriever import HybridRetriever


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enterprise Ops Copilot 运维文档问答")
    commands = parser.add_subparsers(dest="command", required=True)
    index = commands.add_parser("index", help="构建并保存 Markdown 检索索引")
    ask = commands.add_parser("ask", help="检索运维文档并生成带来源的回答")
    for command in (index, ask):
        command.add_argument("--docs-dir", type=Path, help="Markdown 文档所在目录")
        command.add_argument("--index-path", type=Path, help="索引 JSON 路径")
    ask.add_argument("query", metavar="问题")
    ask.add_argument("--top-k", type=int, help="最多召回的切块数")
    ask.add_argument(
        "--stream", action="store_true", help="以流式模式读取并聚合模型文本"
    )
    args = parser.parse_args(argv)
    if args.command == "ask" and args.top_k is not None and args.top_k <= 0:
        parser.error("--top-k 必须大于 0")

    try:
        settings = get_settings()
        docs_dir = args.docs_dir or settings.rag_docs_dir
        index_path = args.index_path or settings.rag_index_path
        provider: EmbeddingProvider
        if settings.embedding_mode == "openai":
            provider = OpenAIEmbeddingProvider(
                model=settings.embedding_model,
                base_url=settings.embedding_base_url,
                api_key=settings.embedding_api_key.get_secret_value(),
            )
        else:
            provider = LocalHashEmbeddingProvider()

        if args.command == "index" or not index_path.exists():
            chunks = load_and_chunk_dir(docs_dir)
            retriever = HybridRetriever(chunks, provider)
            retriever.save(index_path)
            document_count = len({chunk.source for chunk in chunks})
            print(f"已索引 {document_count} 份文档，共 {len(chunks)} 个切块。")
            print(f"索引路径：{index_path}")
        else:
            retriever = HybridRetriever.load(index_path, provider)

        if args.command == "ask":
            pipeline = RAGPipeline(retriever, UnifiedLLMClient(settings), settings)
            result = pipeline.ask(args.query, top_k=args.top_k, stream=args.stream)
            print(f"状态：{'已拒答' if result.refused else '已回答'}")
            print(f"\n{result.answer}\n")
            print("引用来源：")
            if not result.citations:
                print("  无")
            for citation in result.citations:
                print(
                    f"  - {citation.source} | {citation.heading_path} | "
                    f"L{citation.line_start}-L{citation.line_end} | "
                    f"rrf_score={citation.rrf_score:.6f}"
                )
            print(f"trace_id: {result.trace_id}")
    except APIError as error:
        print(f"Embedding 请求失败（{type(error).__name__}）", file=sys.stderr)
        return 1
    except (LLMCallError, OSError, ValueError) as error:
        print(f"执行失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
