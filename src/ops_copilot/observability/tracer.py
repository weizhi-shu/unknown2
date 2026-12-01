from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, field_validator

ProviderRole = Literal["primary", "fallback", "mock"]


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
