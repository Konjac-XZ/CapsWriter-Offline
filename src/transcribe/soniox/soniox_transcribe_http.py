import atexit
import asyncio
import io
import logging
import os
import random
import time

import httpx

from src.infra.cosmic import console
from src.provider.domain import (
    CancellationReason,
    FailureCategory,
    FailureCode,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.provider.provider_settings import (
    get_str as ps_get_str,
    get_bool as ps_get_bool,
    get_prompt as ps_get_prompt,
)
from src.transcribe.contracts import PreparedRequestExtensions
from src.transcribe.provider_profiles.soniox import (
    SONIOX_ASYNC_PROFILE_ID,
    get_soniox_projection_payload,
)


logger = logging.getLogger("capswriter.transcribe.soniox.http")


class _ResponseParseError(Exception):
    pass


class _ProviderJobError(Exception):
    def __init__(self, provider_code: str | None = None) -> None:
        super().__init__(provider_code or "Soniox transcription job failed")
        self.provider_code = provider_code


_HTTP_CLIENT: httpx.AsyncClient | None = None
_HTTP2_ENABLED: bool = False


def get_api_base() -> str:
    base = (
        ps_get_str("base_url", env="SONIOX_BASE_URL", default="https://api.soniox.com")
        or "https://api.soniox.com"
    )
    return base.rstrip("/")


def get_api_key() -> str:
    key = ps_get_str(
        "api_key", env=["SONIOX_API_KEY", "SONIOX_TEMP_API_KEY"], default=None
    )
    if not key:
        raise RuntimeError(
            "SONIOX_API_KEY (or SONIOX_TEMP_API_KEY) is required for provider=soniox"
        )
    return key


def get_model() -> str:
    m = ps_get_str("model", env=["SONIOX_MODEL", "TRANSCRIBE_MODEL"], default=None)
    if m:
        return m
    # Async REST model default
    return "stt-async-preview"


def get_language_hints() -> list[str] | None:
    raw = ps_get_str("language_hints", env="SONIOX_LANGUAGE_HINTS", default=None)
    if raw and raw.strip():
        parts = [p.strip() for p in raw.split(",")]
        hints = [p for p in parts if p]
        return hints or None
    one = os.getenv("OPENAI_TRANSCRIBE_LANGUAGE")
    if one and one.strip():
        return [one.strip()]
    return None


def get_context() -> str | None:
    ctx = ps_get_prompt()
    ctx = ctx.strip() if isinstance(ctx, str) else ""
    return ctx or None


def get_enable_diarization() -> bool:
    return ps_get_bool(
        "enable_diarization", env="SONIOX_ENABLE_DIARIZATION", default=False
    )


def get_enable_language_identification() -> bool:
    return ps_get_bool(
        "enable_language_identification",
        env="SONIOX_ENABLE_LANGUAGE_IDENTIFICATION",
        default=False,
    )


def build_limits() -> httpx.Limits:
    keepalive_expiry = float(os.getenv("SONIOX_KEEPALIVE_EXPIRY", "90"))
    return httpx.Limits(
        max_keepalive_connections=5,
        max_connections=10,
        keepalive_expiry=keepalive_expiry,
    )


def build_headers() -> dict:
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {get_api_key()}",
    }


async def close_http_client():
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None:
        return
    try:
        await _HTTP_CLIENT.aclose()
    except Exception:
        pass
    _HTTP_CLIENT = None


async def get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT, _HTTP2_ENABLED
    if _HTTP_CLIENT is not None:
        return _HTTP_CLIENT
    http2 = os.getenv("SONIOX_HTTP2", "1").strip() not in ("0", "false", "False")
    _HTTP2_ENABLED = http2
    _HTTP_CLIENT = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0),
        headers=build_headers(),
        http2=http2,
        limits=build_limits(),
    )
    try:
        console.print("持久连接已建立 (Soniox REST)")
    except Exception:
        pass
    return _HTTP_CLIENT


def _atexit_close_client():
    try:
        client = globals().get("_HTTP_CLIENT")
        if client is None:
            return
        try:
            import asyncio

            loop = asyncio.get_event_loop()
        except Exception:
            loop = None
        try:
            console.print("持久连接已关闭 (Soniox REST)")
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


atexit.register(_atexit_close_client)


def _guess_filename(payload_mime: str) -> str:
    if not payload_mime:
        return "mic.wav"
    m = payload_mime.lower()
    if "mpeg" in m or "mp3" in m:
        return "mic.mp3"
    if "wav" in m or "wave" in m:
        return "mic.wav"
    if "ogg" in m:
        return "mic.ogg"
    return "mic.wav"


async def _upload_audio_file(
    client: httpx.AsyncClient, payload_buf: io.BytesIO, payload_mime: str
) -> tuple[str | None, int]:
    """Upload audio bytes to Soniox Files API and return (file_id, status).

    Primary endpoint: POST /v1/files (multipart with field 'file').
    Fallbacks: /v1/files/upload_file, /v1/files/upload-file
    """
    base = get_api_base()
    endpoints = [
        f"{base}/v1/files",
        f"{base}/v1/files/upload_file",
        f"{base}/v1/files/upload-file",
    ]
    try:
        payload_buf.seek(0)
    except Exception:
        pass
    try:
        data = payload_buf.getvalue()
    except Exception:
        data = payload_buf.read()
    if not data:
        raise ValueError("Audio buffer is empty")
    fname = _guess_filename(payload_mime)
    files = {"file": (fname, data, payload_mime or "application/octet-stream")}
    last_status = 0
    for url in endpoints:
        resp = await client.post(url, files=files)
        status = resp.status_code
        if status == 404:
            last_status = status
            continue
        if status >= 400:
            return None, status
        try:
            obj = resp.json()
        except Exception as exc:
            raise _ResponseParseError("Invalid Soniox upload response") from exc
        file_id = obj.get("id") or obj.get("file_id") if isinstance(obj, dict) else None
        if not file_id:
            raise _ResponseParseError("Soniox upload response omitted file id")
        return str(file_id), status
    return None, last_status or 503


async def _create_transcription(
    client: httpx.AsyncClient,
    file_id: str,
    task_id: str | None,
    extensions: PreparedRequestExtensions | None = None,
) -> tuple[str | None, int, str | None]:
    url = f"{get_api_base()}/v1/transcriptions"
    body = build_transcription_body(file_id, task_id, extensions)

    resp = await client.post(url, json=body)
    status = resp.status_code
    if status >= 400:
        logger.warning(
            "Soniox REST create request returned HTTP error",
            extra={"http_status": status},
        )
        return None, status, None
    try:
        obj = resp.json()
    except Exception as exc:
        raise _ResponseParseError("Invalid Soniox create response") from exc
    if not isinstance(obj, dict) or not obj.get("id"):
        raise _ResponseParseError("Soniox create response omitted transcription id")
    return str(obj["id"]), status, obj.get("status")


def build_transcription_body(
    file_id: str,
    task_id: str | None,
    extensions: PreparedRequestExtensions | None = None,
) -> dict:
    """Build a Soniox async request, consuming one typed projection if present."""

    body: dict = {
        "model": get_model(),
        "file_id": file_id,
        "client_reference_id": task_id,
        "enable_speaker_diarization": get_enable_diarization(),
        "enable_language_identification": get_enable_language_identification(),
    }
    if extensions is None:
        hints = get_language_hints()
        if hints:
            body["language_hints"] = hints
        ctx = get_context()
        if ctx:
            body["context"] = ctx
    else:
        body.update(
            get_soniox_projection_payload(
                extensions,
                expected_profile_id=SONIOX_ASYNC_PROFILE_ID,
            )
        )
    return body


async def _get_transcription_status(
    client: httpx.AsyncClient, t_id: str
) -> tuple[str | None, int, str | None]:
    url = f"{get_api_base()}/v1/transcriptions/{t_id}"
    resp = await client.get(url)
    status = resp.status_code
    if status >= 400:
        return None, status, None
    try:
        obj = resp.json()
    except Exception as exc:
        raise _ResponseParseError("Invalid Soniox status response") from exc
    if not isinstance(obj, dict) or not isinstance(obj.get("status"), str):
        raise _ResponseParseError("Soniox status response omitted state")
    return obj["status"], status, obj.get("error_code")


async def _get_transcript_text(client: httpx.AsyncClient, t_id: str) -> tuple[str, int]:
    url = f"{get_api_base()}/v1/transcriptions/{t_id}/transcript"
    resp = await client.get(url)
    status = resp.status_code
    if status >= 400:
        return "", status
    try:
        obj = resp.json()
    except Exception as exc:
        raise _ResponseParseError("Invalid Soniox transcript response") from exc
    if not isinstance(obj, dict) or not isinstance(obj.get("text"), str):
        raise _ResponseParseError("Soniox transcript response omitted text")
    return obj["text"], status


async def transcribe_with_retries(
    payload_buf: io.BytesIO,
    payload_mime: str,
    task_id: str,
    time_start: float,
    record_stop: float,
    max_retries: int,
    base_delay: float,
    extensions: PreparedRequestExtensions | None = None,
) -> TranscriptionResult:
    """Soniox REST transcription flow with upload->create->poll->fetch transcript.

    Returns one typed terminal result; provider errors never become transcript text.
    """
    t_submit: float | None = None
    t_complete = time.time()
    last_result: TranscriptionResult | None = None

    from httpx import (
        ConnectError,
        ConnectTimeout,
        ReadError,
        ReadTimeout,
        RemoteProtocolError,
    )

    for attempt in range(max_retries):
        # Reset buffer
        try:
            payload_buf.seek(0)
        except Exception:
            pass

        if attempt > 0:
            try:
                await close_http_client()
            except Exception:
                pass

        try:
            client = await get_http_client()
            # 1) Upload to Soniox Files service
            file_id, up_status = await _upload_audio_file(
                client, payload_buf, payload_mime
            )
            if not file_id:
                last_result = _http_failed(time_start, t_submit, time.time(), up_status)
                if not last_result.failure or not last_result.failure.retryable:
                    return last_result
                raise _RetryableResult

            # 2) Create transcription
            t_submit = time.time()
            t_id, create_status, init_state = await _create_transcription(
                client, file_id, task_id, extensions
            )
            if not t_id:
                last_result = _http_failed(
                    time_start, t_submit, time.time(), create_status
                )
                if not last_result.failure or not last_result.failure.retryable:
                    return last_result
                raise _RetryableResult

            # 3) Poll until completed or error
            poll_start = time.time()
            polling_timeout = float(os.getenv("SONIOX_POLL_TIMEOUT", "25"))
            poll_interval = 0.25
            while True:
                state, st, _err_msg = await _get_transcription_status(client, t_id)
                if st and st >= 400:
                    last_result = _http_failed(time_start, t_submit, time.time(), st)
                    if not last_result.failure or not last_result.failure.retryable:
                        return last_result
                    raise _RetryableResult
                if state == "completed":
                    text_result, transcript_status = await _get_transcript_text(
                        client, t_id
                    )
                    t_complete = time.time()
                    if transcript_status >= 400:
                        last_result = _http_failed(
                            time_start, t_submit, t_complete, transcript_status
                        )
                        if not last_result.failure or not last_result.failure.retryable:
                            return last_result
                        raise _RetryableResult
                    return TranscriptionResult.success(
                        text_result,
                        _timing(time_start, t_submit, t_complete),
                        transport={
                            "http2": _HTTP2_ENABLED,
                            "http_status": transcript_status,
                        },
                    )
                if state == "error":
                    raise _ProviderJobError("job_error")
                if time.time() - poll_start > polling_timeout:
                    raise asyncio.TimeoutError("Soniox polling timed out")
                # backoff a bit up to ~1s
                await _sleep(poll_interval)
                poll_interval = min(1.0, poll_interval * 1.2)
        except _RetryableResult:
            pass
        except asyncio.CancelledError:
            t_complete = time.time()
            return TranscriptionResult.cancelled(
                CancellationReason.INPUT_CANCELLED,
                _timing(time_start, t_submit, t_complete),
                transport={"http2": _HTTP2_ENABLED},
            )
        except ValueError as exc:
            t_complete = time.time()
            logger.exception("Soniox REST rejected local request input")
            return _failed(
                time_start,
                t_submit,
                t_complete,
                FailureCategory.INPUT,
                FailureCode.INVALID_INPUT,
                retryable=False,
                provider_code=type(exc).__name__,
            )
        except _ResponseParseError as exc:
            t_complete = time.time()
            logger.exception("Soniox REST returned an invalid response")
            return _failed(
                time_start,
                t_submit,
                t_complete,
                FailureCategory.RESPONSE,
                FailureCode.RESPONSE_PARSE_ERROR,
                retryable=False,
                provider_code=type(exc).__name__,
            )
        except _ProviderJobError as exc:
            t_complete = time.time()
            logger.exception("Soniox REST transcription job failed")
            return _failed(
                time_start,
                t_submit,
                t_complete,
                FailureCategory.PROVIDER,
                FailureCode.PROVIDER_ERROR,
                retryable=False,
                provider_code=exc.provider_code,
            )
        except (
            ReadTimeout,
            ReadError,
            ConnectTimeout,
            ConnectError,
            RemoteProtocolError,
            OSError,
        ) as exc:
            t_complete = time.time()
            logger.exception(
                "Soniox REST transport attempt failed",
                extra={"attempt": attempt + 1, "max_retries": max_retries},
            )
            if isinstance(exc, (ReadTimeout, ConnectTimeout, asyncio.TimeoutError)):
                category, code = FailureCategory.TIMEOUT, FailureCode.TIMED_OUT
            elif isinstance(exc, RemoteProtocolError):
                category, code = FailureCategory.PROTOCOL, FailureCode.PROTOCOL_ERROR
            else:
                category, code = FailureCategory.CONNECTION, FailureCode.CONNECT_FAILED
            last_result = _failed(
                time_start,
                t_submit,
                t_complete,
                category,
                code,
                retryable=True,
                provider_code=type(exc).__name__,
            )
        except RuntimeError as exc:
            t_complete = time.time()
            logger.exception("Soniox REST configuration failed")
            missing_key = "SONIOX_API_KEY" in str(exc)
            return _failed(
                time_start,
                None,
                t_complete,
                FailureCategory.CONFIGURATION,
                (
                    FailureCode.MISSING_CREDENTIAL
                    if missing_key
                    else FailureCode.INVALID_CONFIGURATION
                ),
                retryable=False,
                provider_code=type(exc).__name__,
            )
        except Exception as exc:
            t_complete = time.time()
            logger.exception("Soniox REST unexpected transcription failure")
            return _failed(
                time_start,
                t_submit,
                t_complete,
                FailureCategory.INTERNAL,
                FailureCode.INTERNAL_ERROR,
                retryable=False,
                provider_code=type(exc).__name__,
            )

        # Retry backoff
        if attempt + 1 < max_retries:
            delay = base_delay * (2**attempt) + random.uniform(0.0, 0.1)
            await _sleep(delay)

    if last_result is not None:
        return last_result
    return _failed(
        time_start,
        t_submit,
        t_complete,
        FailureCategory.INTERNAL,
        FailureCode.INTERNAL_ERROR,
        retryable=False,
    )


class _RetryableResult(Exception):
    pass


def _timing(
    started: float, submitted: float | None, completed: float
) -> TranscriptionTiming:
    effective_start = started if started > 0 and started <= completed else completed
    if submitted is not None and not (effective_start <= submitted <= completed):
        submitted = None
    return TranscriptionTiming(effective_start, submitted, completed)


def _failed(
    started: float,
    submitted: float | None,
    completed: float,
    category: FailureCategory,
    code: FailureCode,
    *,
    retryable: bool,
    http_status: int | None = None,
    provider_code: str | None = None,
) -> TranscriptionResult:
    return TranscriptionResult.failure(
        TranscriptionFailure.create(
            category,
            code,
            "Soniox 转录失败",
            retryable=retryable,
            http_status=http_status,
            provider_code=provider_code,
        ),
        _timing(started, submitted, completed),
        transport={"http2": _HTTP2_ENABLED, "http_status": http_status},
    )


def _http_failed(
    started: float,
    submitted: float | None,
    completed: float,
    status: int,
) -> TranscriptionResult:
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
    elif status >= 500:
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
    return _failed(
        started,
        submitted,
        completed,
        category,
        code,
        retryable=retryable,
        http_status=status,
    )


async def _sleep(sec: float):
    import asyncio

    await asyncio.sleep(sec)


def http2_enabled() -> bool:
    return _HTTP2_ENABLED
