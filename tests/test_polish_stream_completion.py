from __future__ import annotations

import asyncio
from typing import Any

import pytest

from src.polish.providers.base import (
    PolishCompletionRequest,
    PolishProviderConfig,
    PolishTerminationReason,
)
from src.polish.providers.litellm_provider import LiteLLMPolishProvider
from src.polish.stream_completion import (
    HighConfidenceStreamGuard,
    evaluate_completion_confidence,
)


def test_completion_confidence_accepts_conservative_polish_edits() -> None:
    confidence = evaluate_completion_confidence(
        "这是一个需要润色的语音识别结果它应该补上标点",
        "这是一个需要润色的语音识别结果，它应该补上标点。",
    )

    assert confidence.eligible is True
    assert confidence.source_coverage >= 0.92
    assert confidence.tail_coverage >= 0.85


@pytest.mark.parametrize(
    ("source", "output"),
    [
        ("这是一个尚未输出完整的语音识别结果", "这是一个尚未输出"),
        ("这是一个结构完整的语音识别结果", "这是一个结构完整的（语音识别结果。"),
        ("这是一个结构完整的语音识别结果", "这是完全无关的另一段回答。"),
    ],
)
def test_completion_confidence_rejects_incomplete_or_unsafe_output(
    source: str,
    output: str,
) -> None:
    assert evaluate_completion_confidence(source, output).eligible is False


def test_guard_only_resets_idle_window_when_text_changes() -> None:
    current = 0.0

    def clock() -> float:
        return current

    guard = HighConfidenceStreamGuard(
        "这是一个结构完整的语音识别结果",
        idle_seconds=0.5,
        clock=clock,
    )
    guard.observe_text("这是一个结构完整的语音识别结果。")
    current = 0.3
    guard.observe_text("这是一个结构完整的语音识别结果。")

    assert guard.remaining_idle_seconds() == pytest.approx(0.2)


class _HangingStream:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = iter(chunks)
        self._closed = asyncio.Event()
        self.close_calls = 0

    def __aiter__(self) -> _HangingStream:
        return self

    async def __anext__(self) -> Any:
        try:
            return next(self._chunks)
        except StopIteration:
            await self._closed.wait()
            raise StopAsyncIteration

    async def aclose(self) -> None:
        self.close_calls += 1
        self._closed.set()


def _provider() -> LiteLLMPolishProvider:
    return LiteLLMPolishProvider(
        PolishProviderConfig(
            name="openai",
            api_key="test-key",
            base_url="https://example.test/v1",
            timeout_s=10,
        )
    )


def test_litellm_completes_hanging_stream_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.polish.providers.litellm_provider as litellm_provider
    import src.polish.stream_completion as stream_completion

    source = "这是一个结构完整而且应当很快完成的语音识别结果"
    stream = _HangingStream([{"choices": [{"delta": {"content": source + "。"}}]}])
    calls: list[dict[str, Any]] = []

    async def fake_acompletion(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if not kwargs["stream"]:
            raise AssertionError("high-confidence completion must not fall back")
        return stream

    monkeypatch.setattr(stream_completion, "HIGH_CONFIDENCE_IDLE_SECONDS", 0.01)
    monkeypatch.setattr(litellm_provider, "acompletion", fake_acompletion)
    result = asyncio.run(
        _provider().complete(
            PolishCompletionRequest(
                model="openai/test-model",
                messages=[{"role": "user", "content": source}],
                source_text=source,
            )
        )
    )

    assert result.text == source + "。"
    assert result.termination_reason is PolishTerminationReason.HIGH_CONFIDENCE_IDLE
    assert result.usage_is_final is False
    assert stream.close_calls == 1
    assert len(calls) == 1


def test_incomplete_stream_waits_for_more_text_before_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.polish.providers.litellm_provider as litellm_provider
    import src.polish.stream_completion as stream_completion

    source = "这是一个结构完整而且应当等待完整输出的语音识别结果"
    stream = _HangingStream(
        [
            {"choices": [{"delta": {"content": "这是一个结构完整"}}]},
            {
                "choices": [
                    {"delta": {"content": "而且应当等待完整输出的语音识别结果。"}}
                ]
            },
        ]
    )

    async def fake_acompletion(**kwargs: Any) -> Any:
        return stream

    monkeypatch.setattr(stream_completion, "HIGH_CONFIDENCE_IDLE_SECONDS", 0.01)
    monkeypatch.setattr(litellm_provider, "acompletion", fake_acompletion)
    result = asyncio.run(
        _provider().complete(
            PolishCompletionRequest(
                model="openai/test-model",
                messages=[{"role": "user", "content": source}],
                source_text=source,
            )
        )
    )

    assert result.text == source + "。"
    assert result.termination_reason is PolishTerminationReason.HIGH_CONFIDENCE_IDLE


def test_external_cancellation_is_not_converted_to_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.polish.providers.litellm_provider as litellm_provider

    stream = _HangingStream([])
    calls: list[dict[str, Any]] = []

    async def fake_acompletion(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return stream

    monkeypatch.setattr(litellm_provider, "acompletion", fake_acompletion)

    async def exercise() -> None:
        task = asyncio.create_task(
            _provider().complete(
                PolishCompletionRequest(
                    model="openai/test-model",
                    messages=[{"role": "user", "content": "原文"}],
                )
            )
        )
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    assert [call["stream"] for call in calls] == [True]
