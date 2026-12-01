from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
)

ProviderRole = Literal["primary", "fallback", "mock", "rag_refusal", "mcp_tool"]


class TraceRecord(BaseModel):
    trace_id: str
    timestamp: AwareDatetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    provider_role: ProviderRole
    model: str
    status: Literal["success", "error"]
    fallback_used: bool
    latency_ms: float
    ttft_ms: float | None = None
    prompt_tokens: int
    completion_tokens: int
    error_message: str | None = None
    retrieved_count: int | None = None
    top_score: float | None = None
    refused: bool | None = None
    tool_name: str | None = None
    row_count: int | None = None

    @model_serializer(mode="wrap")
    def serialize_record(self, serialize: SerializerFunctionWrapHandler):
        data = serialize(self)
        for field in (
            "retrieved_count",
            "top_score",
            "refused",
            "tool_name",
            "row_count",
        ):
            if getattr(self, field) is None:
                data.pop(field, None)
        return data

    @field_validator("timestamp")
    @classmethod
    def normalize_timestamp(cls, value: datetime) -> datetime:
        return value.astimezone(timezone.utc)


class JsonlTracer:
    """Append complete JSONL records under a process-wide thread lock."""

    _write_lock = Lock()

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, record: TraceRecord) -> None:
        line = record.model_dump_json() + "\n"
        with (
            self._write_lock,
            self.path.open("a", encoding="utf-8", newline="\n") as log,
        ):
            log.write(line)
