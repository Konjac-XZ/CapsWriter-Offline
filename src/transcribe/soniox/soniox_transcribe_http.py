import asyncio
import atexit
import io
import logging
import os
import random
import time
from dataclasses import dataclass

import httpx

from src.provider.domain import (
    CancellationReason,
    FailureCategory,
    FailureCode,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.provider.provider_settings import (
    get_bool as ps_get_bool,
)
from src.provider.provider_settings import (
    get_prompt as ps_get_prompt,
)
from src.provider.provider_settings import (
    get_str as ps_get_str,
)
from src.transcribe.contracts import PreparedRequestExtensions
from src.transcribe.failures import classify_http_status, transport_failure
from src.transcribe.provider_profiles.soniox import (
    SONIOX_ASYNC_PROFILE_ID,
    get_soniox_projection_payload,
)
from src.transcribe.retry import attempt_limit, can_retry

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
    logger.debug("Soniox REST 持久连接已建立")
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
        logger.debug("Soniox REST 持久连接已关闭")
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
            "Soniox REST 创建请求返回 HTTP 错误",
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


@dataclass(slots=True)
class _RestJob:
    """Resume a known remote job. Retrying a read must never resubmit audio."""

    file_id: str | None = None
    transcription_id: str | None = None
    submitted: float | None = None
    deadline: float | None = None
    completed: bool = False

    async def advance(
        self,
        client: httpx.AsyncClient,
        payload: io.BytesIO,
        mime: str,
        task_id: str,
        extensions: PreparedRequestExtensions | None,
    ) -> tuple[str, int]:
        if self.file_id is None:
            self.file_id, status = await _upload_audio_file(client, payload, mime)
            if not self.file_id:
                return "", status

        if self.transcription_id is None:
            self.submitted = time.time()
            self.transcription_id, status, _ = await _create_transcription(
                client, self.file_id, task_id, extensions
            )
            if not self.transcription_id:
                return "", status
            timeout = float(os.getenv("SONIOX_POLL_TIMEOUT", "25"))
            self.deadline = asyncio.get_running_loop().time() + timeout

        interval = 0.25
        async with asyncio.timeout_at(self.deadline):
            while not self.completed:
                state, status, _ = await _get_transcription_status(
                    client, self.transcription_id
                )
                if status >= 400:
                    return "", status
                if state == "error":
                    raise _ProviderJobError("job_error")
                if state == "completed":
                    self.completed = True
                    break
                await asyncio.sleep(interval)
                interval = min(1.0, interval * 1.2)
            return await _get_transcript_text(client, self.transcription_id)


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
    job = _RestJob()
    limit = attempt_limit(max_retries)
    for attempt in range(limit):
        try:
            # Backoff and reconnect after creation also consume the poll budget.
            async with asyncio.timeout_at(job.deadline):
                if attempt:
                    await asyncio.sleep(
                        base_delay * (2 ** (attempt - 1)) + random.uniform(0, 0.1)
                    )
                    await close_http_client()
                client = await get_http_client()
                text, status = await job.advance(
                    client, payload_buf, payload_mime, task_id, extensions
                )
            t_complete = time.time()
            if status < 400:
                return TranscriptionResult.success(
                    text,
                    TranscriptionTiming.from_wall_clock(
                        time_start, job.submitted, t_complete
                    ),
                    transport={"http2": _HTTP2_ENABLED, "http_status": status},
                )
            last_result = _http_failed(time_start, job.submitted, t_complete, status)
        except asyncio.CancelledError:
            t_complete = time.time()
            return TranscriptionResult.cancelled(
                CancellationReason.INPUT_CANCELLED,
                TranscriptionTiming.from_wall_clock(
                    time_start, job.submitted, t_complete
                ),
                transport={"http2": _HTTP2_ENABLED},
            )
        except ValueError as exc:
            t_complete = time.time()
            logger.exception("Soniox REST 拒绝了本地请求输入")
            return _failed(
                time_start,
                job.submitted,
                t_complete,
                FailureCategory.INPUT,
                FailureCode.INVALID_INPUT,
                retryable=False,
                provider_code=type(exc).__name__,
            )
        except _ResponseParseError as exc:
            t_complete = time.time()
            logger.exception("Soniox REST 返回了无效响应")
            return _failed(
                time_start,
                job.submitted,
                t_complete,
                FailureCategory.RESPONSE,
                FailureCode.RESPONSE_PARSE_ERROR,
                retryable=False,
                provider_code=type(exc).__name__,
            )
        except _ProviderJobError as exc:
            t_complete = time.time()
            logger.exception("Soniox REST 转录任务失败")
            return _failed(
                time_start,
                job.submitted,
                t_complete,
                FailureCategory.PROVIDER,
                FailureCode.PROVIDER_ERROR,
                retryable=False,
                provider_code=exc.provider_code,
            )
        except (httpx.TransportError, OSError) as exc:
            t_complete = time.time()
            logger.exception(
                "Soniox REST 传输尝试失败",
                extra={"attempt": attempt + 1, "max_retries": max_retries},
            )
            last_result = TranscriptionResult.failure(
                transport_failure(exc),
                TranscriptionTiming.from_wall_clock(
                    time_start, job.submitted, t_complete
                ),
                transport={"http2": _HTTP2_ENABLED},
            )
        except RuntimeError as exc:
            t_complete = time.time()
            logger.exception("Soniox REST 配置失败")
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
            logger.exception("Soniox REST 转录发生意外错误")
            return _failed(
                time_start,
                job.submitted,
                t_complete,
                FailureCategory.INTERNAL,
                FailureCode.INTERNAL_ERROR,
                retryable=False,
                provider_code=type(exc).__name__,
            )

        failure = last_result.failure
        if failure is None or not can_retry(
            attempt, limit, retryable=failure.retryable
        ):
            return last_result
        if (
            job.deadline is not None
            and asyncio.get_running_loop().time() >= job.deadline
        ):
            return last_result

    raise AssertionError("attempt_limit must allow at least one request")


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
        TranscriptionTiming.from_wall_clock(started, submitted, completed),
        transport={"http2": _HTTP2_ENABLED, "http_status": http_status},
    )


def _http_failed(
    started: float,
    submitted: float | None,
    completed: float,
    status: int,
) -> TranscriptionResult:
    category, code, retryable = classify_http_status(status)
    return _failed(
        started,
        submitted,
        completed,
        category,
        code,
        retryable=retryable,
        http_status=status,
    )
