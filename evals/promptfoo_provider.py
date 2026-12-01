from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from ops_copilot.agent.copilot import OpsCopilotAgent
from ops_copilot.config import Settings
from ops_copilot.llm.client import UnifiedLLMClient
from ops_copilot.mcp.server import OpsMCPServer
from ops_copilot.mcp.ticket_store import ReadOnlyTicketStore, init_sample_db
from ops_copilot.observability.tracer import JsonlTracer
from ops_copilot.rag.chunker import load_and_chunk_dir
from ops_copilot.rag.embeddings import LocalHashEmbeddingProvider
from ops_copilot.rag.pipeline import RAGPipeline
from ops_copilot.rag.retriever import HybridRetriever

_ROOT = Path(__file__).resolve().parents[1]


@lru_cache(maxsize=4)
def _agent(docs_dir: Path, db_path: Path, trace_path: Path) -> OpsCopilotAgent:
    settings = Settings(
        _env_file=None,
        llm_mock_mode=True,
        embedding_mode="local",
        rag_docs_dir=docs_dir,
        mcp_db_path=db_path,
        trace_log_path=trace_path,
    )
    tracer = JsonlTracer(trace_path)
    if not db_path.exists():
        init_sample_db(db_path)
    mcp = OpsMCPServer(ReadOnlyTicketStore(db_path), tracer)
    llm = UnifiedLLMClient(settings)
    retriever = HybridRetriever(
        load_and_chunk_dir(docs_dir), LocalHashEmbeddingProvider()
    )
    rag = RAGPipeline(retriever, llm, settings, tracer)
    return OpsCopilotAgent(rag, mcp, llm, settings)


def call_api(
    prompt: str, options: Mapping[str, Any], context: Mapping[str, Any]
) -> dict[str, Any]:
    """Promptfoo's synchronous Python provider entry point."""
    config = options.get("config", {})
    agent = _agent(
        _ROOT / config.get("docs_dir", "data/sample_docs"),
        _ROOT / config.get("db_path", "logs/ops_tickets.db"),
        _ROOT / config.get("trace_path", "logs/promptfoo_traces.jsonl"),
    )
    response = agent.ask(prompt)
    return {
        "output": response.answer,
        "metadata": {
            "route": response.route,
            "refused": response.refused,
            "incident_ids": response.incident_ids,
            "citations": [
                citation.model_dump(mode="json") for citation in response.citations
            ],
            "trace_id": response.trace_id,
        },
    }
