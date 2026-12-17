from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import AsyncIterable, Mapping
from typing import Any, cast

import litellm
from litellm import acompletion

from src.infra.runtime_logging import log_event
from src.infra.transport_warmup import TransportWarmupResult
from src.polish.providers.base import (
    PolishCompletionRequest,
    PolishCompletionResult,
    PolishProviderConfig,
    PolishStreamCallback,
    PolishTerminationReason,
    extract_polish_usage,
    invoke_callback,
    merge_polish_usage,
)
from src.polish.model_profiles import thinking_location
from src.polish.stream_completion import HighConfidenceStreamGuard, close_async_stream


_LOGGER = logging.getLogger("capswriter.polish.litellm")
_MAX_ERROR_DETAIL_CHARS = 1200
_RESERVED_REQUEST_OPTIONS = {
    "api_base",
    "api_key",
    "base_url",
    "messages",
    "model",
    "stream",
    "timeout",
}


def _value(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _extract_content(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if not isinstance(value, (list, tuple)):
        return None
    parts: list[str] = []
    for item in value:
        text = _value(item, "text")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts) or None


def _check_completion(choice: Any) -> None:
    reason = _value(choice, "finish_reason")
    if isinstance(reason, str) and reason.casefold() in {
        "length",
        "max_tokens",
        "max_output_tokens",
        "content_filter",
    }:
        raise ValueError(f"Incomplete model response (finish_reason={reason})")


def _extract_delta(chunk: Any) -> str | None:
    choices = _value(chunk, "choices", [])
    if not choices:
        return None
    # The terminal chunk may contain only finish_reason, with no delta.
    _check_completion(choices[0])
    delta = _value(choices[0], "delta")
    return _extract_content(_value(delta, "content"))


def _extract_result_text(result: Any) -> str | None:
    choices = _value(result, "choices", [])
    if not choices:
        return None
    _check_completion(choices[0])
    message = _value(choices[0], "message")
    return _extract_content(_value(message, "content"))


def _safe_error_detail(exc: BaseException) -> str:
    detail = f"{type(exc).__name__}: {exc}".replace("\r", " ").replace("\n", " ")
    detail = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+\-/]+=*", "Bearer [REDACTED]", detail)
    detail = re.sub(r"(?i)sk-[A-Za-z0-9_-]{8,}", "[REDACTED]", detail)
    detail = re.sub(r"\s+", " ", detail).strip()
    if len(detail) > _MAX_ERROR_DETAIL_CHARS:
        return detail[: _MAX_ERROR_DETAIL_CHARS - 3] + "..."
    return detail


class LiteLLMPolishProvider:
    """Unified LiteLLM adapter for foreground polish and reflection calls."""

    def __init__(self, config: PolishProviderConfig) -> None:
        self._config = config
        self._debug = bool(config.options.get("debug", False))

    async def close(self) -> None:
        # LiteLLM owns and reuses its provider clients internally.
        return None

    async def warm_transport(self) -> TransportWarmupResult:
        # A separate HTTP probe would not warm LiteLLM's actual provider client.
        return TransportWarmupResult.unsupported()

    async def complete(
        self,
        request: PolishCompletionRequest,
        *,
        on_delta: PolishStreamCallback | None = None,
        on_text: PolishStreamCallback | None = None,
    ) -> PolishCompletionResult:
        if not request.stream:
            return await self._nonstream(
                request,
                termination_reason=PolishTerminationReason.PROVIDER_DONE,
            )

        request_id = uuid.uuid4().hex[:8]
        stream_started_at = time.perf_counter()
        stream_failed = False
        try:
            result = await self._stream(
                request,
                on_delta=on_delta,
                on_text=on_text,
            )
        except Exception as exc:  # noqa: BLE001 - provider failures fall back once
            stream_failed = True
            log_event(
                _LOGGER,
                "ERROR",
                "polish.stream_failed",
                "润色流式请求失败，将回退到非流式请求",
                request_id=request_id,
                provider=provider_name_from_model(request.model),
                model=request.model,
                elapsed_ms=round((time.perf_counter() - stream_started_at) * 1000, 1),
                error_detail=_safe_error_detail(exc),
            )
            if self._debug:
                getattr(litellm, "_turn_on_debug")()
                raise
            result = PolishCompletionResult(None, 0)

        if result.text is not None:
            return result
        if not stream_failed:
            log_event(
                _LOGGER,
                "WARNING",
                "polish.stream_empty",
                "润色流式响应未返回可用文本，将回退到非流式请求",
                request_id=request_id,
                provider=provider_name_from_model(request.model),
                model=request.model,
                elapsed_ms=round((time.perf_counter() - stream_started_at) * 1000, 1),
            )

        fallback_started_at = time.perf_counter()
        log_event(
            _LOGGER,
            "DEBUG",
            "polish.nonstream_fallback_started",
            "开始润色非流式回退请求",
            request_id=request_id,
            provider=provider_name_from_model(request.model),
            model=request.model,
        )
        try:
            fallback = await self._nonstream(request)
        except Exception as exc:  # noqa: BLE001 - preserve provider failure
            log_event(
                _LOGGER,
                "ERROR",
                "polish.nonstream_fallback_failed",
                "润色非流式回退请求失败",
                request_id=request_id,
                provider=provider_name_from_model(request.model),
                model=request.model,
                elapsed_ms=round((time.perf_counter() - fallback_started_at) * 1000, 1),
                error_detail=_safe_error_detail(exc),
            )
            raise

        log_event(
            _LOGGER,
            "INFO" if fallback.text is not None else "ERROR",
            (
                "polish.nonstream_fallback_succeeded"
                if fallback.text is not None
                else "polish.nonstream_fallback_unusable"
            ),
            (
                "润色非流式回退请求成功"
                if fallback.text is not None
                else "润色非流式回退响应未返回可用文本"
            ),
            request_id=request_id,
            provider=provider_name_from_model(request.model),
            model=request.model,
            status_code=fallback.status_code,
            chars=len(fallback.text) if fallback.text is not None else 0,
            elapsed_ms=round((time.perf_counter() - fallback_started_at) * 1000, 1),
        )
        return fallback

    def _build_kwargs(
        self,
        request: PolishCompletionRequest,
        *,
        stream: bool,
    ) -> dict[str, Any]:
        request_options = self._config.options.get("request_options", {})
        kwargs = (
            {
                str(key): value
                for key, value in request_options.items()
                if str(key) not in _RESERVED_REQUEST_OPTIONS
            }
            if isinstance(request_options, Mapping)
            else {}
        )
        kwargs.update(
            {
                "model": request.model,
                "messages": list(request.messages),
                "stream": stream,
                "timeout": self._config.timeout_s,
            }
        )
        if self._config.api_key:
            kwargs["api_key"] = self._config.api_key
        if self._config.base_url:
            kwargs["api_base"] = self._config.base_url.rstrip("/")
        if request.temperature is not None:
            kwargs["temperature"] = request.temperature
        if request.max_output_tokens is not None:
            kwargs["max_tokens"] = request.max_output_tokens
        if request.response_format is not None:
            kwargs["response_format"] = dict(request.response_format)
        if request.reasoning_effort is not None:
            kwargs["reasoning_effort"] = request.reasoning_effort
        default_extra_body = self._config.options.get("extra_body", {})
        extra_body = (
            dict(default_extra_body) if isinstance(default_extra_body, Mapping) else {}
        )
        if request.extra_body is not None:
            extra_body.update(request.extra_body)
        location = thinking_location(self._config.options, request.model)
        if location == "omit":
            kwargs.pop("reasoning_effort", None)
            kwargs.pop("thinking", None)
            extra_body.pop("thinking", None)
        elif request.thinking is not None and location == "extra_body":
            extra_body["thinking"] = dict(request.thinking)
        elif request.thinking is not None:
            kwargs["thinking"] = dict(request.thinking)
        if extra_body:
            kwargs["extra_body"] = extra_body
        if stream:
            kwargs["stream_options"] = {"include_usage": True}
        return kwargs

    async def _stream(
        self,
        request: PolishCompletionRequest,
        *,
        on_delta: PolishStreamCallback | None,
        on_text: PolishStreamCallback | None,
    ) -> PolishCompletionResult:
        response = await acompletion(**self._build_kwargs(request, stream=True))
        if not hasattr(response, "__aiter__"):
            raise TypeError("LiteLLM streaming response is not async iterable")
        stream = cast(AsyncIterable[Any], response)
        current_text = ""
        usage = None
        guard = HighConfidenceStreamGuard(request.source_text)
        early_confidence = None
        stream_closed = False
        try:
            chunks = stream.__aiter__()
            while True:
                try:
                    read = await guard.read_next(chunks)
                except StopAsyncIteration:
                    stream_closed = True
                    break
                if read.high_confidence_idle:
                    early_confidence = guard.confidence
                    break
                chunk = read.item
                if chunk is None:
                    continue
                usage = merge_polish_usage(usage, extract_polish_usage(chunk))
                delta = _extract_delta(chunk)
                if not delta:
                    continue
                current_text += delta
                await invoke_callback(on_delta, delta)
                await invoke_callback(on_text, current_text)
                guard.observe_text(current_text)
        finally:
            if not stream_closed:
                await close_async_stream(stream)

        text = current_text if current_text.strip() else None
        if early_confidence is not None:
            log_event(
                _LOGGER,
                "INFO",
                "polish.stream_high_confidence_idle",
                "润色流在高置信度静默后完成",
                provider=provider_name_from_model(request.model),
                model=request.model,
                idle_ms=round(guard.idle_seconds * 1000),
                source_chars=early_confidence.source_chars,
                output_chars=early_confidence.output_chars,
                source_coverage=round(early_confidence.source_coverage, 4),
                output_coverage=round(early_confidence.output_coverage, 4),
                head_coverage=round(early_confidence.head_coverage, 4),
                tail_coverage=round(early_confidence.tail_coverage, 4),
                response_closed=True,
                usage_is_final=False,
            )
            return PolishCompletionResult(
                text,
                200,
                usage,
                PolishTerminationReason.HIGH_CONFIDENCE_IDLE,
                usage_is_final=False,
            )
        return PolishCompletionResult(text, 200, usage)

    async def _nonstream(
        self,
        request: PolishCompletionRequest,
        *,
        termination_reason: PolishTerminationReason = (
            PolishTerminationReason.NONSTREAM_FALLBACK
        ),
    ) -> PolishCompletionResult:
        response = await acompletion(**self._build_kwargs(request, stream=False))
        text = _extract_result_text(response)
        if not isinstance(text, str) or not text.strip():
            text = None
        return PolishCompletionResult(
            text,
            200,
            extract_polish_usage(response),
            termination_reason,
        )


def provider_name_from_model(model: object) -> str:
    value = str(model or "").strip()
    if "/" not in value:
        return "unknown"
    return value.split("/", 1)[0].casefold()
