from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from src.polish.providers.base import (
    PolishCompletionRequest,
    PolishProviderConfig,
    PolishTerminationReason,
)
from src.polish.providers.openai_compatible import OpenAICompatiblePolishProvider
from src.polish.providers.openrouter import OpenRouterPolishProvider
from src.polish.stream_completion import (
    HighConfidenceStreamGuard,
    evaluate_completion_confidence,
)


@pytest.mark.parametrize(
    ("source", "output"),
    [
        (
            "现在这个LLM润色机制需要等待五百毫秒，然后主动结束连接并提交文本。",
            "现在这个 LLM 润色机制需要等待 500 毫秒，然后主动结束连接并提交文本。",
        ),
        (
            "什么东西那么复杂？这不提取一下压毛head当中的日期，一比较就出来了吗。",
            "什么东西那么复杂？这不提取一下 YAML Header 当中的日期，一比较就出来了吗？",
        ),
        ("请输出print hello的示例。", "请输出 `print hello` 的示例。"),
        ("这有什么用？", "这有什么用？"),
        ("这是一个完整示例。", "这是一个（完整）示例。"),
    ],
)
def test_completion_confidence_accepts_conservative_polish_edits(
    source: str,
    output: str,
) -> None:
    confidence = evaluate_completion_confidence(source, output)

    assert confidence.eligible is True
    assert confidence.source_coverage >= 0.92
    assert confidence.output_coverage >= 0.82
    assert confidence.head_coverage >= 0.85
    assert confidence.tail_coverage >= 0.85


@pytest.mark.parametrize(
    ("source", "output"),
    [
        ("第一句话已经完成。第二句话也必须返回。", "第一句话已经完成。"),
        ("这是需要完整返回的一段较长原文。", "这是需要完整返回的。"),
        (
            "这是需要完整返回的一段较长原文。",
            "额外说明额外说明额外说明，这是需要完整返回的一段较长原文。",
        ),
        ("开头和结尾都必须保持可靠。", "完全不同的开头和结尾都必须保持可靠。"),
        ("括号必须完整闭合。", "括号（必须完整闭合。"),
        ("引号必须完整闭合。", "引号“必须完整闭合。"),
        ("代码围栏必须完整闭合。", "代码围栏必须完整闭合。" + chr(10) + "```python"),
        ("这有什么用？", "这有什么意义？"),
        ("这有什么用？", "这有什么用"),
    ],
)
def test_completion_confidence_rejects_incomplete_or_unsafe_output(
    source: str,
    output: str,
) -> None:
    assert evaluate_completion_confidence(source, output).eligible is False


def test_guard_only_resets_idle_window_when_text_changes() -> None:
    now = [10.0]
    guard = HighConfidenceStreamGuard(
        "这是完整文本。",
        idle_seconds=0.5,
        clock=lambda: now[0],
    )

    guard.observe_text("这是完整文本。")
    assert guard.remaining_idle_seconds() == pytest.approx(0.5)

    now[0] += 0.4
    guard.observe_text("这是完整文本。")
    assert guard.remaining_idle_seconds() == pytest.approx(0.1)

    guard.observe_text("这是完整文本！")
    assert guard.remaining_idle_seconds() == pytest.approx(0.5)

    now[0] += 0.2
    guard.observe_text("这是不完整的。")
    assert guard.remaining_idle_seconds() is None


class _FakeAsyncClient:
    instances: list["_FakeAsyncClient"] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.closed = False
        self.post_calls: list[dict[str, Any]] = []
        self.__class__.instances.append(self)

    async def post(self, *_args: Any, **kwargs: Any) -> Any:
        self.post_calls.append(kwargs)
        raise AssertionError("high-confidence completion must not use fallback")

    async def aclose(self) -> None:
        self.closed = True


class _Event:
    def __init__(self, data: str) -> None:
        self.data = data


class _SSEContext:
    def __init__(self, event_source: Any) -> None:
        self.event_source = event_source
        self.exited = False

    async def __aenter__(self) -> Any:
        return self.event_source

    async def __aexit__(self, *_args: Any) -> None:
        self.exited = True


class _HangingEventSource:
    response = SimpleNamespace(status_code=200)

    def __init__(self, output: str, *, heartbeat: bool = False) -> None:
        self.output = output
        self.heartbeat = heartbeat

    async def aiter_sse(self):
        payload = {"choices": [{"delta": {"content": self.output}}]}
        yield _Event(json.dumps(payload, ensure_ascii=False))
        if self.heartbeat:
            while True:
                await asyncio.sleep(0.002)
                yield _Event('{"choices":[]}')
        await asyncio.Future()


def test_openai_compatible_completes_hanging_stream_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import src.polish.providers.openai_compatible as compatible_provider
    import src.polish.stream_completion as stream_completion

    source = "这是已经完整返回的润色文本。"
    context = _SSEContext(_HangingEventSource(source, heartbeat=True))
    _FakeAsyncClient.instances = []
    monkeypatch.setattr(stream_completion, "HIGH_CONFIDENCE_IDLE_SECONDS", 0.02)
    monkeypatch.setattr(compatible_provider.httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(
        compatible_provider,
        "aconnect_sse",
        lambda *_args, **_kwargs: context,
    )
    caplog.set_level(logging.DEBUG, logger="capswriter.polish.openai_compatible")

    async def exercise():
        provider = OpenAICompatiblePolishProvider(
            PolishProviderConfig(
                name="openai_compatible",
                api_key="test-key",
                base_url="https://example.test/v1",
                timeout_s=10,
            )
        )
        try:
            return await provider.complete(
                PolishCompletionRequest(
                    model="mimo-v2.5-pro",
                    messages=[{"role": "user", "content": source}],
                    source_text=source,
                )
            )
        finally:
            await provider.close()

    result = asyncio.run(exercise())

    assert result.text == source
    assert result.termination_reason is PolishTerminationReason.HIGH_CONFIDENCE_IDLE
    assert result.usage_is_final is False
    assert context.exited is True
    assert _FakeAsyncClient.instances[0].post_calls == []
    completion_record = next(
        record
        for record in caplog.records
        if getattr(record, "diagnostic_event", None)
        == "polish.stream_high_confidence_idle"
    )
    assert completion_record.levelno == logging.INFO
    assert "response_closed=true" in caplog.text
    assert "usage_is_final=false" in caplog.text


class _HangingOpenRouterStream:
    def __init__(self, output: str) -> None:
        self.output = output
        self.sent = False
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.sent:
            self.sent = True
            return {"choices": [{"delta": {"content": self.output}}]}
        await asyncio.Future()

    async def close(self) -> None:
        self.closed = True


class _HangingChat:
    def __init__(self, stream: _HangingOpenRouterStream) -> None:
        self.stream = stream
        self.calls: list[dict[str, Any]] = []

    async def send_async(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not kwargs["stream"]:
            raise AssertionError("high-confidence completion must not use fallback")
        return self.stream


class _FakeOpenRouter:
    instances: list["_FakeOpenRouter"] = []
    pending_stream: _HangingOpenRouterStream

    def __init__(self, **kwargs: Any) -> None:
        self.options = kwargs
        self.chat = _HangingChat(self.pending_stream)
        self.__class__.instances.append(self)


def test_openrouter_completes_hanging_stream_closes_response_and_skips_fallback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import src.polish.providers.openrouter as openrouter_provider
    import src.polish.stream_completion as stream_completion

    source = "这是已经完整返回的润色文本。"
    stream = _HangingOpenRouterStream(source)
    _FakeOpenRouter.instances = []
    _FakeOpenRouter.pending_stream = stream
    _FakeAsyncClient.instances = []
    monkeypatch.setattr(stream_completion, "HIGH_CONFIDENCE_IDLE_SECONDS", 0.02)
    monkeypatch.setattr(openrouter_provider, "OpenRouter", _FakeOpenRouter)
    monkeypatch.setattr(openrouter_provider.httpx, "AsyncClient", _FakeAsyncClient)
    caplog.set_level(logging.DEBUG, logger="capswriter.polish.openrouter")

    async def exercise():
        provider = OpenRouterPolishProvider(
            PolishProviderConfig(
                name="openrouter",
                api_key="test-key",
                base_url="https://openrouter.example/v1",
                timeout_s=10,
            )
        )
        try:
            return await provider.complete(
                PolishCompletionRequest(
                    model="xiaomi/mimo-v2.5-pro",
                    messages=[{"role": "user", "content": source}],
                    source_text=source,
                )
            )
        finally:
            await provider.close()

    result = asyncio.run(exercise())

    assert result.text == source
    assert result.termination_reason is PolishTerminationReason.HIGH_CONFIDENCE_IDLE
    assert result.usage_is_final is False
    assert stream.closed is True
    assert [call["stream"] for call in _FakeOpenRouter.instances[0].chat.calls] == [
        True
    ]
    completion_record = next(
        record
        for record in caplog.records
        if getattr(record, "diagnostic_event", None)
        == "polish.stream_high_confidence_idle"
    )
    assert completion_record.levelno == logging.INFO
    assert "response_closed=true" in caplog.text


def test_incomplete_stream_waits_past_idle_window_before_arming_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.polish.providers.openai_compatible as compatible_provider
    import src.polish.stream_completion as stream_completion

    source = "第一句话已经完成。第二句话也必须完整返回。"

    class _DelayedEventSource:
        response = SimpleNamespace(status_code=200)

        async def aiter_sse(self):
            yield _Event('{"choices":[{"delta":{"content":"第一句话已经完成。"}}]}')
            await asyncio.sleep(0.04)
            yield _Event(
                '{"choices":[{"delta":{"content":"第二句话也必须完整返回。"}}]}'
            )
            await asyncio.Future()

    context = _SSEContext(_DelayedEventSource())
    monkeypatch.setattr(stream_completion, "HIGH_CONFIDENCE_IDLE_SECONDS", 0.02)
    monkeypatch.setattr(compatible_provider.httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(
        compatible_provider,
        "aconnect_sse",
        lambda *_args, **_kwargs: context,
    )

    async def exercise():
        provider = OpenAICompatiblePolishProvider(
            PolishProviderConfig(
                name="openai_compatible",
                api_key="test-key",
                base_url="https://example.test/v1",
                timeout_s=10,
            )
        )
        try:
            return await provider.complete(
                PolishCompletionRequest(
                    model="mimo-v2.5-pro",
                    messages=[{"role": "user", "content": source}],
                    source_text=source,
                )
            )
        finally:
            await provider.close()

    result = asyncio.run(exercise())

    assert result.text == "第一句话已经完成。第二句话也必须完整返回。"
    assert result.termination_reason is PolishTerminationReason.HIGH_CONFIDENCE_IDLE


def test_external_cancellation_is_not_converted_to_completion_or_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.polish.providers.openai_compatible as compatible_provider

    started = asyncio.Event()

    class _NeverEndingEventSource:
        response = SimpleNamespace(status_code=200)

        async def aiter_sse(self):
            started.set()
            await asyncio.Future()
            yield _Event("unreachable")

    context = _SSEContext(_NeverEndingEventSource())
    _FakeAsyncClient.instances = []
    monkeypatch.setattr(compatible_provider.httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(
        compatible_provider,
        "aconnect_sse",
        lambda *_args, **_kwargs: context,
    )

    async def exercise() -> None:
        provider = OpenAICompatiblePolishProvider(
            PolishProviderConfig(
                name="openai_compatible",
                api_key="test-key",
                base_url="https://example.test/v1",
                timeout_s=10,
            )
        )
        task = asyncio.create_task(
            provider.complete(
                PolishCompletionRequest(
                    model="mimo-v2.5-pro",
                    messages=[{"role": "user", "content": "原文"}],
                    source_text="原文",
                )
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await provider.close()

    asyncio.run(exercise())

    assert context.exited is True
    assert _FakeAsyncClient.instances[0].post_calls == []
