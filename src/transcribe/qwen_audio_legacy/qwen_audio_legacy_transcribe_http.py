"""Qwen Audio Legacy final-file integration."""

import atexit
import base64
import io
import logging
import random
import time
from dataclasses import replace
from typing import Any, Dict, Mapping

import httpx

from src.infra.cosmic import console
from src.infra.runtime_logging import log_exception
from src.provider.domain import (
    FailureCategory,
    FailureCode,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.transcribe.qwen_audio_legacy import settings
from src.transcribe.qwen_audio_legacy.response_parser import (
    extract_transcript,
    payload_preview,
    sdk_response_preview,
)
from src.transcribe.qwen_audio_legacy.sdk_transport import (
    TransportAttempt,
    send_with_sdk,
)
from src.transcribe.qwen_audio_legacy.settings import (
    build_headers,
    build_limits,
    build_messages,
    build_request_body,
    candidate_endpoints,
    bool_from_env,
    clean_str,
    ext_for_mime,
    get_timeout_seconds,
    guess_audio_format,
    should_reuse_http_client,
    should_show_debug_logs,
    should_use_http2,
    use_sdk,
)


_HTTP_CLIENT: httpx.AsyncClient | None = None
_HTTP2_ENABLED: bool = False
_REQUEST_SEQ: int = 0
_LOGGER = logging.getLogger("capswriter.transcribe.qwen_audio_legacy.http")

# Backward-compatible aliases for existing ad hoc imports/tests.
get_api_base = settings.get_api_base
get_api_key = settings.get_api_key
get_context_text = settings.get_context_text
get_enable_itn = settings.get_enable_itn
get_enable_lid = settings.get_enable_lid
get_language = settings.get_language
get_model = settings.get_model
get_response_format = settings.get_response_format
get_result_format = settings.get_result_format
get_incremental_results_enabled = settings.get_incremental_results_enabled
get_stream_enabled = settings.get_stream_enabled

_bool_from_env = bool_from_env
_build_messages = build_messages
_build_request_body = build_request_body
_candidate_endpoints = candidate_endpoints
_clean_str = clean_str
_ext_for_mime = ext_for_mime
_extract_transcript = extract_transcript
_guess_audio_format = guess_audio_format
_payload_preview = payload_preview
_sdk_response_preview = sdk_response_preview
_use_sdk = use_sdk


def _next_request_id() -> str:
    global _REQUEST_SEQ
    _REQUEST_SEQ += 1
    return f"dash-{_REQUEST_SEQ:05d}"


def _client_label(client: httpx.AsyncClient | None) -> str:
    if client is None:
        return "none"
    if _HTTP_CLIENT is client:
        return f"shared#{id(client)}"
    return f"oneshot#{id(client)}"


def _log_request_event(
    request_id: str,
    event: str,
    *,
    client: httpx.AsyncClient | None = None,
    endpoint: str | None = None,
    attempt: int | None = None,
    status: int | None = None,
    elapsed_ms: float | None = None,
    detail: str | None = None,
) -> None:
    if not should_show_debug_logs():
        return

    parts = [f"[qwen-audio-legacy:{request_id}]", event]
    if attempt is not None:
        parts.append(f"attempt={attempt}")
    if client is not None:
        parts.append(f"client={_client_label(client)}")
    parts.append(f"reuse={should_reuse_http_client()}")
    parts.append(f"http2={_HTTP2_ENABLED}")
    if status is not None:
        parts.append(f"status={status}")
    if elapsed_ms is not None:
        parts.append(f"elapsed_ms={elapsed_ms:.1f}")
    if endpoint:
        parts.append(f"endpoint={endpoint}")
    if detail:
        parts.append(f"detail={detail}")
    console.print(" ".join(parts), style="bright_black")


async def close_http_client(reason: str = "manual") -> None:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None:
        return
    try:
        if should_show_debug_logs():
            console.print(f"qwen-audio-legacy persistent session closed: {reason}")
    except Exception:
        pass
    try:
        await _HTTP_CLIENT.aclose()
    except Exception:
        pass
    _HTTP_CLIENT = None


async def get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT, _HTTP2_ENABLED
    reuse_client = should_reuse_http_client()
    if reuse_client and _HTTP_CLIENT is not None:
        return _HTTP_CLIENT
    http2 = should_use_http2()
    _HTTP2_ENABLED = http2
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(get_timeout_seconds()),
        headers=build_headers(),
        http2=http2,
        limits=build_limits(),
    )
    if reuse_client:
        _HTTP_CLIENT = client
        try:
            if should_show_debug_logs():
                console.print(
                    "qwen-audio-legacy persistent session ready; "
                    f"HTTP/2={'ON' if http2 else 'OFF'}"
                )
        except Exception:
            pass
    else:
        try:
            if should_show_debug_logs():
                console.print(
                    "qwen-audio-legacy one-shot session mode; "
                    f"HTTP/2={'ON' if http2 else 'OFF'}",
                    style="bright_yellow",
                )
        except Exception:
            pass
    return client


def _atexit_close_client() -> None:
    client = globals().get("_HTTP_CLIENT")
    if client is None:
        return
    try:
        loop = None
        import asyncio

        try:
            loop = asyncio.get_event_loop()
        except Exception:
            loop = None
        try:
            if should_show_debug_logs():
                console.print("qwen-audio-legacy persistent session closed: atexit")
        except Exception:
            pass
        if loop and loop.is_running():
            try:
                loop.create_task(client.aclose())
            except Exception:
                pass
        elif loop and not loop.is_closed():
            try:
                loop.run_until_complete(client.aclose())
            except Exception:
                pass
    except Exception:
        pass


def _decode_audio_payload(payload_buf: io.BytesIO) -> tuple[str, dict[str, Any]]:
    try:
        payload_buf.seek(0)
    except Exception:
        pass
    audio_bytes = payload_buf.read()
    encoded = base64.b64encode(audio_bytes).decode("ascii")
    meta = {
        "bytes": len(audio_bytes),
        "preview": audio_bytes[:16].hex(),
    }
    return encoded, meta


def _should_retry(status_code: int) -> bool:
    return status_code >= 500 or status_code in (408, 409, 429, 499)


async def _send_once(
    client: httpx.AsyncClient,
    payload_buf: io.BytesIO,
    payload_mime: str,
    request_id: str,
    attempt: int,
    projection: Mapping[str, Any] | None = None,
) -> TransportAttempt:
    encoded_audio, _ = _decode_audio_payload(payload_buf)
    audio_format = guess_audio_format(payload_mime)
    request_body = build_request_body(encoded_audio, audio_format, projection)
    endpoints = candidate_endpoints()
    last_status = 0
    last_error = None
    t_complete = time.time()

    for endpoint in endpoints:
        t0 = time.time()
        _log_request_event(
            request_id, "post_begin", client=client, endpoint=endpoint, attempt=attempt
        )
        try:
            response = await client.post(endpoint, json=request_body)
        except Exception as exc:
            _log_request_event(
                request_id,
                "post_exception",
                client=client,
                endpoint=endpoint,
                attempt=attempt,
                elapsed_ms=(time.time() - t0) * 1000,
                detail=f"{exc.__class__.__name__}: {exc}",
            )
            last_error = str(exc)
            continue
        t_complete = time.time()
        last_status = response.status_code
        _log_request_event(
            request_id,
            "post_done",
            client=client,
            endpoint=endpoint,
            attempt=attempt,
            status=response.status_code,
            elapsed_ms=(t_complete - t0) * 1000,
        )
        if response.status_code >= 400:
            try:
                err_text = response.text
            except Exception:
                err_text = ""
            last_error = err_text or f"HTTP {response.status_code}"
            if response.status_code in (404, 405):
                continue
        else:
            try:
                payload_data = response.json()
            except Exception:
                payload_data = response.text
            transcript, meta = extract_transcript(payload_data)
            meta["qwen_audio_legacy_endpoint"] = endpoint
            return TransportAttempt(
                transcript, response.status_code, t_complete, meta, None
            )
    return TransportAttempt(
        "",
        last_status,
        t_complete,
        {},
        last_error,
    )


async def _send_with_sdk(
    payload_buf: io.BytesIO,
    payload_mime: str,
    projection: Mapping[str, Any] | None = None,
) -> TransportAttempt:
    return await send_with_sdk(payload_buf, payload_mime, projection)


async def transcribe_with_retries(
    payload_buf: io.BytesIO,
    payload_mime: str,
    task_id: str,
    time_start: float,
    record_stop: float,
    max_retries: int,
    base_delay: float,
    *,
    projection: Mapping[str, Any] | None = None,
) -> TranscriptionResult:
    from httpx import (
        ConnectError,
        ConnectTimeout,
        HTTPError,
        ReadTimeout,
        RemoteProtocolError,
    )

    text_result = ""
    status_code = 0
    t_submit = time.time()
    t_complete = t_submit
    transport_meta: Dict[str, Any] = {"http2": _HTTP2_ENABLED}
    last_error: str | None = None
    last_exception: Exception | None = None

    if not get_api_key():
        return TranscriptionResult.failure(
            TranscriptionFailure.create(
                FailureCategory.CONFIGURATION,
                FailureCode.MISSING_CREDENTIAL,
                "Qwen Audio Legacy API key 未配置",
                retryable=False,
            ),
            TranscriptionTiming(time_start, None, t_submit),
            transport=transport_meta,
        )

    prefer_sdk = use_sdk()
    for attempt in range(max(1, max_retries)):
        last_exception = None
        if attempt > 0:
            try:
                await close_http_client(reason=f"retry:{attempt}")
            except Exception:
                pass
        client = None
        close_after_request = False
        request_id = _next_request_id()
        try:
            t_submit = time.time()
            if prefer_sdk:
                _log_request_event(
                    request_id,
                    "sdk_begin",
                    attempt=attempt + 1,
                    detail=f"task_id={task_id} mime={payload_mime}",
                )
                attempt_result = await send_with_sdk(
                    payload_buf, payload_mime, projection
                )
            else:
                client = await get_http_client()
                close_after_request = not should_reuse_http_client()
                _log_request_event(
                    request_id,
                    "dispatch",
                    client=client,
                    attempt=attempt + 1,
                    detail=f"task_id={task_id} mime={payload_mime}",
                )
                attempt_result = await _send_once(
                    client,
                    payload_buf,
                    payload_mime,
                    request_id,
                    attempt + 1,
                    projection,
                )
            text_result = attempt_result.text
            status_code = attempt_result.status
            t_complete = attempt_result.completed_at
            meta = attempt_result.metadata
            err_text = attempt_result.error
            transport_meta = {"http2": _HTTP2_ENABLED, **meta}
            last_error = err_text
            if err_text and _should_retry(status_code):
                if (
                    prefer_sdk
                    and isinstance(meta, dict)
                    and meta.get("qwen_audio_legacy_sdk_import_error")
                ):
                    import_error = str(meta.get("qwen_audio_legacy_sdk_import_error"))
                    _log_request_event(
                        request_id,
                        "sdk_unavailable",
                        client=client,
                        attempt=attempt + 1,
                        status=status_code,
                        detail=import_error,
                    )
                    client = await get_http_client()
                    close_after_request = not should_reuse_http_client()
                    attempt_result = await _send_once(
                        client,
                        payload_buf,
                        payload_mime,
                        request_id,
                        attempt + 1,
                        projection,
                    )
                    text_result = attempt_result.text
                    status_code = attempt_result.status
                    t_complete = attempt_result.completed_at
                    meta = attempt_result.metadata
                    err_text = attempt_result.error
                    meta["qwen_audio_legacy_sdk_import_error"] = import_error
                    meta["qwen_audio_legacy_sdk_fallback"] = "http"
                    transport_meta = {"http2": _HTTP2_ENABLED, **meta}
                    last_error = err_text
                if err_text and _should_retry(status_code):
                    raise HTTPError(err_text)
            success_detail = f"text_len={len(text_result)}"
            if isinstance(meta, dict) and meta.get("debug_build"):
                success_detail += f" build={meta.get('debug_build')}"
            if isinstance(meta, dict) and meta.get("raw_status") is not None:
                success_detail += f" raw_status={meta.get('raw_status')}"
            if err_text:
                err_preview = " ".join(str(err_text).split())
                if len(err_preview) > 220:
                    err_preview = err_preview[:220] + "..."
                success_detail += f" err={err_preview}"
            _log_request_event(
                request_id,
                "success",
                client=client,
                endpoint=(
                    meta.get("qwen_audio_legacy_endpoint")
                    if isinstance(meta, dict)
                    else None
                ),
                attempt=attempt + 1,
                status=status_code,
                elapsed_ms=(t_complete - t_submit) * 1000,
                detail=success_detail,
            )
            if (
                not text_result
                and isinstance(meta, dict)
                and meta.get("qwen_audio_legacy_payload_preview")
            ):
                _log_request_event(
                    request_id,
                    "empty_payload",
                    client=client,
                    endpoint=meta.get("qwen_audio_legacy_endpoint"),
                    attempt=attempt + 1,
                    status=status_code,
                    detail=str(meta.get("qwen_audio_legacy_payload_preview")),
                )
            break
        except (
            ReadTimeout,
            ConnectTimeout,
            ConnectError,
            RemoteProtocolError,
            HTTPError,
            OSError,
        ) as exc:
            t_complete = time.time()
            last_exception = exc
            _log_request_event(
                request_id,
                "exception",
                client=client,
                attempt=attempt + 1,
                status=status_code or None,
                elapsed_ms=(t_complete - t_submit) * 1000,
                detail=f"{exc.__class__.__name__}: {exc}",
            )
            try:
                console.print(
                    "qwen-audio-legacy network issue "
                    f"(attempt {attempt + 1}/{max_retries}): {exc}",
                    style="bright_yellow",
                )
            except Exception:
                pass
        finally:
            if not prefer_sdk and close_after_request and client is not None:
                _log_request_event(
                    request_id, "client_close", client=client, attempt=attempt + 1
                )
                try:
                    await client.aclose()
                except Exception:
                    pass
        if attempt + 1 >= max(1, max_retries):
            try:
                console.print(
                    "qwen-audio-legacy reached max retry count",
                    style="bright_red",
                )
            except Exception:
                pass
            break
        delay = base_delay * (2**attempt) + random.uniform(0.0, 0.1)
        import asyncio

        await asyncio.sleep(delay)

    if not text_result:
        try:
            level = (
                "bright_yellow" if status_code and status_code < 500 else "bright_red"
            )
            console.print(
                f"qwen-audio-legacy returned empty transcript (status={status_code}).",
                style=level,
            )
        except Exception:
            pass
    timing = TranscriptionTiming(time_start, t_submit, t_complete)
    if text_result:
        return TranscriptionResult.success(
            text_result,
            timing,
            transport=transport_meta,
        )
    if last_exception is not None:
        event_id = log_exception(
            _LOGGER,
            "ERROR",
            "transcription.request_failed",
            "Qwen Audio Legacy transcription request failed",
            last_exception,
            provider_id="qwen-audio-legacy",
        )
        failure = replace(
            _failure_from_exception(last_exception, status_code),
            event_id=event_id,
        )
    elif 200 <= status_code < 300 and last_error is None:
        failure = TranscriptionFailure.create(
            FailureCategory.RESPONSE,
            FailureCode.RESPONSE_PARSE_ERROR,
            "Qwen Audio Legacy 返回了无法解析的识别结果",
            retryable=False,
            http_status=status_code,
        )
    else:
        failure = _failure_from_status(status_code)
    return TranscriptionResult.failure(failure, timing, transport=transport_meta)


def _failure_from_exception(exc: Exception, status: int) -> TranscriptionFailure:
    if isinstance(exc, (httpx.ReadTimeout, httpx.ConnectTimeout)):
        category, code, retryable = (
            FailureCategory.TIMEOUT,
            FailureCode.TIMED_OUT,
            True,
        )
    elif isinstance(exc, (httpx.ConnectError, OSError)):
        category, code, retryable = (
            FailureCategory.CONNECTION,
            FailureCode.CONNECT_FAILED,
            True,
        )
    elif isinstance(exc, httpx.RemoteProtocolError):
        category, code, retryable = (
            FailureCategory.PROTOCOL,
            FailureCode.PROTOCOL_ERROR,
            True,
        )
    else:
        return _failure_from_status(status)
    return TranscriptionFailure.create(
        category,
        code,
        "Qwen Audio Legacy 转录服务连接失败",
        retryable=retryable,
        http_status=status or None,
    )


def _failure_from_status(status: int) -> TranscriptionFailure:
    if status == 401:
        category, code, retryable = (
            FailureCategory.AUTHENTICATION,
            FailureCode.AUTHENTICATION_FAILED,
            False,
        )
    elif status == 403:
        category, code, retryable = (
            FailureCategory.AUTHORIZATION,
            FailureCode.PERMISSION_DENIED,
            False,
        )
    elif status == 408:
        category, code, retryable = (
            FailureCategory.TIMEOUT,
            FailureCode.TIMED_OUT,
            True,
        )
    elif status == 429:
        category, code, retryable = (
            FailureCategory.RATE_LIMIT,
            FailureCode.RATE_LIMITED,
            True,
        )
    elif status >= 500 or status == 0:
        category, code, retryable = (
            FailureCategory.HTTP,
            FailureCode.UPSTREAM_UNAVAILABLE,
            True,
        )
    else:
        category, code, retryable = (
            FailureCategory.HTTP,
            FailureCode.HTTP_ERROR,
            False,
        )
    return TranscriptionFailure.create(
        category,
        code,
        "Qwen Audio Legacy 转录服务请求失败",
        retryable=retryable,
        http_status=status or None,
    )


def http2_enabled() -> bool:
    return _HTTP2_ENABLED


atexit.register(_atexit_close_client)
