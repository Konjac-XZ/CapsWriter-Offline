import atexit
import asyncio
import io
import json
import logging
import random
import time

import httpx

from src.transcribe.failures import classify_http_status
from src.transcribe.retry import attempt_limit, can_retry
from src.provider.domain import (
    CancellationReason,
    FailureCategory,
    FailureCode,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.transcribe.contracts import PreparedRequestExtensions
from src.provider.provider_settings import (
    get_bool as ps_get_bool,
    get_float as ps_get_float,
    get_int as ps_get_int,
    get_str as ps_get_str,
)


logger = logging.getLogger("capswriter.transcribe.elevenlabs")


_HTTP_CLIENT: httpx.AsyncClient | None = None
_HTTP2_ENABLED: bool = False


def get_api_base() -> str:
    base = (
        ps_get_str("base_url", default="https://api.elevenlabs.io")
        or "https://api.elevenlabs.io"
    )
    return base.rstrip("/")


def get_api_key() -> str:
    api_key = ps_get_str("api_key", env="ELEVENLABS_API_KEY", default=None)
    if not api_key:
        raise RuntimeError(
            "ELEVENLABS_API_KEY environment variable is required for provider=elevenlabs"
        )
    return api_key


def get_model() -> str:
    model = ps_get_str("model", default=None)
    if model:
        return model
    return "scribe_v1"


def get_language_code() -> str | None:
    return ps_get_str("language_code", default=None)


def get_diarize() -> bool:
    return ps_get_bool("diarize", default=False)


def get_tag_audio_events() -> bool:
    return ps_get_bool("tag_audio_events", default=True)


def get_num_speakers() -> int | None:
    raw = ps_get_int("num_speakers", default=None)
    if raw is None:
        return None
    try:
        if raw >= 1:
            return int(raw)
    except Exception:
        return None
    return None


def get_temperature() -> float | None:
    return ps_get_float("temperature", default=None)


def build_transcription_form(
    extensions: PreparedRequestExtensions | None = None,
) -> dict[str, object]:
    """Build the multipart form from settings and typed request hints."""
    form: dict[str, object] = {
        "model_id": get_model(),
        "tag_audio_events": json.dumps(get_tag_audio_events()),
        "diarize": json.dumps(get_diarize()),
    }
    lang = get_language_code()
    if lang:
        form["language_code"] = lang
    temp = get_temperature()
    if temp is not None:
        form["temperature"] = str(float(temp))
    ns = get_num_speakers()
    if ns is not None:
        form["num_speakers"] = str(int(ns))

    if extensions is not None:
        for projection in extensions.backend_projections:
            if projection.target.profile_id.strip().lower() != "elevenlabs":
                continue
            for key, value in projection.payload.items():
                if key in {"tag_audio_events", "diarize"} and isinstance(value, bool):
                    form[key] = json.dumps(value)
                else:
                    form[key] = value
    return form


def build_limits() -> httpx.Limits:
    keepalive_expiry = ps_get_float("keepalive_expiry", default=90.0)
    if not keepalive_expiry or keepalive_expiry <= 0:
        keepalive_expiry = 90.0
    return httpx.Limits(
        max_keepalive_connections=5,
        max_connections=10,
        keepalive_expiry=keepalive_expiry,
    )


def build_headers() -> dict:
    return {
        "Accept": "application/json",
        "xi-api-key": get_api_key(),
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
    http2 = ps_get_bool("http2", default=True)
    _HTTP2_ENABLED = http2
    _HTTP_CLIENT = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0),
        headers=build_headers(),
        http2=http2,
        limits=build_limits(),
    )
    logger.debug("ElevenLabs 持久连接已建立")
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
        logger.debug("ElevenLabs 持久连接已关闭")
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


async def _do_transcribe(
    client: httpx.AsyncClient,
    url: str,
    form: dict,
    files: dict,
) -> tuple[str | None, int, float, bool]:
    resp = await client.post(url, data=form, files=files)
    t_complete = time.time()
    status = resp.status_code
    if status >= 400:
        logger.warning(
            "ElevenLabs 返回 HTTP 错误",
            extra={"http_status": status},
        )
        return None, status, t_complete, False

    # Parse JSON and normalize to simple text
    try:
        obj = resp.json()
        if isinstance(obj, dict):
            if "text" in obj and isinstance(obj["text"], str):
                text = obj["text"]
            elif "transcripts" in obj and isinstance(obj["transcripts"], (list, tuple)):
                parts = []
                for item in obj["transcripts"]:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        parts.append(item["text"])
                text = "\n".join(p for p in parts if p)
            else:
                return None, status, t_complete, True
        else:
            return None, status, t_complete, True
    except Exception:
        return None, status, t_complete, True

    return text, status, t_complete, False


def _failed(
    *,
    started: float,
    submitted: float | None,
    completed: float,
    category: FailureCategory,
    code: FailureCode,
    retryable: bool,
    http_status: int | None = None,
    provider_code: str | None = None,
) -> TranscriptionResult:
    return TranscriptionResult.failure(
        TranscriptionFailure.create(
            category,
            code,
            "ElevenLabs 转录失败",
            retryable=retryable,
            http_status=http_status,
            provider_code=provider_code,
        ),
        TranscriptionTiming.from_wall_clock(started, submitted, completed),
        transport={"http2": _HTTP2_ENABLED, "http_status": http_status},
    )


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
    """Retry wrapper for ElevenLabs synchronous STT.

    Returns one typed terminal result; errors are never returned as transcript text.
    """
    try:
        position = payload_buf.tell()
        payload_buf.seek(0, io.SEEK_END)
        payload_size = payload_buf.tell()
        payload_buf.seek(position)
    except Exception:
        payload_size = None
    if payload_size == 0:
        completed = time.time()
        return _failed(
            started=time_start,
            submitted=None,
            completed=completed,
            category=FailureCategory.INPUT,
            code=FailureCode.INVALID_INPUT,
            retryable=False,
        )

    try:
        form = build_transcription_form(extensions)
    except Exception as exc:
        completed = time.time()
        logger.exception("ElevenLabs 请求配置失败")
        missing_key = isinstance(exc, RuntimeError) and "ELEVENLABS_API_KEY" in str(exc)
        return _failed(
            started=time_start,
            submitted=None,
            completed=completed,
            category=FailureCategory.CONFIGURATION,
            code=(
                FailureCode.MISSING_CREDENTIAL
                if missing_key
                else FailureCode.INVALID_CONFIGURATION
            ),
            retryable=False,
            provider_code=type(exc).__name__,
        )

    # File field
    fname = "mic.mp3" if payload_mime == "audio/mpeg" else "mic.wav"

    t_submit: float | None = None
    t_complete = time.time()
    last_result: TranscriptionResult | None = None

    from httpx import (
        ReadTimeout,
        ReadError,
        ConnectTimeout,
        ConnectError,
        RemoteProtocolError,
    )

    limit = attempt_limit(max_retries)
    for attempt in range(limit):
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
        except Exception as exc:
            t_complete = time.time()
            logger.exception("ElevenLabs HTTP 客户端初始化失败")
            missing_key = isinstance(exc, RuntimeError) and "ELEVENLABS_API_KEY" in str(
                exc
            )
            return _failed(
                started=time_start,
                submitted=None,
                completed=t_complete,
                category=FailureCategory.CONFIGURATION,
                code=(
                    FailureCode.MISSING_CREDENTIAL
                    if missing_key
                    else FailureCode.INVALID_CONFIGURATION
                ),
                retryable=False,
                provider_code=type(exc).__name__,
            )

        files = {"file": (fname, payload_buf, payload_mime)}

        try:
            t_submit = time.time()
            text_result, status_code, t_complete, parse_error = await _do_transcribe(
                client, f"{get_api_base()}/v1/speech-to-text", form, files
            )
            if parse_error:
                return _failed(
                    started=time_start,
                    submitted=t_submit,
                    completed=t_complete,
                    category=FailureCategory.RESPONSE,
                    code=FailureCode.RESPONSE_PARSE_ERROR,
                    retryable=False,
                    http_status=status_code,
                )
            if status_code < 400:
                return TranscriptionResult.success(
                    text_result or "",
                    TranscriptionTiming.from_wall_clock(
                        time_start, t_submit, t_complete
                    ),
                    transport={"http2": _HTTP2_ENABLED, "http_status": status_code},
                )
            category, code, retryable = classify_http_status(status_code)
            last_result = _failed(
                started=time_start,
                submitted=t_submit,
                completed=t_complete,
                category=category,
                code=code,
                retryable=retryable,
                http_status=status_code,
            )
            if not retryable:
                return last_result
        except asyncio.CancelledError:
            t_complete = time.time()
            return TranscriptionResult.cancelled(
                CancellationReason.INPUT_CANCELLED,
                TranscriptionTiming.from_wall_clock(time_start, t_submit, t_complete),
                transport={"http2": _HTTP2_ENABLED},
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
                "ElevenLabs 传输尝试失败",
                extra={"attempt": attempt + 1, "max_retries": max_retries},
            )
            if isinstance(exc, (ReadTimeout, ConnectTimeout)):
                category, code = FailureCategory.TIMEOUT, FailureCode.TIMED_OUT
            elif isinstance(exc, RemoteProtocolError):
                category, code = FailureCategory.PROTOCOL, FailureCode.PROTOCOL_ERROR
            else:
                category, code = FailureCategory.CONNECTION, FailureCode.CONNECT_FAILED
            last_result = _failed(
                started=time_start,
                submitted=t_submit,
                completed=t_complete,
                category=category,
                code=code,
                retryable=True,
                provider_code=type(exc).__name__,
            )
            try:
                await close_http_client()
            except Exception:
                pass
        except Exception as exc:
            t_complete = time.time()
            logger.exception("ElevenLabs 转录发生意外错误")
            return _failed(
                started=time_start,
                submitted=t_submit,
                completed=t_complete,
                category=FailureCategory.INTERNAL,
                code=FailureCode.INTERNAL_ERROR,
                retryable=False,
                provider_code=type(exc).__name__,
            )

        if (
            last_result
            and last_result.failure
            and can_retry(attempt, limit, retryable=last_result.failure.retryable)
        ):
            delay = base_delay * (2**attempt) + random.uniform(0.0, 0.1)
            await asyncio.sleep(delay)

    if last_result is not None:
        return last_result
    return _failed(
        started=time_start,
        submitted=t_submit,
        completed=t_complete,
        category=FailureCategory.INTERNAL,
        code=FailureCode.INTERNAL_ERROR,
        retryable=False,
    )
