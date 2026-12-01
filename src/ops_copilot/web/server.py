import json
import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from time import perf_counter
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ops_copilot.agent.copilot import OpsCopilotAgent
from ops_copilot.config import Settings, get_settings
from ops_copilot.eval.runner import run_eval
from ops_copilot.eval.trace_report import summarize_traces
from ops_copilot.llm.client import UnifiedLLMClient
from ops_copilot.mcp.server import OpsMCPServer
from ops_copilot.mcp.ticket_store import ReadOnlyTicketStore, init_sample_db
from ops_copilot.observability.tracer import JsonlTracer
from ops_copilot.rag.chunker import load_and_chunk_dir
from ops_copilot.rag.embeddings import create_embedding_provider
from ops_copilot.rag.pipeline import RAGPipeline
from ops_copilot.rag.retriever import HybridRetriever

_LOGGER = logging.getLogger(__name__)
_MAX_BODY_BYTES = 64 * 1024
_STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'self'"
)


class _AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    query: str = Field(min_length=1)
    top_k: int | None = Field(default=None, gt=0)
    stream: bool = False


class _RequestError(ValueError):
    def __init__(
        self, message: str, status: HTTPStatus = HTTPStatus.BAD_REQUEST
    ) -> None:
        super().__init__(message)
        self.status = status


def create_web_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    settings: Settings | None = None,
    docs_dir: str | Path | None = None,
    index_path: str | Path | None = None,
    db_path: str | Path | None = None,
    cases_path: str | Path | None = None,
) -> ThreadingHTTPServer:
    settings = settings if settings is not None else get_settings()
    index = Path(index_path or settings.rag_index_path)
    database = Path(db_path or settings.mcp_db_path)
    cases = Path(cases_path or "evals/golden_cases.json").resolve()
    trace_path = settings.trace_log_path.resolve()
    assets = files("ops_copilot.web").joinpath("static")
    static = {
        path: (assets.joinpath(name).read_bytes(), content_type)
        for path, (name, content_type) in _STATIC_ROUTES.items()
    }

    provider = create_embedding_provider(settings)
    if index.exists():
        retriever = HybridRetriever.load(index, provider)
    else:
        chunks = load_and_chunk_dir(docs_dir or settings.rag_docs_dir)
        retriever = HybridRetriever(chunks, provider)
        retriever.save(index)
    if not database.exists():
        init_sample_db(database)
    store = ReadOnlyTicketStore(database)
    tracer = JsonlTracer(trace_path)
    llm = UnifiedLLMClient(settings)
    rag = RAGPipeline(retriever, llm, settings, tracer)
    agent = OpsCopilotAgent(rag, OpsMCPServer(store, tracer), llm, settings)
    health = {
        "status": "ok",
        "mock_mode": settings.llm_mock_mode,
        "model": "ops-copilot-mock"
        if settings.llm_mock_mode
        else settings.primary_model,
        "embedding_mode": settings.embedding_mode,
        "doc_chunks": retriever.chunk_count,
        "services": store.known_services(),
    }

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def _send(self, status: HTTPStatus, content: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", _CONTENT_SECURITY_POLICY)
            self.end_headers()
            self.wfile.write(content)

        def _send_json(
            self, result: dict[str, Any], status: HTTPStatus = HTTPStatus.OK
        ) -> None:
            self._send(
                status,
                json.dumps(result, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
            )

        def _read_json(self, *, allow_empty: bool = False) -> dict[str, Any]:
            origin = self.headers.get("Origin")
            if origin is not None and origin != f"http://{self.headers.get('Host')}":
                raise _RequestError("请求来源无效。", HTTPStatus.FORBIDDEN)
            lengths = self.headers.get_all("Content-Length", [])
            size = lengths[0] if len(lengths) == 1 else "0"
            if (
                self.headers.get("Transfer-Encoding") is not None
                or len(lengths) > 1
                or not size.isascii()
                or not size.isdigit()
            ):
                raise _RequestError("请求体长度无效。")
            size = size.lstrip("0") or "0"
            if len(size) > 5 or int(size) > _MAX_BODY_BYTES:
                raise _RequestError(
                    "请求体不得超过 64 KB。", HTTPStatus.REQUEST_ENTITY_TOO_LARGE
                )
            length = int(size)
            if length == 0 and allow_empty:
                return {}
            try:
                body = self.rfile.read(length)
            except TimeoutError:
                raise _RequestError(
                    "读取请求体超时。", HTTPStatus.REQUEST_TIMEOUT
                ) from None
            try:
                data = json.loads(body.decode("utf-8"))
            except (ValueError, RecursionError):
                raise _RequestError("请求体必须是有效的 UTF-8 JSON。") from None
            if len(body) != length or not isinstance(data, dict):
                raise _RequestError("请求体必须是 JSON 对象。")
            return data

        def _internal_error(self, error: Exception) -> None:
            _LOGGER.error("Web request failed (%s)", type(error).__name__)
            self._send_json(
                {"error": "请求处理失败，请查看本地服务日志。"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

        def do_GET(self) -> None:
            path = self.path.partition("?")[0]
            if path in static:
                content, content_type = static[path]
                self._send(HTTPStatus.OK, content, content_type)
            elif path == "/api/health":
                self._send_json(health)
            elif path == "/api/report":
                try:
                    result = summarize_traces(trace_path).model_dump(mode="json")
                except OSError as error:
                    self._internal_error(error)
                else:
                    self._send_json(result)
            else:
                self._send_json({"error": "未找到资源。"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            path = self.path.partition("?")[0]
            if path not in ("/api/ask", "/api/eval"):
                self._send_json({"error": "未找到资源。"}, HTTPStatus.NOT_FOUND)
                return
            try:
                data = self._read_json(allow_empty=path == "/api/eval")
                if path == "/api/eval":
                    result = run_eval(cases, agent).model_dump(mode="json")
                else:
                    try:
                        request = _AskRequest.model_validate(data)
                    except ValidationError:
                        raise _RequestError(
                            "请输入非空问题。top_k 须为正整数，stream 须为布尔值。"
                        ) from None
                    started = perf_counter()
                    response = agent.ask(
                        request.query, top_k=request.top_k, stream=request.stream
                    )
                    result = response.model_dump(mode="json")
                    result["latency_ms"] = (perf_counter() - started) * 1000
            except _RequestError as error:
                self._send_json({"error": str(error)}, error.status)
            except Exception as error:  # noqa: BLE001 - sanitize errors at the HTTP boundary
                self._internal_error(error)
            else:
                self._send_json(result)

    return ThreadingHTTPServer((host, port), Handler)
