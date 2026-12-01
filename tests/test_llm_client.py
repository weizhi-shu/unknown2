from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import UUID

import pytest
from openai import APIStatusError
from pydantic import SecretStr

from ops_copilot.config import Settings
from ops_copilot.llm import client as llm
from ops_copilot.llm.client import LLMCallError, LLMResponse, UnifiedLLMClient
from ops_copilot.observability.tracer import TraceRecord

MESSAGES = [{"role": "user", "content": "如何排查网关 504？"}]


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        llm_mock_mode=False,
        primary_base_url="https://primary.example.invalid/v1",
        primary_api_key="test-primary",
        primary_model="primary-model",
        primary_timeout_s=3,
        fallback_base_url="https://fallback.example.invalid/v1",
        fallback_api_key="test-fallback",
        fallback_model="fallback-model",
        fallback_timeout_s=5,
        trace_log_path=tmp_path / "logs" / "traces.jsonl",
    )


def _usage(prompt_tokens, completion_tokens):
    return SimpleNamespace(
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens
    )


def _completion(content, usage, model=None):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=usage,
        model=model,
    )


def _chunk(text, usage=None):
    choices = (
        []
        if usage is not None
        else [SimpleNamespace(delta=SimpleNamespace(content=text))]
    )
    return SimpleNamespace(choices=choices, usage=usage)


def _read_traces(settings):
    return [
        TraceRecord.model_validate_json(line)
        for line in settings.trace_log_path.read_text(encoding="utf-8").splitlines()
    ]


def _assert_success_trace(settings, response):
    [record] = _read_traces(settings)
    assert record.status == "success"
    assert record.error_message is None
    assert UUID(record.trace_id).version == 4
    assert record.timestamp.utcoffset() == timedelta(0)
    assert record.model_dump(exclude={"status", "timestamp", "error_message"}) == (
        response.model_dump(exclude={"content"})
    )


@pytest.mark.parametrize("stream", [False, True], ids=["non_streaming", "streaming"])
def test_mock_returns_response_and_writes_trace(tmp_path, monkeypatch, stream):
    monkeypatch.setenv("LLM_MOCK_MODE", "true")
    sdk = Mock()
    monkeypatch.setattr(llm, "OpenAI", sdk)
    settings = Settings(
        _env_file=None, trace_log_path=tmp_path / "nested" / "trace.jsonl"
    )

    response = UnifiedLLMClient(settings).chat(MESSAGES, stream=stream)

    sdk.assert_not_called()
    assert isinstance(response, LLMResponse)
    assert response.content.startswith("【离线运维示例】")
    assert response.model == "ops-copilot-mock"
    assert response.provider_role == "mock"
    assert response.fallback_used is False
    assert response.latency_ms > 0
    assert response.ttft_ms == (6.0 if stream else None)
    assert response.prompt_tokens > 0
    assert response.completion_tokens > 0
    _assert_success_trace(settings, response)


def test_primary_response_reports_provider_usage(settings):
    primary, fallback = Mock(), Mock()
    primary.chat.completions.create.return_value = _completion(
        "检查上游耗时。", _usage(12, 7), model="primary-served"
    )
    client = UnifiedLLMClient(
        settings, primary_client=primary, fallback_client=fallback
    )

    response = client.chat(MESSAGES, temperature=0.4)

    primary.chat.completions.create.assert_called_once_with(
        model="primary-model", messages=MESSAGES, temperature=0.4, stream=False
    )
    fallback.chat.completions.create.assert_not_called()
    assert response.content == "检查上游耗时。"
    assert response.model == "primary-served"
    assert response.provider_role == "primary"
    assert response.fallback_used is False
    assert response.ttft_ms is None
    assert (response.prompt_tokens, response.completion_tokens) == (12, 7)
    _assert_success_trace(settings, response)


def test_primary_timeout_switches_to_fallback(settings, monkeypatch):
    primary, fallback = Mock(), Mock()
    primary.chat.completions.create.side_effect = TimeoutError("provider timed out")
    fallback.chat.completions.create.return_value = _completion(
        "备用响应", _usage(15, 5)
    )
    sdk = Mock(side_effect=[primary, fallback])
    monkeypatch.setattr(llm, "OpenAI", sdk)

    response = UnifiedLLMClient(settings).chat(MESSAGES)

    assert sdk.call_args_list == [
        call(
            base_url=settings.primary_base_url,
            api_key="test-primary",
            timeout=3,
            max_retries=0,
        ),
        call(
            base_url=settings.fallback_base_url,
            api_key="test-fallback",
            timeout=5,
            max_retries=0,
        ),
    ]
    primary.chat.completions.create.assert_called_once_with(
        model="primary-model", messages=MESSAGES, temperature=0.2, stream=False
    )
    fallback.chat.completions.create.assert_called_once_with(
        model="fallback-model", messages=MESSAGES, temperature=0.2, stream=False
    )
    assert response.content == "备用响应"
    assert response.model == "fallback-model"
    assert response.provider_role == "fallback"
    assert response.fallback_used is True
    assert (response.prompt_tokens, response.completion_tokens) == (15, 5)
    _assert_success_trace(settings, response)


def test_stream_joins_chunks_and_uses_first_text_timestamp(settings, monkeypatch):
    times = iter([10, 10.125, 10.25])
    monkeypatch.setattr(llm, "perf_counter", lambda: next(times))
    primary = Mock()
    primary.chat.completions.create.return_value = iter(
        [
            _chunk(None),
            _chunk(""),
            _chunk("检查"),
            _chunk("日志"),
            _chunk(None, _usage(11, 3)),
        ]
    )

    response = UnifiedLLMClient(settings, primary_client=primary).chat(
        MESSAGES, stream=True
    )

    primary.chat.completions.create.assert_called_once_with(
        model="primary-model",
        messages=MESSAGES,
        temperature=0.2,
        stream=True,
        stream_options={"include_usage": True},
    )
    assert response.content == "检查日志"
    assert response.ttft_ms == 125
    assert response.latency_ms == 250
    assert (response.prompt_tokens, response.completion_tokens) == (11, 3)
    _assert_success_trace(settings, response)


def test_stream_failure_discards_partial_text_and_closes_stream(settings, monkeypatch):
    times = iter([10, 10.125, 10.25, 10.5])
    monkeypatch.setattr(llm, "perf_counter", lambda: next(times))
    primary, fallback = Mock(), Mock()
    chunks = Mock()

    def broken_stream():
        yield _chunk("主端点的部分文本")
        raise ConnectionError("stream disconnected")

    chunks.__iter__ = Mock(return_value=broken_stream())
    primary.chat.completions.create.return_value = chunks
    fallback.chat.completions.create.return_value = iter(
        [_chunk("完整备用回复"), _chunk(None, _usage(10, 4))]
    )
    client = UnifiedLLMClient(
        settings, primary_client=primary, fallback_client=fallback
    )

    response = client.chat(MESSAGES, stream=True)

    chunks.close.assert_called_once_with()
    assert response.content == "完整备用回复"
    assert response.ttft_ms == 250
    assert response.latency_ms == 500
    assert response.fallback_used is True
    assert (response.prompt_tokens, response.completion_tokens) == (10, 4)
    _assert_success_trace(settings, response)


def test_stream_without_text_or_usage_records_null_ttft_and_zero_tokens(settings):
    primary = Mock()
    primary.chat.completions.create.return_value = iter([_chunk(None)])

    response = UnifiedLLMClient(settings, primary_client=primary).chat(
        MESSAGES, stream=True
    )

    assert response.content == ""
    assert response.ttft_ms is None
    assert (response.prompt_tokens, response.completion_tokens) == (0, 0)
    _assert_success_trace(settings, response)


def test_both_routes_fail_and_write_one_sanitized_error_trace(settings):
    primary, fallback = Mock(), Mock()
    primary.chat.completions.create.side_effect = ConnectionError(
        "sensitive-primary-data"
    )
    fallback.chat.completions.create.side_effect = APIStatusError(
        "sensitive-fallback-data",
        response=Mock(status_code=503, request=Mock(), headers={}),
        body={"key": "sensitive-fallback-data"},
    )
    client = UnifiedLLMClient(
        settings, primary_client=primary, fallback_client=fallback
    )

    with pytest.raises(
        LLMCallError, match=r"primary: ConnectionError.*fallback: .*HTTP 503"
    ) as error:
        client.chat(MESSAGES)

    [record] = _read_traces(settings)
    assert record.status == "error"
    assert record.provider_role == "fallback"
    assert record.model == "fallback-model"
    assert record.fallback_used is True
    assert record.latency_ms >= 0
    assert record.ttft_ms is None
    assert (record.prompt_tokens, record.completion_tokens) == (0, 0)
    assert record.trace_id in str(error.value)
    assert record.error_message == str(error.value)
    assert "sensitive-" not in settings.trace_log_path.read_text(encoding="utf-8")


def test_primary_failure_without_fallback_records_primary_error(settings):
    settings.fallback_api_key = SecretStr("")
    primary = Mock()
    primary.chat.completions.create.side_effect = TimeoutError()

    with pytest.raises(LLMCallError, match="primary: TimeoutError"):
        UnifiedLLMClient(settings, primary_client=primary).chat(MESSAGES)

    [record] = _read_traces(settings)
    assert record.status == "error"
    assert record.provider_role == "primary"
    assert record.fallback_used is False


def test_tracing_appends_complete_records_across_threads(settings):
    settings.llm_mock_mode = True
    clients = [UnifiedLLMClient(settings), UnifiedLLMClient(settings)]

    with ThreadPoolExecutor(max_workers=4) as executor:
        responses = list(
            executor.map(lambda client: client.chat(MESSAGES), clients * 12)
        )

    records = _read_traces(settings)
    assert len(records) == len(responses) == 24
    assert {record.trace_id for record in records} == {
        response.trace_id for response in responses
    }
    assert all(record.status == "success" for record in records)
