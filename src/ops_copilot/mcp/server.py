import json
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass
from time import perf_counter
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
)

from ops_copilot.config import get_settings
from ops_copilot.mcp.ticket_store import ReadOnlyTicketStore
from ops_copilot.observability.tracer import JsonlTracer, TraceRecord

_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_Service = Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]+$")]
_IncidentId = Annotated[str, StringConstraints(pattern=r"^INC-[0-9]{4}-[0-9]{3,}$")]
_ToolData = list[dict] | dict | None


class _ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _ListIncidents(_ToolArguments):
    service: _Service | None = None
    status: Literal["open", "mitigated", "resolved"] | None = None
    limit: int = Field(default=5, ge=1, le=20)


class _GetIncidentDetail(_ToolArguments):
    incident_id: _IncidentId


class _GetServiceOwner(_ToolArguments):
    service: _Service


@dataclass(frozen=True)
class _Tool:
    description: str
    arguments: type[_ToolArguments]
    run: Callable[..., _ToolData]


class UnknownToolError(ValueError):
    """The requested MCP tool is not exposed by this server."""


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _error_response(request_id: str | int | None, code: int, message: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _tool_content(text: str, *, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


class OpsMCPServer:
    def __init__(
        self, store: ReadOnlyTicketStore, tracer: JsonlTracer | None = None
    ) -> None:
        self._store = store
        self._tracer = (
            tracer if tracer is not None else JsonlTracer(get_settings().trace_log_path)
        )
        self._tools = {
            "list_incidents": _Tool(
                "按服务或状态列出最近的工单。",
                _ListIncidents,
                store.list_incidents,
            ),
            "get_incident_detail": _Tool(
                "按工单号查询故障信号、摘要及处置记录。",
                _GetIncidentDetail,
                store.get_incident_detail,
            ),
            "get_service_owner": _Tool(
                "按服务名查询负责人和当班联系渠道。",
                _GetServiceOwner,
                store.get_service_owner,
            ),
        }

    def known_services(self) -> list[str]:
        return self._store.known_services()

    def list_tools(self) -> list[dict]:
        return [
            {
                "name": name,
                "description": tool.description,
                "inputSchema": tool.arguments.model_json_schema(),
                "annotations": {"readOnlyHint": True, "openWorldHint": False},
            }
            for name, tool in self._tools.items()
        ]

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict:
        started = perf_counter()
        tool = self._tools.get(name)
        if tool is None:
            self._trace(name, started, error="未知工具")
            raise UnknownToolError(f"未知工具：{name}")
        try:
            validated = tool.arguments.model_validate(
                {} if arguments is None else arguments
            )
            result = tool.run(**validated.model_dump())
        except ValidationError:
            self._trace(name, started, error="工具参数校验失败")
            raise
        except sqlite3.Error as error:
            self._trace(name, started, error=f"工单查询失败（{type(error).__name__}）")
            raise

        row_count = len(result) if isinstance(result, list) else int(result is not None)
        trace = self._trace(name, started, row_count=row_count)
        return {
            "result": result,
            "row_count": row_count,
            "latency_ms": trace.latency_ms,
            "trace_id": trace.trace_id,
        }

    def _trace(
        self, name: str, started: float, *, row_count: int = 0, error: str | None = None
    ) -> TraceRecord:
        record = TraceRecord(
            trace_id=str(uuid4()),
            provider_role="mcp_tool",
            model="sqlite-ticket-store",
            status="error" if error is not None else "success",
            fallback_used=False,
            latency_ms=(perf_counter() - started) * 1000,
            prompt_tokens=0,
            completion_tokens=0,
            error_message=error,
            tool_name=name,
            row_count=row_count,
        )
        self._tracer.write(record)
        return record

    def handle_jsonrpc(self, request: dict[str, Any]) -> dict | None:
        if (
            not isinstance(request, dict)
            or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)
        ):
            return _error_response(None, -32600, "Invalid Request")
        if "id" not in request:
            # MCP notifications, including notifications/initialized, have no response.
            return None
        request_id = request["id"]
        if type(request_id) not in (str, int):
            return _error_response(None, -32600, "Invalid Request ID")
        params = request.get("params", {})
        if not isinstance(params, dict):
            return _error_response(request_id, -32602, "params 必须是对象")
        try:
            result = self._dispatch(request["method"], params)
        except _RpcError as error:
            return _error_response(request_id, error.code, str(error))
        except (sqlite3.Error, OSError):
            return _error_response(request_id, -32603, "工单服务内部错误")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict:
        if method == "initialize":
            version = params.get("protocolVersion", _PROTOCOL_VERSIONS[0])
            if not isinstance(version, str):
                raise _RpcError(-32602, "protocolVersion 必须是字符串")
            return {
                "protocolVersion": version
                if version in _PROTOCOL_VERSIONS
                else _PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "enterprise-ops-copilot", "version": "0.1.0"},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            if params.get("cursor") is not None:
                raise _RpcError(-32602, "工具列表没有后续页")
            return {"tools": self.list_tools()}
        if method == "tools/call":
            return self._call_jsonrpc_tool(params)
        raise _RpcError(-32601, "Method not found")

    def _call_jsonrpc_tool(self, params: dict[str, Any]) -> dict:
        name = params.get("name")
        if not isinstance(name, str):
            raise _RpcError(-32602, "工具名称必须是字符串")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            self._trace(name, perf_counter(), error="工具参数必须是对象")
            raise _RpcError(-32602, "arguments 必须是对象")
        try:
            result = self.call_tool(name, arguments)
        except UnknownToolError as error:
            raise _RpcError(-32602, str(error)) from None
        except ValidationError as error:
            details = error.errors(include_url=False, include_input=False)
            summary = "，".join(
                f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in details
            )
            return _tool_content(f"工具参数校验失败：{summary}", is_error=True)
        return _tool_content(json.dumps(result["result"], ensure_ascii=False))

    def serve_stdio(self) -> None:
        for line in sys.stdin.buffer:
            try:
                request = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                response = _error_response(None, -32700, "Parse error")
            else:
                response = self.handle_jsonrpc(request)
            if response is not None:
                sys.stdout.buffer.write(
                    (json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8")
                )
                sys.stdout.buffer.flush()
