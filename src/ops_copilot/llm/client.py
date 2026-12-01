from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property
from time import perf_counter
from typing import Literal
from uuid import uuid4

from openai import APIStatusError, OpenAI
from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel, SecretStr

from ops_copilot.config import Settings, get_settings
from ops_copilot.observability.tracer import JsonlTracer, ProviderRole, TraceRecord


class LLMResponse(BaseModel):
    content: str
    model: str
    provider_role: ProviderRole
    fallback_used: bool
    latency_ms: float
    ttft_ms: float | None
    prompt_tokens: int
    completion_tokens: int
    trace_id: str


class LLMCallError(RuntimeError):
    """The configured model routes did not produce a response."""


class _EndpointConfigurationError(ValueError):
    pass


@dataclass
class _Endpoint:
    role: Literal["primary", "fallback"]
    base_url: str
    api_key: SecretStr
    model: str
    timeout_s: float
    injected_client: OpenAI | None

    @property
    def configured(self) -> bool:
        return bool(
            self.model
            and (self.injected_client is not None or (self.base_url and self.api_key))
        )

    @cached_property
    def client(self) -> OpenAI:
        if not self.configured:
            prefix = self.role.upper()
            raise _EndpointConfigurationError(
                f"configure {prefix}_BASE_URL, {prefix}_API_KEY and {prefix}_MODEL"
            )
        if self.injected_client is not None:
            return self.injected_client
        return OpenAI(
            base_url=self.base_url,
            api_key=self.api_key.get_secret_value(),
            timeout=self.timeout_s,
            max_retries=0,
        )


def _describe_failure(error: Exception) -> str:
    # Provider error bodies and transport messages can contain request data.
    if isinstance(error, _EndpointConfigurationError):
        return str(error)
    if isinstance(error, APIStatusError):
        return f"{type(error).__name__} (HTTP {error.status_code})"
    return type(error).__name__


class UnifiedLLMClient:
    """Return one complete chat response and write one trace per request."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        primary_client: OpenAI | None = None,
        fallback_client: OpenAI | None = None,
    ) -> None:
        settings = settings if settings is not None else get_settings()
        self._mock_mode = settings.llm_mock_mode
        self._tracer = JsonlTracer(settings.trace_log_path)
        self._primary = _Endpoint(
            "primary",
            settings.primary_base_url,
            settings.primary_api_key,
            settings.primary_model,
            settings.primary_timeout_s,
            primary_client,
        )
        self._fallback = _Endpoint(
            "fallback",
            settings.fallback_base_url,
            settings.fallback_api_key,
            settings.fallback_model,
            settings.fallback_timeout_s,
            fallback_client,
        )

    def chat(
        self,
        messages: Sequence[ChatCompletionMessageParam],
        temperature: float = 0.2,
        stream: bool = False,
    ) -> LLMResponse:
        trace_id = str(uuid4())
        started = perf_counter()

        if self._mock_mode:
            response = self._mock_response(messages, stream, trace_id)
        else:
            endpoints = (
                (self._primary, self._fallback)
                if self._fallback.configured
                else (self._primary,)
            )
            failures = []
            for endpoint in endpoints:
                try:
                    response = self._request(
                        endpoint, messages, temperature, stream, trace_id, started
                    )
                    break
                # Injected clients can raise transport exceptions outside the SDK hierarchy.
                except Exception as error:  # noqa: BLE001
                    failures.append(f"{endpoint.role}: {_describe_failure(error)}")
            else:
                error_message = f"LLM request {trace_id} failed ({'; '.join(failures)})"
                self._tracer.write(
                    TraceRecord(
                        trace_id=trace_id,
                        provider_role=endpoint.role,
                        model=endpoint.model,
                        status="error",
                        fallback_used=endpoint.role == "fallback",
                        latency_ms=(perf_counter() - started) * 1000,
                        prompt_tokens=0,
                        completion_tokens=0,
                        error_message=error_message,
                    )
                )
                raise LLMCallError(error_message)

        self._tracer.write(
            TraceRecord(status="success", **response.model_dump(exclude={"content"}))
        )
        return response

    @staticmethod
    def _request(
        endpoint: _Endpoint,
        messages: Sequence[ChatCompletionMessageParam],
        temperature: float,
        stream: bool,
        trace_id: str,
        started: float,
    ) -> LLMResponse:
        create = endpoint.client.chat.completions.create
        ttft_ms = None
        model = endpoint.model
        if stream:
            chunks = create(
                model=model,
                messages=messages,
                temperature=temperature,
                stream=True,
                stream_options={"include_usage": True},
            )
            parts: list[str] = []
            usage = None
            try:
                for chunk in chunks:
                    model = getattr(chunk, "model", None) or model
                    if chunk.choices:
                        delta = chunk.choices[0].delta
                        text = delta.content if delta is not None else None
                        if text:
                            if ttft_ms is None:
                                ttft_ms = (perf_counter() - started) * 1000
                            parts.append(text)
                    chunk_usage = getattr(chunk, "usage", None)
                    if chunk_usage is not None:
                        usage = chunk_usage
            finally:
                close = getattr(chunks, "close", None)
                if close is not None:
                    close()
            content = "".join(parts)
        else:
            completion = create(
                model=model, messages=messages, temperature=temperature, stream=False
            )
            content = completion.choices[0].message.content or ""
            model = getattr(completion, "model", None) or model
            usage = getattr(completion, "usage", None)

        return LLMResponse(
            content=content,
            model=model,
            provider_role=endpoint.role,
            fallback_used=endpoint.role == "fallback",
            latency_ms=(perf_counter() - started) * 1000,
            ttft_ms=ttft_ms,
            prompt_tokens=usage.prompt_tokens if usage is not None else 0,
            completion_tokens=usage.completion_tokens if usage is not None else 0,
            trace_id=trace_id,
        )

    @staticmethod
    def _mock_response(
        messages: Sequence[ChatCompletionMessageParam], stream: bool, trace_id: str
    ) -> LLMResponse:
        content = (
            "【离线运维示例】\n"
            "1. 确认告警的时间窗口、受影响服务和最近一次发布。\n"
            "2. 对齐事件、实例指标和错误日志，定位最早的异常。\n"
            "3. 记录恢复条件和复核负责人。"
        )
        return LLMResponse(
            content=content,
            model="ops-copilot-mock",
            provider_role="mock",
            fallback_used=False,
            latency_ms=24.0,
            ttft_ms=6.0 if stream else None,
            prompt_tokens=sum(
                3 + (len(str(message.get("content") or "")) + 3) // 4
                for message in messages
            ),
            completion_tokens=(len(content) + 1) // 2,
            trace_id=trace_id,
        )
