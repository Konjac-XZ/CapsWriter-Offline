from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from src.polish import foreground

from src.polish.providers.base import (
    PolishCompletionRequest,
    PolishProviderConfig,
    PolishTerminationReason,
)
from src.polish.model_profiles import apply_model_request_profile
from src.polish.providers.litellm_provider import LiteLLMPolishProvider


class _AsyncStream:
    def __init__(
        self, chunks: list[Any], *, error: BaseException | None = None
    ) -> None:
        self._chunks = iter(chunks)
        self._error = error
        self.closed = False

    def __aiter__(self) -> _AsyncStream:
        return self

    async def __anext__(self) -> Any:
        if self._error is not None:
            error = self._error
            self._error = None
            raise error
        try:
            return next(self._chunks)
        except StopIteration as exc:
            raise StopAsyncIteration from exc

    async def aclose(self) -> None:
        self.closed = True


def _config(**changes: Any) -> PolishProviderConfig:
    values: dict[str, Any] = {
        "name": "openai",
        "api_key": "test-key",
        "base_url": "https://example.test/v1",
        "timeout_s": 12.5,
        "options": {},
    }
    values.update(changes)
    return PolishProviderConfig(**values)


_GATEWAY_MODELS = (
    "openai/mimo-v2.5",
    "openai/mimo-v2.5-pro",
    "openai/mimo-v2.6-flash",
    "openai/mimo-v2.6-pro",
    "openai/deepseek-flash",
    "openai/doubao-seed-2-0-lite-260428",
)
_QWEN_MODELS = ("openai/qwen3.6-flash", "openai/qwen3.8-flash")
_PROFILE_OPTIONS = {
    "model_profiles": {
        **{
            model: {
                "thinking_location": "extra_body",
                "foreground": {
                    "reasoning_effort": None,
                    "extra_body": {"thinking": {"type": "disabled"}},
                },
            }
            for model in _GATEWAY_MODELS
        },
        **{
            model: {
                "thinking_location": "omit",
                "foreground": {
                    "reasoning_effort": None,
                    "extra_body": {"enable_thinking": False},
                },
                "reflection": {
                    "reasoning_effort": None,
                    "thinking": None,
                    "extra_body": {"enable_thinking": True},
                },
            }
            for model in _QWEN_MODELS
        },
    }
}


def _patch_context_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    import src.infra.user_lexicon as user_lexicon
    from src.polish import request_context

    monkeypatch.setattr(request_context, "_qwen_asr_textbox_enabled", lambda: False)
    monkeypatch.setattr(
        request_context, "get_recent_vision_context_summary", lambda: None
    )
    monkeypatch.setattr(request_context, "get_finalized_history", lambda: [])
    monkeypatch.setattr(request_context, "get_asr_finalized_history", lambda: [])
    monkeypatch.setattr(user_lexicon, "get_lexicon_user_message", lambda: None)


def test_polish_context_uses_litellm_native_model_and_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.polish import request_context

    _patch_context_dependencies(monkeypatch)
    monkeypatch.setattr(
        request_context,
        "_cfg",
        lambda: {
            "enabled": True,
            "model": "openrouter/deepseek/deepseek-v3.2",
            "litellm": {
                "api_base": "https://openrouter.example/api/v1",
                "request_options": {
                    "provider": {"only": ["friendli"]},
                    "extra_headers": {"X-Title": "CapsWriter-Offline"},
                },
            },
            "textbox_context": {"enabled": False},
        },
    )
    monkeypatch.setattr(
        foreground,
        "_get_env",
        lambda name, default=None: {
            "LLM_POLISH_API_KEY": "workload-key",
        }.get(name, default),
    )

    context = request_context._prepare_polish_request_context()

    assert context.provider_name == "openrouter"
    assert context.model == "openrouter/deepseek/deepseek-v3.2"
    assert context.base_url == "https://openrouter.example/api/v1"
    assert context.api_key == "workload-key"
    assert context.provider_options["request_options"] == {
        "provider": {"only": ["friendli"]},
        "extra_headers": {"X-Title": "CapsWriter-Offline"},
    }


def test_polish_context_allows_litellm_to_resolve_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.polish import request_context

    _patch_context_dependencies(monkeypatch)
    monkeypatch.setattr(
        request_context,
        "_cfg",
        lambda: {
            "enabled": True,
            "model": "anthropic/claude-sonnet-4-5",
            "textbox_context": {"enabled": False},
        },
    )
    monkeypatch.setattr(foreground, "_get_env", lambda _name, default=None: default)

    context = request_context._prepare_polish_request_context()

    assert context.provider_name == "anthropic"
    assert context.api_key is None
    assert context.base_url is None


@pytest.mark.parametrize(
    "model",
    ["openai/mimo-v2.5", "openai/doubao-seed-2-0-lite-260428"],
)
def test_litellm_nonstream_forwards_unified_request_options(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
) -> None:
    import src.polish.providers.litellm_provider as litellm_provider

    calls: list[dict[str, Any]] = []

    async def fake_acompletion(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {
            "choices": [{"message": {"content": '{"results":[]}'}}],
            "usage": {
                "prompt_tokens": 900,
                "completion_tokens": 3,
                "prompt_tokens_details": {"cached_tokens": 896},
            },
        }

    monkeypatch.setattr(litellm_provider, "acompletion", fake_acompletion)
    provider = LiteLLMPolishProvider(
        _config(
            options={
                "model_profiles": _PROFILE_OPTIONS["model_profiles"],
                "request_options": {
                    "provider": {"sort": "latency"},
                    "model": "must-not-override",
                    "api_key": "must-not-override",
                },
            }
        )
    )

    result = asyncio.run(
        provider.complete(
            PolishCompletionRequest(
                model=model,
                messages=[{"role": "user", "content": "data"}],
                temperature=1,
                max_output_tokens=2048,
                stream=False,
                response_format={"type": "json_object"},
                thinking={"type": "disabled"},
            )
        )
    )

    assert result.text == '{"results":[]}'
    assert result.termination_reason is PolishTerminationReason.PROVIDER_DONE
    assert result.usage is not None
    assert result.usage.cached_tokens == 896
    assert calls == [
        {
            "provider": {"sort": "latency"},
            "model": model,
            "messages": [{"role": "user", "content": "data"}],
            "stream": False,
            "timeout": 12.5,
            "api_key": "test-key",
            "api_base": "https://example.test/v1",
            "temperature": 1,
            "max_tokens": 2048,
            "response_format": {"type": "json_object"},
            "extra_body": {"thinking": {"type": "disabled"}},
        }
    ]


def test_litellm_stream_preserves_callbacks_and_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.polish.providers.litellm_provider as litellm_provider

    calls: list[dict[str, Any]] = []

    async def fake_acompletion(**kwargs: Any) -> _AsyncStream:
        calls.append(kwargs)
        return _AsyncStream(
            [
                {"choices": [{"delta": {"content": "润色"}}]},
                {"choices": [{"delta": {"content": "完成"}}]},
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 1000,
                        "completion_tokens": 4,
                        "prompt_tokens_details": {
                            "cached_tokens": 768,
                            "cache_write_tokens": 128,
                        },
                    },
                },
            ]
        )

    monkeypatch.setattr(litellm_provider, "acompletion", fake_acompletion)
    deltas: list[str] = []
    accumulated: list[str] = []
    provider = LiteLLMPolishProvider(_config())
    result = asyncio.run(
        provider.complete(
            PolishCompletionRequest(
                model="openai/gpt-5-mini",
                messages=[{"role": "user", "content": "原文"}],
                reasoning_effort="none",
            ),
            on_delta=deltas.append,
            on_text=accumulated.append,
        )
    )

    assert result.text == "润色完成"
    assert deltas == ["润色", "完成"]
    assert accumulated == ["润色", "润色完成"]
    assert result.usage is not None
    assert result.usage.prompt_tokens == 1000
    assert result.usage.cached_tokens == 768
    assert result.usage.cache_write_tokens == 128
    assert result.usage.completion_tokens == 4
    assert calls[0]["reasoning_effort"] == "none"
    assert calls[0]["stream_options"] == {"include_usage": True}


def test_litellm_stream_failure_falls_back_and_redacts_secret(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import src.polish.providers.litellm_provider as litellm_provider

    calls: list[dict[str, Any]] = []
    secret = "sk-test-secret-value"

    async def fake_acompletion(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if kwargs["stream"]:
            return _AsyncStream([], error=RuntimeError(f"stream failed {secret}"))
        return {"choices": [{"message": {"content": "回退结果"}}]}

    monkeypatch.setattr(litellm_provider, "acompletion", fake_acompletion)
    caplog.set_level(logging.DEBUG, logger="capswriter.polish.litellm")
    provider = LiteLLMPolishProvider(_config())
    result = asyncio.run(
        provider.complete(
            PolishCompletionRequest(
                model="openai/gpt-5-mini",
                messages=[{"role": "user", "content": "原文"}],
            )
        )
    )

    assert result.text == "回退结果"
    assert result.termination_reason is PolishTerminationReason.NONSTREAM_FALLBACK
    assert [call["stream"] for call in calls] == [True, False]
    assert secret not in caplog.text
    failure = next(
        record
        for record in caplog.records
        if getattr(record, "diagnostic_event", None) == "polish.stream_failed"
    )
    diagnostic_fields = getattr(failure, "diagnostic_fields", {})
    assert "[REDACTED]" in diagnostic_fields["error_detail"]
    assert "开始润色非流式回退请求" in caplog.text


def test_litellm_debug_mode_turns_on_debug_and_propagates_stream_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.polish.providers.litellm_provider as litellm_provider

    turned_on = []
    monkeypatch.setattr(
        litellm_provider.litellm, "_turn_on_debug", lambda: turned_on.append(True)
    )

    async def fake_acompletion(**kwargs: Any) -> Any:
        return _AsyncStream([], error=RuntimeError("provider failure"))

    monkeypatch.setattr(litellm_provider, "acompletion", fake_acompletion)
    provider = LiteLLMPolishProvider(_config(options={"debug": True}))
    assert turned_on == []

    with pytest.raises(RuntimeError, match="provider failure"):
        asyncio.run(
            provider.complete(
                PolishCompletionRequest(
                    model="openai/deepseek-flash",
                    messages=[{"role": "user", "content": "原文"}],
                )
            )
        )

    assert turned_on == [True]


def test_gateway_foreground_reasoning_is_disabled() -> None:
    for model in _GATEWAY_MODELS:
        request = apply_model_request_profile(
            PolishCompletionRequest(
                model=model,
                messages=[],
                reasoning_effort="none",
            ),
            _PROFILE_OPTIONS,
            "foreground",
        )
        assert request.reasoning_effort is None
        assert request.extra_body == {"thinking": {"type": "disabled"}}


@pytest.mark.parametrize("model", ["openai/qwen3.6-flash", "openai/qwen3.8-flash"])
def test_qwen_flash_disables_thinking_with_native_option(model: str) -> None:
    request = apply_model_request_profile(
        PolishCompletionRequest(
            model=model,
            messages=[{"role": "user", "content": "原文"}],
            reasoning_effort="none",
            thinking={"type": "enabled"},
        ),
        _PROFILE_OPTIONS,
        "foreground",
    )
    request_kwargs = LiteLLMPolishProvider(
        _config(options=_PROFILE_OPTIONS)
    )._build_kwargs(
        request,
        stream=False,
    )
    assert request_kwargs["extra_body"] == {"enable_thinking": False}
    assert "reasoning_effort" not in request_kwargs
    assert "thinking" not in request_kwargs


@pytest.mark.parametrize("model", ["openai/qwen3.6-flash", "openai/qwen3.8-flash"])
def test_qwen_flash_reflection_uses_native_thinking_option(model: str) -> None:
    provider = LiteLLMPolishProvider(_config(options=_PROFILE_OPTIONS))
    request_kwargs = provider._build_kwargs(
        apply_model_request_profile(
            PolishCompletionRequest(
                model=model,
                messages=[{"role": "user", "content": "correction"}],
                thinking={"type": "enabled"},
            ),
            _PROFILE_OPTIONS,
            "reflection",
        ),
        stream=True,
    )

    assert request_kwargs["extra_body"] == {"enable_thinking": True}
    assert "thinking" not in request_kwargs
    assert "reasoning_effort" not in request_kwargs


def test_litellm_model_name_requires_provider_prefix() -> None:
    from src.polish.llm_polish import _is_litellm_model_name

    assert _is_litellm_model_name("openai/mimo-v2.5") is True
    assert _is_litellm_model_name("openrouter/deepseek/deepseek-v3.2") is True
    assert _is_litellm_model_name("mimo-v2.5") is False
