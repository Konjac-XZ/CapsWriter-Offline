from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Mapping
from typing import Any

import httpx
from httpx_sse import aconnect_sse

from src.infra.response_parse import extract_text_from_body
from src.infra.runtime_logging import log_event, log_exception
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
from src.polish.stream_completion import HighConfidenceStreamGuard
from src.infra.transport_warmup import TransportWarmupResult, warm_http_transport


_LOGGER = logging.getLogger("capswriter.polish.openai_compatible")


def build_chat_completions_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/chat"):
        return f"{base}/completions"
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def _extract_stream_text(obj: Any) -> tuple[str | None, bool]:
    if isinstance(obj, str):
        return obj, True
    if not isinstance(obj, dict):
        return None, False

    if isinstance(obj.get("delta"), str):
        return obj["delta"], True
    if isinstance(obj.get("text"), str):
        return obj["text"], False

    try:
        delta = obj["choices"][0]["delta"].get("content")
        if isinstance(delta, str):
            return delta, True
    except Exception:
        pass

    if isinstance(obj.get("choices"), list):
        return None, False
    if obj.get("object") == "chat.completion.chunk":
        return None, False

    text = extract_text_from_body(json.dumps(obj, ensure_ascii=False))
    if isinstance(text, str) and text:
        return text, False
    return None, False


class OpenAICompatiblePolishProvider:
    def __init__(self, config: PolishProviderConfig) -> None:
        self._config = config
        http2 = bool(config.options.get("http2", True))
        keepalive_expiry = float(config.options.get("keepalive_expiry", 90.0))
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(config.timeout_s),
            http2=http2,
            limits=httpx.Limits(
                max_keepalive_connections=5,
                max_connections=10,
                keepalive_expiry=keepalive_expiry,
            ),
        )

    async def close(self) -> None:
        try:
            await self._client.aclose()
        except Exception:
            pass

    async def warm_transport(self) -> TransportWarmupResult:
        return await warm_http_transport(self._client, self._config.base_url)

    async def complete(
        self,
        request: PolishCompletionRequest,
        *,
        on_delta: PolishStreamCallback | None = None,
        on_text: PolishStreamCallback | None = None,
    ) -> PolishCompletionResult:
        body = self._build_body(request)
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._config.api_key}",
            "Content-Type": "application/json",
        }
        url = build_chat_completions_url(self._config.base_url)

        if not request.stream:
            return await self._nonstream(
                url,
                headers,
                body,
                termination_reason=PolishTerminationReason.PROVIDER_DONE,
            )
        request_id = uuid.uuid4().hex[:8]
        stream_started_at = time.perf_counter()
        stream_failed = False
        try:
            result = await self._stream(
                url,
                headers,
                body,
                on_delta=on_delta,
                on_text=on_text,
                source_text=request.source_text,
            )
        except Exception as exc:
            stream_failed = True
            log_exception(
                _LOGGER,
                "ERROR",
                "polish.stream_failed",
                "润色流式请求失败，将回退到非流式请求",
                exc,
                request_id=request_id,
                provider="openai_compatible",
                model=request.model,
                elapsed_ms=round((time.perf_counter() - stream_started_at) * 1000, 1),
            )
            result = PolishCompletionResult(None, 0)
        if result.text is not None:
            return result
        if result.status_code:
            log_event(
                _LOGGER,
                "WARNING",
                "polish.stream_unusable",
                "润色流式响应未返回可用文本，将回退到非流式请求",
                request_id=request_id,
                provider="openai_compatible",
                model=request.model,
                status_code=result.status_code,
                elapsed_ms=round((time.perf_counter() - stream_started_at) * 1000, 1),
            )
        elif not stream_failed and not isinstance(result.text, str):
            log_event(
                _LOGGER,
                "WARNING",
                "polish.stream_empty",
                "润色流式响应为空，将回退到非流式请求",
                request_id=request_id,
                provider="openai_compatible",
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
            provider="openai_compatible",
            model=request.model,
        )
        try:
            fallback_result = await self._nonstream(url, headers, body)
        except Exception as exc:
            log_exception(
                _LOGGER,
                "ERROR",
                "polish.nonstream_fallback_failed",
                "润色非流式回退请求失败",
                exc,
                request_id=request_id,
                provider="openai_compatible",
                model=request.model,
                elapsed_ms=round((time.perf_counter() - fallback_started_at) * 1000, 1),
            )
            raise

        fallback_fields = {
            "request_id": request_id,
            "provider": "openai_compatible",
            "model": request.model,
            "status_code": fallback_result.status_code,
            "elapsed_ms": round((time.perf_counter() - fallback_started_at) * 1000, 1),
        }
        if fallback_result.text is None:
            log_event(
                _LOGGER,
                "ERROR",
                "polish.nonstream_fallback_unusable",
                "润色非流式回退响应未返回可用文本",
                **fallback_fields,
            )
        else:
            log_event(
                _LOGGER,
                "INFO",
                "polish.nonstream_fallback_succeeded",
                "润色非流式回退请求成功",
                chars=len(fallback_result.text),
                **fallback_fields,
            )
        return fallback_result

    def _build_body(self, request: PolishCompletionRequest) -> dict[str, Any]:
        extra_body = self._config.options.get("extra_body", {})
        body = dict(extra_body) if isinstance(extra_body, Mapping) else {}
        if request.extra_body is not None:
            body.update(request.extra_body)
        body.update(
            {
                "model": request.model,
                "messages": list(request.messages),
                "stream": request.stream,
            }
        )
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.max_output_tokens is not None:
            body["max_tokens"] = request.max_output_tokens
        if request.response_format is not None:
            body["response_format"] = dict(request.response_format)
        return body

    async def _stream(
        self,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        *,
        on_delta: PolishStreamCallback | None,
        on_text: PolishStreamCallback | None,
        source_text: str | None,
    ) -> PolishCompletionResult:
        streamed_body = dict(body)
        streamed_body["stream"] = True
        current_text = ""
        usage = None
        guard = HighConfidenceStreamGuard(source_text)
        early_confidence = None

        async with aconnect_sse(
            self._client,
            "POST",
            url,
            headers=headers,
            json=streamed_body,
        ) as event_source:
            status_code = event_source.response.status_code
            if status_code >= 400:
                return PolishCompletionResult(None, status_code)

            events = event_source.aiter_sse().__aiter__()
            while True:
                try:
                    read = await guard.read_next(events)
                except StopAsyncIteration:
                    break
                if read.high_confidence_idle:
                    early_confidence = guard.confidence
                    break
                event = read.item
                if event is None:
                    continue
                data = event.data.strip()
                if data in ("[DONE]", "DONE"):
                    break
                try:
                    obj = json.loads(data)
                except Exception:
                    text_part = extract_text_from_body(data)
                    is_delta = True
                else:
                    usage = merge_polish_usage(usage, extract_polish_usage(obj))
                    text_part, is_delta = _extract_stream_text(obj)

                if not isinstance(text_part, str) or not text_part:
                    continue
                if is_delta:
                    current_text += text_part
                    delta = text_part
                else:
                    delta = (
                        text_part[len(current_text) :]
                        if text_part.startswith(current_text)
                        else text_part
                    )
                    current_text = text_part
                await invoke_callback(on_delta, delta)
                await invoke_callback(on_text, current_text)
                guard.observe_text(current_text)

        text = current_text if current_text.strip() else None
        if early_confidence is not None:
            log_event(
                _LOGGER,
                "INFO",
                "polish.stream_high_confidence_idle",
                (
                    "润色流在高置信度静默后完成 "
                    "provider=openai_compatible model=%s idle_ms=%d source_chars=%d "
                    "output_chars=%d source_coverage=%.4f output_coverage=%.4f "
                    "head_coverage=%.4f tail_coverage=%.4f response_closed=true "
                    "usage_is_final=false"
                )
                % (
                    streamed_body.get("model", "unknown"),
                    round(guard.idle_seconds * 1000),
                    early_confidence.source_chars,
                    early_confidence.output_chars,
                    early_confidence.source_coverage,
                    early_confidence.output_coverage,
                    early_confidence.head_coverage,
                    early_confidence.tail_coverage,
                ),
            )
            return PolishCompletionResult(
                text,
                status_code,
                usage,
                PolishTerminationReason.HIGH_CONFIDENCE_IDLE,
                usage_is_final=False,
            )
        return PolishCompletionResult(text, status_code, usage)

    async def _nonstream(
        self,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        *,
        termination_reason: PolishTerminationReason = (
            PolishTerminationReason.NONSTREAM_FALLBACK
        ),
    ) -> PolishCompletionResult:
        nonstream_body = dict(body)
        nonstream_body["stream"] = False
        response = await self._client.post(url, headers=headers, json=nonstream_body)
        if response.status_code >= 400:
            return PolishCompletionResult(
                None,
                response.status_code,
                termination_reason=termination_reason,
            )
        usage = None
        try:
            payload = response.json()
            usage = extract_polish_usage(payload)
            body_text = json.dumps(payload, ensure_ascii=False)
        except Exception:
            body_text = response.text
        text = extract_text_from_body(body_text)
        if not isinstance(text, str) or not text.strip():
            text = None
        return PolishCompletionResult(
            text,
            response.status_code,
            usage,
            termination_reason,
        )
