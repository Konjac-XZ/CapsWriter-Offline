from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import time
from typing import Any, Optional, Protocol

import httpx

from src.transcribe.retry import attempt_limit, can_retry
from src.provider.domain import (
    FailureCategory,
    FailureCode,
    RevisionSink,
    RevisionStability,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.provider.provider_settings import (
    get_bool as ps_get_bool,
    get_str as ps_get_str,
)

_HTTP_CLIENT: Optional[httpx.AsyncClient] = None
_HTTP2_ENABLED = True
_LOGGER = logging.getLogger("capswriter.transcribe.xiaomi")


def _clean_base_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def build_chat_completions_url(base_url: str) -> str:
    base = _clean_base_url(base_url)
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def get_api_key() -> str:
    configured = ps_get_str("api_key", default="") or ""
    return (
        configured or os.getenv("MIMO_API_KEY", "") or os.getenv("XIAOMI_API_KEY", "")
    )


def get_model() -> str:
    return (
        ps_get_str("model", env="XIAOMI_TRANSCRIBE_MODEL", default="mimo-v2.5-asr")
        or "mimo-v2.5-asr"
    )


def get_base_url() -> str:
    default = "https://api.xiaomimimo.com"
    return _clean_base_url(
        ps_get_str("base_url", env="XIAOMI_BASE_URL", default=default) or default
    )


def get_timeout_seconds() -> float:
    raw = ps_get_str("timeout_seconds", env="XIAOMI_TIMEOUT_SECONDS", default="30")
    try:
        return min(30.0, max(1.0, float(raw or 30.0)))
    except Exception:
        return 30.0


def is_streaming_enabled() -> bool:
    return ps_get_bool("stream", env="XIAOMI_TRANSCRIBE_STREAM", default=True)


def get_auth_header_mode() -> str:
    mode = (
        ps_get_str("auth_header", env="XIAOMI_AUTH_HEADER", default="bearer")
        or "bearer"
    )
    normalized = mode.strip().lower().replace("_", "-")
    if normalized in {"api-key", "apikey"}:
        return "api-key"
    return "bearer"


def get_language() -> str:
    language = (
        ps_get_str("language", env="XIAOMI_TRANSCRIBE_LANGUAGE", default="auto")
        or "auto"
    )
    normalized = language.strip().lower()
    return normalized if normalized in {"auto", "zh", "en"} else "auto"


def build_headers(api_key: str, *, stream: bool = False) -> dict[str, str]:
    headers = {
        "Accept": "text/event-stream" if stream else "application/json",
        "Content-Type": "application/json",
    }
    if get_auth_header_mode() == "bearer":
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        headers["api-key"] = api_key
    return headers


def build_limits() -> httpx.Limits:
    return httpx.Limits(max_keepalive_connections=5, max_connections=10)


def get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None:
        _HTTP_CLIENT = httpx.AsyncClient(
            http2=_HTTP2_ENABLED,
            timeout=httpx.Timeout(get_timeout_seconds()),
            limits=build_limits(),
        )
    return _HTTP_CLIENT


async def close_http_client() -> None:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is not None:
        await _HTTP_CLIENT.aclose()
        _HTTP_CLIENT = None


def _encode_audio(payload_buf: io.BytesIO) -> str:
    if hasattr(payload_buf, "seek"):
        payload_buf.seek(0)
    raw = payload_buf.read()
    return base64.b64encode(raw).decode("ascii")


def infer_audio_format(payload_mime: str) -> str:
    mime = (payload_mime or "").strip().lower()
    if mime in {"audio/mpeg", "audio/mp3", "audio/x-mpeg"}:
        return "mp3"
    if mime in {"audio/wav", "audio/wave", "audio/x-wav"}:
        return "wav"
    return "wav"


def build_audio_data_url(payload_mime: str, audio_b64: str) -> str:
    mime = (payload_mime or "").strip() or "audio/wav"
    return f"data:{mime};base64,{audio_b64}"


def build_request_body(
    payload_mime: str, audio_b64: str, *, stream: Optional[bool] = None
) -> dict[str, Any]:
    content: list[dict[str, Any]] = [
        {
            "type": "input_audio",
            "input_audio": {
                "data": build_audio_data_url(payload_mime, audio_b64),
            },
        }
    ]

    body: dict[str, Any] = {
        "model": get_model(),
        "messages": [
            {
                "role": "user",
                "content": content,
            }
        ],
        "asr_options": {
            "language": get_language(),
        },
        "stream": is_streaming_enabled() if stream is None else stream,
    }

    return body


def _provider_error_metadata(resp: httpx.Response) -> tuple[str | None, str | None]:
    """Extract bounded identifiers without exposing upstream messages or bodies."""
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            provider_code: object | None = None
            log_id: object | None = None
            if isinstance(err, dict):
                provider_code = err.get("code") or err.get("type")
                log_id = err.get("request_id") or err.get("log_id")
            provider_code = provider_code or data.get("code") or data.get("type")
            log_id = log_id or data.get("request_id") or data.get("log_id")
            return (
                str(provider_code) if provider_code is not None else None,
                str(log_id) if log_id is not None else None,
            )
    except Exception:
        pass
    return None, None


class TextResponse(Protocol):
    @property
    def text(self) -> str: ...

    def json(self) -> Any: ...


def _extract_text(resp: TextResponse) -> tuple[bool, str]:
    """Return whether a recognized transcript field exists and its value."""
    try:
        data = resp.json()
    except Exception:
        return False, ""
    if not isinstance(data, dict):
        return False, ""
    if isinstance(data.get("text"), str):
        return True, data["text"].strip()
    try:
        content = data["choices"][0]["message"].get("content")
        if isinstance(content, str):
            return True, content.strip()
        choice_text = data["choices"][0].get("text")
        if isinstance(choice_text, str):
            return True, choice_text.strip()
    except Exception:
        pass
    return False, ""


def _transport_metadata(
    status_code: int,
    http2: bool,
    attempts: int,
    *,
    stream: bool,
) -> dict[str, Any]:
    return {
        "provider": "xiaomi",
        "http_status": status_code or None,
        "http2": http2,
        "attempt_count": attempts,
        "stream": stream,
    }


def _failure_for_status(
    status_code: int,
    *,
    provider_code: str | None = None,
    log_id: str | None = None,
) -> TranscriptionFailure:
    if status_code == 401:
        category = FailureCategory.AUTHENTICATION
        code = FailureCode.AUTHENTICATION_FAILED
        message = "Xiaomi 身份验证失败"
        retryable = False
    elif status_code == 403:
        category = FailureCategory.AUTHORIZATION
        code = FailureCode.PERMISSION_DENIED
        message = "Xiaomi 没有访问权限"
        retryable = False
    elif status_code == 408:
        category = FailureCategory.TIMEOUT
        code = FailureCode.TIMED_OUT
        message = "Xiaomi 请求超时"
        retryable = True
    elif status_code == 429:
        category = FailureCategory.RATE_LIMIT
        code = FailureCode.RATE_LIMITED
        message = "Xiaomi 请求过于频繁"
        retryable = True
    elif status_code >= 500:
        category = FailureCategory.HTTP
        code = FailureCode.UPSTREAM_UNAVAILABLE
        message = "Xiaomi 转录服务暂时不可用"
        retryable = True
    else:
        category = FailureCategory.HTTP
        code = FailureCode.HTTP_ERROR
        message = "Xiaomi 转录请求失败"
        retryable = False
    return TranscriptionFailure.create(
        category,
        code,
        message,
        retryable=retryable,
        http_status=status_code,
        provider_code=provider_code,
        log_id=log_id,
    )


def _failure_for_exception(exc: BaseException) -> TranscriptionFailure:
    if isinstance(exc, httpx.TimeoutException):
        return TranscriptionFailure.create(
            FailureCategory.TIMEOUT,
            FailureCode.TIMED_OUT,
            "Xiaomi 请求超时",
            retryable=True,
        )
    if isinstance(exc, httpx.ProtocolError):
        return TranscriptionFailure.create(
            FailureCategory.PROTOCOL,
            FailureCode.PROTOCOL_ERROR,
            "Xiaomi 通信协议错误",
            retryable=True,
        )
    if isinstance(exc, (httpx.NetworkError, httpx.HTTPError, OSError)):
        return TranscriptionFailure.create(
            FailureCategory.CONNECTION,
            FailureCode.CONNECT_FAILED,
            "无法连接 Xiaomi 转录服务",
            retryable=True,
        )
    return TranscriptionFailure.create(
        FailureCategory.INTERNAL,
        FailureCode.INTERNAL_ERROR,
        "Xiaomi 转录处理失败",
        retryable=False,
    )


def _failure_for_provider_event(payload: Any) -> TranscriptionFailure | None:
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    event_type = str(payload.get("type") or "").strip().lower()
    if error is None and event_type != "error":
        return None

    provider_code: str | None = None
    log_id: str | None = None
    if isinstance(error, dict):
        raw_code = error.get("code") or error.get("type")
        raw_log_id = error.get("request_id") or error.get("log_id")
        provider_code = str(raw_code) if raw_code is not None else None
        log_id = str(raw_log_id) if raw_log_id is not None else None
    provider_code = provider_code or (
        str(payload["code"]) if payload.get("code") is not None else None
    )
    log_id = log_id or (
        str(payload["request_id"]) if payload.get("request_id") is not None else None
    )
    normalized_code = (provider_code or "").lower()
    retryable = any(
        marker in normalized_code
        for marker in ("rate", "limit", "timeout", "overload", "unavailable", "busy")
    )
    return TranscriptionFailure.create(
        FailureCategory.PROVIDER,
        FailureCode.PROVIDER_ERROR,
        "Xiaomi 转录服务返回错误",
        retryable=retryable,
        provider_code=provider_code,
        log_id=log_id,
    )


def _extract_stream_text(obj: Any) -> tuple[Optional[str], bool]:
    """Return a text fragment and whether it is an incremental delta."""
    if isinstance(obj, str):
        return obj, False
    if not isinstance(obj, dict):
        return None, False

    if isinstance(obj.get("delta"), str):
        return obj["delta"], True
    if isinstance(obj.get("text"), str):
        return obj["text"], False

    try:
        choice = obj["choices"][0]
        delta = choice.get("delta")
        if isinstance(delta, dict) and isinstance(delta.get("content"), str):
            return delta["content"], True
        message = choice.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            return message["content"], False
        if isinstance(choice.get("text"), str):
            return choice["text"], False
    except (KeyError, IndexError, TypeError):
        pass
    return None, False


async def stream_transcribe(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    request_body: dict[str, Any],
    time_start: float,
    *,
    attempt: int,
    revision_sink: RevisionSink | None = None,
) -> TranscriptionResult:
    """Consume one Xiaomi SSE attempt and return one structured outcome."""
    t_submit = time.time()
    current_text = ""
    last_emit = float("-inf")
    saw_done = False
    saw_json_event = False
    saw_malformed_event = False
    pending_event_type = ""

    async with client.stream(
        "POST", url, headers=headers, json=request_body
    ) as response:
        status_code = response.status_code
        http2_flag = response.http_version == "HTTP/2"
        if not 200 <= status_code < 300:
            await response.aread()
            provider_code, log_id = _provider_error_metadata(response)
            completed = time.time()
            return TranscriptionResult.failure(
                _failure_for_status(
                    status_code,
                    provider_code=provider_code,
                    log_id=log_id,
                ),
                TranscriptionTiming.from_wall_clock(time_start, t_submit, completed),
                transport=_transport_metadata(
                    status_code, http2_flag, attempt, stream=True
                ),
            )

        async for raw_line in response.aiter_lines():
            line = raw_line.strip()
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                pending_event_type = line[6:].strip().lower()
                continue
            if line.startswith("data:"):
                line = line[5:].strip()
            if line in {"[DONE]", "DONE"}:
                saw_done = True
                break

            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                saw_malformed_event = True
                pending_event_type = ""
                continue
            saw_json_event = True
            provider_failure = _failure_for_provider_event(payload)
            if provider_failure is None and pending_event_type == "error":
                provider_failure = _failure_for_provider_event(
                    {"type": "error", "error": payload}
                )
            pending_event_type = ""
            if provider_failure is not None:
                completed = time.time()
                return TranscriptionResult.failure(
                    provider_failure,
                    TranscriptionTiming.from_wall_clock(
                        time_start, t_submit, completed
                    ),
                    transport=_transport_metadata(
                        status_code, http2_flag, attempt, stream=True
                    ),
                )
            text_part, is_delta = _extract_stream_text(payload)
            if not text_part:
                continue

            if is_delta:
                current_text += text_part
            else:
                current_text = text_part

            now = time.monotonic()
            if revision_sink is not None and current_text and now - last_emit >= 0.05:
                last_emit = now
                await revision_sink(
                    TranscriptionRevision(
                        current_text,
                        RevisionStability.REVISABLE,
                        emitted_at=time.time(),
                    )
                )

    completed = time.time()
    timing = TranscriptionTiming.from_wall_clock(time_start, t_submit, completed)
    transport = _transport_metadata(status_code, http2_flag, attempt, stream=True)
    if not saw_done:
        return TranscriptionResult.failure(
            TranscriptionFailure.create(
                FailureCategory.PROTOCOL,
                FailureCode.PROTOCOL_ERROR,
                "Xiaomi 流式响应未正常完成",
                retryable=True,
                http_status=status_code,
            ),
            timing,
            transport=transport,
        )
    if saw_malformed_event and not saw_json_event:
        return TranscriptionResult.failure(
            TranscriptionFailure.create(
                FailureCategory.RESPONSE,
                FailureCode.RESPONSE_PARSE_ERROR,
                "Xiaomi 返回了无法解析的响应",
                retryable=False,
                http_status=status_code,
            ),
            timing,
            transport=transport,
        )
    return TranscriptionResult.success(current_text, timing, transport=transport)


async def transcribe_with_retries(
    payload_buf: io.BytesIO,
    payload_mime: str,
    task_id: str,
    time_start: float,
    record_stop: float,
    max_retries: int,
    base_delay: float,
    *,
    revision_sink: RevisionSink | None = None,
) -> TranscriptionResult:
    """Send audio to Xiaomi and return one structured terminal outcome."""
    del task_id, record_stop
    api_key = get_api_key()
    now = time.time()
    if not api_key:
        return TranscriptionResult.failure(
            TranscriptionFailure.create(
                FailureCategory.CONFIGURATION,
                FailureCode.MISSING_CREDENTIAL,
                "Xiaomi API 密钥未配置",
                retryable=False,
            ),
            TranscriptionTiming.from_wall_clock(time_start, None, now),
            transport=_transport_metadata(0, False, 0, stream=False),
        )

    try:
        url = build_chat_completions_url(get_base_url())
        audio_b64 = _encode_audio(payload_buf)
        if not audio_b64:
            completed = time.time()
            return TranscriptionResult.failure(
                TranscriptionFailure.create(
                    FailureCategory.INPUT,
                    FailureCode.INVALID_INPUT,
                    "音频输入无效",
                    retryable=False,
                ),
                TranscriptionTiming.from_wall_clock(time_start, None, completed),
                transport=_transport_metadata(0, False, 0, stream=False),
            )
        stream_enabled = is_streaming_enabled()
        request_body = build_request_body(
            payload_mime, audio_b64, stream=stream_enabled
        )
        headers = build_headers(api_key, stream=stream_enabled)
    except Exception:
        completed = time.time()
        _LOGGER.exception("小米转录请求准备失败")
        return TranscriptionResult.failure(
            TranscriptionFailure.create(
                FailureCategory.INTERNAL,
                FailureCode.INTERNAL_ERROR,
                "Xiaomi 转录请求准备失败",
                retryable=False,
            ),
            TranscriptionTiming.from_wall_clock(time_start, None, completed),
            transport=_transport_metadata(0, False, 0, stream=False),
        )

    last_status = 0
    http2_flag = False
    last_submitted: float | None = None
    last_completed = now
    last_failure: TranscriptionFailure | None = None
    attempts = 0

    retry_count = attempt_limit(max_retries)
    for attempt in range(retry_count):
        t_submit = time.time()
        last_submitted = t_submit
        attempts = attempt + 1
        try:
            client = get_http_client()
            if stream_enabled:
                result = await stream_transcribe(
                    client,
                    url,
                    headers,
                    request_body,
                    time_start,
                    attempt=attempts,
                    revision_sink=revision_sink,
                )
                if result.failure is None or not result.failure.retryable:
                    return result
                last_failure = result.failure
                last_status = result.failure.http_status or 0
                http2_flag = bool(result.transport.get("http2", False))
                last_submitted = result.timing.submitted_at
                last_completed = result.timing.completed_at
            else:
                resp = await client.post(url, headers=headers, json=request_body)
                last_completed = time.time()
                last_status = resp.status_code
                http2_flag = resp.http_version == "HTTP/2"
                timing = TranscriptionTiming.from_wall_clock(
                    time_start, t_submit, last_completed
                )
                transport = _transport_metadata(
                    last_status, http2_flag, attempts, stream=False
                )
                if 200 <= resp.status_code < 300:
                    found, transcript = _extract_text(resp)
                    if not found:
                        return TranscriptionResult.failure(
                            TranscriptionFailure.create(
                                FailureCategory.RESPONSE,
                                FailureCode.RESPONSE_PARSE_ERROR,
                                "Xiaomi 响应缺少转录结果",
                                retryable=False,
                                http_status=last_status,
                            ),
                            timing,
                            transport=transport,
                        )
                    return TranscriptionResult.success(
                        transcript,
                        timing,
                        transport=transport,
                    )

                provider_code, log_id = _provider_error_metadata(resp)
                last_failure = _failure_for_status(
                    last_status,
                    provider_code=provider_code,
                    log_id=log_id,
                )
                if not last_failure.retryable:
                    return TranscriptionResult.failure(
                        last_failure,
                        timing,
                        transport=transport,
                    )
        except asyncio.CancelledError:
            raise
        except (
            httpx.ReadTimeout,
            httpx.ConnectTimeout,
            httpx.ConnectError,
            httpx.RemoteProtocolError,
            httpx.HTTPError,
            OSError,
        ) as exc:
            last_completed = time.time()
            last_status = 0
            last_failure = _failure_for_exception(exc)
            log_level = logging.DEBUG if attempt + 1 < retry_count else logging.ERROR
            _LOGGER.log(
                log_level,
                "小米转录请求尝试失败 attempt=%d/%d exception_type=%s",
                attempts,
                retry_count,
                type(exc).__name__,
                exc_info=True,
            )
            try:
                await close_http_client()
            except Exception:
                _LOGGER.debug("Xiaomi HTTP client cleanup failed", exc_info=True)
        except Exception as exc:
            last_completed = time.time()
            last_status = 0
            last_failure = _failure_for_exception(exc)
            _LOGGER.error(
                "小米转录请求发生本地异常 exception_type=%s",
                type(exc).__name__,
                exc_info=True,
            )

        if last_failure and can_retry(
            attempt, retry_count, retryable=last_failure.retryable
        ):
            await asyncio.sleep(base_delay * (2**attempt))
            continue

        return TranscriptionResult.failure(
            last_failure
            or TranscriptionFailure.create(
                FailureCategory.INTERNAL,
                FailureCode.INTERNAL_ERROR,
                "Xiaomi 转录处理失败",
                retryable=False,
            ),
            TranscriptionTiming.from_wall_clock(
                time_start, last_submitted, last_completed
            ),
            transport=_transport_metadata(
                last_status, http2_flag, attempts, stream=stream_enabled
            ),
        )

    completed = time.time()
    return TranscriptionResult.failure(
        last_failure
        or TranscriptionFailure.create(
            FailureCategory.INTERNAL,
            FailureCode.INTERNAL_ERROR,
            "Xiaomi 转录处理失败",
            retryable=False,
        ),
        TranscriptionTiming.from_wall_clock(time_start, last_submitted, completed),
        transport=_transport_metadata(
            last_status, http2_flag, attempts, stream=stream_enabled
        ),
    )
