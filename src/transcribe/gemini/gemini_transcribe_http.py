from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import time
from typing import TYPE_CHECKING, Any, Dict, Optional

import httpx

from src.transcribe.retry import attempt_limit, can_retry
from src.provider.domain import (
    FailureCategory,
    FailureCode,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.provider.provider_settings import get_float as ps_get_float
from src.provider.provider_settings import get_prompt as ps_get_prompt
from src.provider.provider_settings import get_str as ps_get_str

if TYPE_CHECKING:
    from src.transcribe.contracts import BackendProjection

_HTTP_CLIENT: Optional[httpx.AsyncClient] = None
_HTTP2_ENABLED = True
_LOGGER = logging.getLogger(__name__)


def _clean_base_url(url: str) -> str:
    url = (url or "").strip()
    if url.endswith("/"):
        return url[:-1]
    return url


def get_api_key() -> str:
    return (
        ps_get_str("api_key", env=("GEMINI_API_KEY", "GOOGLE_API_KEY"), default="")
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
        or ""
    )


def get_model() -> str:
    return (
        ps_get_str("model", env="GEMINI_MODEL", default="gemini-2.5-flash")
        or "gemini-2.5-flash"
    )


def get_base_url() -> str:
    default = "https://generativelanguage.googleapis.com"
    return _clean_base_url(
        ps_get_str("base_url", env="GEMINI_BASE_URL", default=default) or default
    )


def get_timeout_seconds() -> float:
    raw = ps_get_float("timeout_seconds", env="GEMINI_TIMEOUT_SECONDS", default=30.0)
    try:
        return min(30.0, max(1.0, float(raw or 30.0)))
    except Exception:
        return 30.0


def _is_gemini3(model: str) -> bool:
    return "gemini-3" in (model or "").lower()


def _get_thinking_level() -> Optional[str]:
    level = ps_get_str("thinking_level", env="GEMINI_THINKING_LEVEL", default=None)
    if not level:
        return None
    normalized = level.strip().lower()
    allowed = {"minimal", "low", "medium", "high"}
    return normalized if normalized in allowed else None


def build_headers(api_key: str) -> Dict[str, str]:
    return {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }


def build_limits() -> httpx.Limits:
    return httpx.Limits(
        max_keepalive_connections=10,
        max_connections=20,
    )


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


def _extract_text(resp_json: Dict[str, Any]) -> str:
    candidates = resp_json.get("candidates") or []
    if not candidates:
        return ""
    first = candidates[0] or {}
    content = first.get("content") or {}
    parts = content.get("parts") or []
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
    return "\n".join([t for t in texts if isinstance(t, str)]).strip()


def _provider_error_code(resp: httpx.Response) -> str | None:
    try:
        data = resp.json()
        if isinstance(data, dict):
            error = data.get("error")
            if isinstance(error, dict):
                code = error.get("status") or error.get("code")
                if code is not None:
                    return str(code)
    except Exception:
        pass
    return None


def _failure_for_status(
    status: int, *, provider_code: str | None = None
) -> TranscriptionFailure:
    if status == 401:
        return TranscriptionFailure.create(
            FailureCategory.AUTHENTICATION,
            FailureCode.AUTHENTICATION_FAILED,
            "Gemini 身份验证失败",
            retryable=False,
            http_status=status,
            provider_code=provider_code,
        )
    if status == 403:
        return TranscriptionFailure.create(
            FailureCategory.AUTHORIZATION,
            FailureCode.PERMISSION_DENIED,
            "Gemini 没有访问权限",
            retryable=False,
            http_status=status,
            provider_code=provider_code,
        )
    if status == 408:
        return TranscriptionFailure.create(
            FailureCategory.TIMEOUT,
            FailureCode.TIMED_OUT,
            "Gemini 请求超时",
            retryable=True,
            http_status=status,
            provider_code=provider_code,
        )
    if status == 429:
        return TranscriptionFailure.create(
            FailureCategory.RATE_LIMIT,
            FailureCode.RATE_LIMITED,
            "Gemini 请求过于频繁",
            retryable=True,
            http_status=status,
            provider_code=provider_code,
        )
    if status >= 500:
        return TranscriptionFailure.create(
            FailureCategory.HTTP,
            FailureCode.UPSTREAM_UNAVAILABLE,
            "Gemini 服务暂时不可用",
            retryable=True,
            http_status=status,
            provider_code=provider_code,
        )
    return TranscriptionFailure.create(
        FailureCategory.HTTP,
        FailureCode.HTTP_ERROR,
        "Gemini 请求失败",
        retryable=False,
        http_status=status,
        provider_code=provider_code,
    )


def _failure_for_exception(exc: BaseException) -> TranscriptionFailure:
    if isinstance(exc, httpx.TimeoutException):
        return TranscriptionFailure.create(
            FailureCategory.TIMEOUT,
            FailureCode.TIMED_OUT,
            "Gemini 请求超时",
            retryable=True,
        )
    if isinstance(exc, (httpx.ConnectError, httpx.NetworkError, OSError)):
        return TranscriptionFailure.create(
            FailureCategory.CONNECTION,
            FailureCode.CONNECT_FAILED,
            "无法连接 Gemini 服务",
            retryable=True,
        )
    if isinstance(exc, httpx.ProtocolError):
        return TranscriptionFailure.create(
            FailureCategory.PROTOCOL,
            FailureCode.PROTOCOL_ERROR,
            "Gemini 通信协议错误",
            retryable=True,
        )
    return TranscriptionFailure.create(
        FailureCategory.INTERNAL,
        FailureCode.INTERNAL_ERROR,
        "Gemini 转录处理失败",
        retryable=False,
    )


def _transport_metadata(status: int, http2: bool, attempts: int) -> dict[str, Any]:
    return {
        "provider": "gemini",
        "http_status": status or None,
        "http2": http2,
        "attempt_count": attempts,
    }


def _build_request_body(
    payload_mime: str,
    audio_b64: str,
    prompt_text: str,
    model: str,
) -> Dict[str, Any]:
    parts = []
    text_prompt = prompt_text.strip() or "Generate a transcript of the speech."
    parts.append({"text": text_prompt})
    parts.append(
        {
            "inlineData": {
                "mimeType": payload_mime,
                "data": audio_b64,
            }
        }
    )

    request: Dict[str, Any] = {"contents": [{"role": "user", "parts": parts}]}

    generation_config: Dict[str, Any] = {}
    temperature = ps_get_float(
        "temperature", env="TRANSCRIBE_TEMPERATURE", default=None
    )
    if temperature is not None:
        generation_config["temperature"] = float(temperature)

    # Only send thinking_level for Gemini 3 series models.
    if _is_gemini3(model):
        thinking_level = _get_thinking_level()
        if thinking_level:
            generation_config["thinkingConfig"] = {"thinkingLevel": thinking_level}

    if generation_config:
        request["generationConfig"] = generation_config

    return request


def build_request_body_from_projection(
    payload_mime: str,
    audio_b64: str,
    model: str,
    projection: BackendProjection,
    *,
    fallback_prompt: str = "",
) -> Dict[str, Any]:
    """Build a Gemini request from a typed backend projection.

    Only the profile's ``prompt`` field is a Gemini transport input.  Report
    metadata such as ``mapping`` and ``response_contract`` remains local and is
    deliberately not copied into the upstream JSON body.
    """
    prompt = projection.payload.get("prompt", fallback_prompt)
    if not isinstance(prompt, str):
        raise TypeError("Gemini projection prompt must be a string")
    return _build_request_body(payload_mime, audio_b64, prompt, model)


async def transcribe_with_retries(
    payload_buf: io.BytesIO,
    payload_mime: str,
    task_id: str,
    time_start: float,
    record_stop: float,
    max_retries: int,
    base_delay: float,
    projection: BackendProjection | None = None,
) -> TranscriptionResult:
    """Send audio to Gemini and return one structured terminal outcome."""
    api_key = get_api_key()
    if not api_key:
        completed = time.time()
        return TranscriptionResult.failure(
            TranscriptionFailure.create(
                FailureCategory.CONFIGURATION,
                FailureCode.MISSING_CREDENTIAL,
                "Gemini API 密钥未配置",
                retryable=False,
            ),
            TranscriptionTiming.from_wall_clock(time_start, None, completed),
            transport=_transport_metadata(0, False, 0),
        )

    model = get_model()
    try:
        base_url = get_base_url()
        url = f"{base_url}/v1beta/models/{model}:generateContent"
        audio_b64 = _encode_audio(payload_buf)
        if not audio_b64:
            completed = time.time()
            return TranscriptionResult.failure(
                TranscriptionFailure.create(
                    FailureCategory.INPUT,
                    FailureCode.INVALID_INPUT,
                    "没有可转录的音频数据",
                    retryable=False,
                ),
                TranscriptionTiming.from_wall_clock(time_start, None, completed),
                transport=_transport_metadata(0, False, 0),
            )
        prompt_text = ps_get_prompt()
        if projection is None:
            request_body = _build_request_body(
                payload_mime, audio_b64, prompt_text, model
            )
        else:
            request_body = build_request_body_from_projection(
                payload_mime,
                audio_b64,
                model,
                projection,
                fallback_prompt=prompt_text,
            )
        headers = build_headers(api_key)
    except Exception as exc:
        completed = time.time()
        _LOGGER.error(
            "Gemini 请求准备失败 exception_type=%s",
            type(exc).__name__,
            exc_info=True,
        )
        return TranscriptionResult.failure(
            TranscriptionFailure.create(
                FailureCategory.INTERNAL,
                FailureCode.INTERNAL_ERROR,
                "Gemini 转录请求准备失败",
                retryable=False,
            ),
            TranscriptionTiming.from_wall_clock(time_start, None, completed),
            transport=_transport_metadata(0, False, 0),
        )

    client = get_http_client()
    last_status = 0
    http2_flag = False
    last_failure: TranscriptionFailure | None = None
    last_submitted: float | None = None
    attempts = 0

    limit = attempt_limit(max_retries)
    for attempt in range(limit):
        t_submit = time.time()
        last_submitted = t_submit
        attempts = attempt + 1
        try:
            resp = await client.post(url, headers=headers, json=request_body)
            last_status = resp.status_code
            http2_flag = resp.http_version == "HTTP/2"
            if resp.status_code == 200:
                t_complete = time.time()
                timing = TranscriptionTiming.from_wall_clock(
                    time_start, t_submit, t_complete
                )
                metadata = _transport_metadata(last_status, http2_flag, attempts)
                try:
                    data = resp.json()
                except (ValueError, TypeError):
                    return TranscriptionResult.failure(
                        TranscriptionFailure.create(
                            FailureCategory.RESPONSE,
                            FailureCode.RESPONSE_PARSE_ERROR,
                            "Gemini 返回了无法解析的响应",
                            retryable=False,
                            http_status=last_status,
                        ),
                        timing,
                        transport=metadata,
                    )
                candidates = data.get("candidates") if isinstance(data, dict) else None
                first = (
                    candidates[0]
                    if isinstance(candidates, list) and candidates
                    else None
                )
                content = first.get("content") if isinstance(first, dict) else None
                parts = content.get("parts") if isinstance(content, dict) else None
                if not isinstance(parts, list):
                    return TranscriptionResult.failure(
                        TranscriptionFailure.create(
                            FailureCategory.RESPONSE,
                            FailureCode.RESPONSE_PARSE_ERROR,
                            "Gemini 响应缺少转录结果",
                            retryable=False,
                            http_status=last_status,
                        ),
                        timing,
                        transport=metadata,
                    )
                text_out = _extract_text(data)
                return TranscriptionResult.success(
                    text_out,
                    timing,
                    transport=metadata,
                )

            last_failure = _failure_for_status(
                last_status, provider_code=_provider_error_code(resp)
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive network handling
            last_failure = _failure_for_exception(exc)
            last_status = 0
            log = (
                _LOGGER.debug
                if can_retry(attempt, limit, retryable=last_failure.retryable)
                else _LOGGER.error
            )
            log(
                "Gemini request attempt failed attempt=%d/%d exception_type=%s",
                attempts,
                limit,
                type(exc).__name__,
                exc_info=True,
            )
        t_complete = time.time()

        if can_retry(attempt, limit, retryable=last_failure.retryable):
            await asyncio.sleep(base_delay * (2**attempt))
            continue

        return TranscriptionResult.failure(
            last_failure,
            TranscriptionTiming.from_wall_clock(time_start, t_submit, t_complete),
            transport=_transport_metadata(last_status, http2_flag, attempts),
        )

    completed = time.time()
    return TranscriptionResult.failure(
        last_failure
        or TranscriptionFailure.create(
            FailureCategory.INTERNAL,
            FailureCode.INTERNAL_ERROR,
            "Gemini 转录处理失败",
            retryable=False,
        ),
        TranscriptionTiming.from_wall_clock(time_start, last_submitted, completed),
        transport=_transport_metadata(last_status, http2_flag, attempts),
    )
