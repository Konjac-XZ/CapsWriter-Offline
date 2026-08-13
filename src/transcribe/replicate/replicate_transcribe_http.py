import base64
import asyncio
import io
import logging
import os
import random
import time
from collections.abc import Iterable
from typing import cast

import httpx

from src.infra.cosmic import console
from src.provider.domain import (
    CancellationReason,
    FailureCategory,
    FailureCode,
    RevisionSink,
    RevisionStability,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.transcribe.contracts import PreparedRequestExtensions
from src.provider.provider_settings import (
    get_bool as ps_get_bool,
    get_str as ps_get_str,
)


logger = logging.getLogger("capswriter.transcribe.replicate")


class _ReplicateResponseError(Exception):
    pass


def _get_model() -> str:
    """Replicate model identifier sourced from provider settings."""
    model = (
        ps_get_str("model", default="gpt-4o-mini-transcribe")
        or "gpt-4o-mini-transcribe"
    )
    return "openai/" + model.strip()


def _get_input_key() -> str:
    """The input field name for audio on Replicate; default to 'audio_file' for wide compatibility."""
    key = ps_get_str("input_key", default="audio_file")
    return key if key else "audio_file"


def _ensure_token():
    token = ps_get_str("api_token", env="REPLICATE_API_TOKEN", default=None)
    if not token:
        raise RuntimeError(
            "REPLICATE_API_TOKEN environment variable is required for provider=replicate"
        )
    # Replicate SDK expects REPLICATE_API_TOKEN in the process environment.
    os.environ["REPLICATE_API_TOKEN"] = token


def _replicate_debug() -> bool:
    return ps_get_bool("debug", default=True)


def _get_audio_transport_mode() -> str:
    """Return preferred audio payload transport: 'file' or 'data_uri'."""
    mode = ps_get_str("audio_transport", default="file") or "file"
    mode = mode.strip().lower()
    if mode not in {"file", "data_uri"}:
        mode = "file"
    return mode


def _log_send_info(
    model: str, input_key: str, audio_input, payload_mime: str | None = None
):
    try:
        if not _replicate_debug():
            return
        info = {
            "model": model,
            "input_key": input_key,
            "input_type": type(audio_input).__name__,
            "mime": payload_mime,
        }
        # If it's a file object or has a name, try to show name and size
        try:
            name = getattr(audio_input, "name", None)
            if name and os.path.exists(name):
                info["path"] = name
                info["size_bytes"] = os.path.getsize(name)
        except Exception:
            pass
        # If it's a path string, show existence and size
        try:
            if isinstance(audio_input, str):
                if audio_input.startswith("data:"):
                    info["path"] = "data-uri"
                    info["data_uri_chars"] = len(audio_input)
                else:
                    info["path"] = audio_input
                    if os.path.exists(audio_input):
                        info["size_bytes"] = os.path.getsize(audio_input)
        except Exception:
            pass
        console.print("[Replicate Debug] Sending:", info, style="dim")
    except Exception:
        pass


def _mime_to_suffix(payload_mime: str) -> str:
    """Map common audio MIME types to safe file extensions."""
    if not payload_mime:
        return ".wav"
    m = payload_mime.lower()
    if "mpeg" in m or "mp3" in m:
        return ".mp3"
    if "wav" in m or "wave" in m:
        return ".wav"
    if "ogg" in m:
        return ".ogg"
    if "mpeg" in m:
        return ".mp3"
    # Default to .wav
    return ".wav"


def _payload_bytes(payload_buf: io.BytesIO) -> bytes:
    """Extract raw bytes from the provided buffer, rewinding if possible."""
    try:
        payload_buf.seek(0)
    except Exception:
        pass
    try:
        data = payload_buf.getvalue()
    except Exception:
        data = payload_buf.read()
    if not data:
        raise ValueError("Audio buffer is empty (0 bytes)")
    return data


def _make_audio_input_file(payload_bytes: bytes, payload_mime: str) -> io.BytesIO:
    """Create a BytesIO file-like object suited for Replicate uploads."""
    suffix = _mime_to_suffix(payload_mime)
    bio = io.BytesIO(payload_bytes)
    bio.name = f"audio_file{suffix}"
    return bio


def _make_audio_input_data_uri(payload_bytes: bytes, payload_mime: str) -> str:
    """Create a data URI string for Replicate uploads; best for small files."""
    mime = payload_mime or "application/octet-stream"
    encoded = base64.b64encode(payload_bytes).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def build_transcription_inputs(
    audio_input: object,
    language: str,
    prompt: str | None = None,
    temperature: float | None = None,
    extensions: PreparedRequestExtensions | None = None,
) -> dict[str, object]:
    """Build model inputs and consume a schema-specific projection."""
    inputs: dict[str, object] = {
        "language": language,
        _get_input_key(): audio_input,
    }
    projected: dict[str, object] = {}
    if extensions is not None:
        for projection in extensions.backend_projections:
            if projection.target.profile_id.strip().lower() == "replicate":
                projected.update(projection.payload)
    if prompt and not ({"prompt", "initial_prompt"} & projected.keys()):
        inputs["prompt"] = prompt
    if temperature is not None:
        inputs["temperature"] = float(temperature)
    inputs.update(projected)
    return inputs


def _normalize_output(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        payload = cast(dict[str, object], value)
        if payload.get("error") is not None:
            raise _ReplicateResponseError("Replicate returned an error event")
        for key in ("text", "output"):
            if key in payload:
                return _normalize_output(payload[key])
        raise _ReplicateResponseError("Replicate response omitted transcript")
    if isinstance(value, Iterable) and not isinstance(value, (bytes, bytearray)):
        return "".join(_normalize_output(item) for item in value)
    event_name = getattr(value, "event", None)
    if event_name == "error":
        raise _ReplicateResponseError("Replicate returned an error event")
    data = getattr(value, "data", None)
    if isinstance(data, str):
        return data
    raise _ReplicateResponseError("Unsupported Replicate response payload")


async def _incremental_results_run(
    audio_input,
    language: str,
    task_id: str,
    time_start: float,
    record_stop: float,
    prompt: str | None = None,
    temperature: float | None = None,
    extensions: PreparedRequestExtensions | None = None,
    revision_sink: RevisionSink | None = None,
) -> TranscriptionResult:
    import replicate

    model = _get_model()
    input_key = _get_input_key()
    try:
        audio_input.seek(0)
    except Exception:
        pass
    _log_send_info(model, input_key, audio_input, None)
    inputs = build_transcription_inputs(
        audio_input, language, prompt, temperature, extensions
    )

    t_submit = time.time()
    current = ""
    last_emit = 0.0
    try:
        for event in replicate.stream(model, input=inputs):
            # Each event renders to the next chunk of text
            chunk = _normalize_output(event)
            if not chunk:
                continue
            current += chunk
            now = time.time()
            if now - last_emit >= 0.05:
                last_emit = now
                if revision_sink is not None:
                    await revision_sink(
                        TranscriptionRevision(
                            current,
                            RevisionStability.APPEND_ONLY,
                            emitted_at=now,
                        )
                    )
    except Exception as exc:
        completed = time.time()
        logger.exception("Replicate streaming transcription failed")
        return _failure_result(
            exc,
            time_start,
            t_submit,
            completed,
            transport={"streaming": True},
        )

    t_complete = time.time()
    return TranscriptionResult.success(
        current,
        _timing(time_start, t_submit, t_complete),
        transport={"streaming": True},
    )


async def _nonstream_run(
    audio_input,
    language: str,
    prompt: str | None = None,
    temperature: float | None = None,
    extensions: PreparedRequestExtensions | None = None,
    time_start: float = 0.0,
) -> TranscriptionResult:
    import replicate

    model = _get_model()
    input_key = _get_input_key()
    try:
        audio_input.seek(0)
    except Exception:
        pass
    _log_send_info(model, input_key, audio_input, None)
    inputs = build_transcription_inputs(
        audio_input, language, prompt, temperature, extensions
    )

    t_submit = time.time()
    try:
        text = replicate.run(model, input=inputs)
        t_complete = time.time()
        text = _normalize_output(text)
        return TranscriptionResult.success(
            text,
            _timing(time_start, t_submit, t_complete),
            transport={"streaming": False},
        )
    except Exception as exc:
        t_complete = time.time()
        logger.exception("Replicate transcription failed")
        return _failure_result(
            exc,
            time_start,
            t_submit,
            t_complete,
            transport={"streaming": False},
        )


def _timing(
    started: float, submitted: float | None, completed: float
) -> TranscriptionTiming:
    effective_start = started if started > 0 and started <= completed else completed
    effective_submit = submitted
    if effective_submit is not None and not (
        effective_start <= effective_submit <= completed
    ):
        effective_submit = None
    return TranscriptionTiming(effective_start, effective_submit, completed)


def _failure_result(
    exc: BaseException,
    started: float,
    submitted: float | None,
    completed: float,
    *,
    transport: dict[str, object] | None = None,
) -> TranscriptionResult:
    status = getattr(exc, "status", None)
    http_status = status if isinstance(status, int) else None
    if http_status is not None:
        category, code, retryable = _http_failure(http_status)
    elif isinstance(
        exc,
        (TimeoutError, asyncio.TimeoutError, httpx.ReadTimeout, httpx.ConnectTimeout),
    ):
        category = FailureCategory.TIMEOUT
        code = FailureCode.TIMED_OUT
        retryable = True
    elif isinstance(exc, ValueError):
        category = FailureCategory.INPUT
        code = FailureCode.INVALID_INPUT
        retryable = False
    elif isinstance(exc, httpx.RemoteProtocolError):
        category = FailureCategory.PROTOCOL
        code = FailureCode.PROTOCOL_ERROR
        retryable = True
    elif isinstance(
        exc, (ConnectionError, OSError, httpx.ConnectError, httpx.ReadError)
    ):
        category = FailureCategory.CONNECTION
        code = FailureCode.CONNECT_FAILED
        retryable = True
    elif isinstance(exc, _ReplicateResponseError):
        category = FailureCategory.RESPONSE
        code = FailureCode.RESPONSE_PARSE_ERROR
        retryable = False
    elif isinstance(exc, RuntimeError) and "REPLICATE_API_TOKEN" in str(exc):
        category = FailureCategory.CONFIGURATION
        code = FailureCode.MISSING_CREDENTIAL
        retryable = False
    else:
        category = FailureCategory.PROVIDER
        code = FailureCode.PROVIDER_ERROR
        retryable = False
    failure = TranscriptionFailure.create(
        category,
        code,
        "Replicate 转录失败",
        retryable=retryable,
        http_status=http_status,
        provider_code=type(exc).__name__,
    )
    failure_transport = dict(transport or {})
    if http_status is not None:
        failure_transport["http_status"] = http_status
    return TranscriptionResult.failure(
        failure,
        _timing(started, submitted, completed),
        transport=failure_transport,
    )


def _http_failure(status: int) -> tuple[FailureCategory, FailureCode, bool]:
    if status == 401:
        return FailureCategory.AUTHENTICATION, FailureCode.AUTHENTICATION_FAILED, False
    if status == 403:
        return FailureCategory.AUTHORIZATION, FailureCode.PERMISSION_DENIED, False
    if status == 408:
        return FailureCategory.TIMEOUT, FailureCode.TIMED_OUT, True
    if status == 429:
        return FailureCategory.RATE_LIMIT, FailureCode.RATE_LIMITED, True
    if status >= 500:
        return FailureCategory.HTTP, FailureCode.UPSTREAM_UNAVAILABLE, True
    return FailureCategory.HTTP, FailureCode.HTTP_ERROR, False


async def transcribe_with_retries(
    payload_buf: io.BytesIO,
    payload_mime: str,
    language: str,
    enable_incremental_results: bool,
    task_id: str,
    time_start: float,
    record_stop: float,
    max_retries: int,
    base_delay: float,
    prompt: str | None = None,
    temperature: float | None = None,
    extensions: PreparedRequestExtensions | None = None,
    revision_sink: RevisionSink | None = None,
) -> TranscriptionResult:
    """Replicate retry wrapper. Tries incremental results first, then falls back with backoff."""
    try:
        _ensure_token()
        payload_bytes = _payload_bytes(payload_buf)
    except Exception as exc:
        completed = time.time()
        logger.exception("Replicate request preparation failed")
        return _failure_result(exc, time_start, None, completed)

    transport_mode = _get_audio_transport_mode()
    if _replicate_debug():
        console.print(
            f"[Replicate Debug] Using transport mode: {transport_mode}", style="dim"
        )
    data_uri_cache: str | None = None

    def _build_audio_input():
        nonlocal data_uri_cache
        if transport_mode == "data_uri":
            if data_uri_cache is None:
                data_uri_cache = _make_audio_input_data_uri(payload_bytes, payload_mime)
            return data_uri_cache
        return _make_audio_input_file(payload_bytes, payload_mime)

    # Send audio directly to Replicate. Incremental result delivery is attempted once;
    # fall back to sync with retries.
    last_result: TranscriptionResult | None = None
    for attempt in range(max_retries):
        try:
            if enable_incremental_results and attempt == 0:
                incremental_input = _build_audio_input()
                last_result = await _incremental_results_run(
                    incremental_input,
                    language,
                    task_id,
                    time_start,
                    record_stop,
                    prompt,
                    temperature,
                    extensions,
                    revision_sink,
                )
                if last_result.failure is None:
                    return last_result
            # Non-incremental path or retry after incremental result delivery failure
            run_input = _build_audio_input()
            last_result = await _nonstream_run(
                run_input,
                language,
                prompt,
                temperature,
                extensions,
                time_start,
            )
            if last_result.failure is None or not last_result.failure.retryable:
                return last_result
        except asyncio.CancelledError:
            completed = time.time()
            return TranscriptionResult.cancelled(
                CancellationReason.INPUT_CANCELLED,
                _timing(time_start, None, completed),
            )
        except Exception as exc:
            completed = time.time()
            logger.exception(
                "Replicate transcription attempt failed",
                extra={"attempt": attempt + 1, "max_retries": max_retries},
            )
            last_result = _failure_result(exc, time_start, None, completed)

        if attempt + 1 >= max_retries:
            break
        delay = base_delay * (2**attempt) + random.uniform(0.0, 0.1)
        await asyncio.sleep(delay)

    if last_result is not None:
        return last_result
    completed = time.time()
    return _failure_result(
        RuntimeError("No Replicate attempt was made"),
        time_start,
        None,
        completed,
    )
