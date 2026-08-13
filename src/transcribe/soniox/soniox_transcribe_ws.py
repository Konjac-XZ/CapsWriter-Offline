import asyncio
import io
import json
import logging
import os
import random
import time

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
from src.provider.provider_config import provider_manager
from src.transcribe.contracts import PreparedRequestExtensions
from src.transcribe.provider_profiles.soniox import (
    SONIOX_REALTIME_PROFILE_ID,
    get_soniox_projection_payload,
)


logger = logging.getLogger("capswriter.transcribe.soniox.ws")


def _get_ws_url() -> str:
    return os.getenv(
        "SONIOX_WS_URL", "wss://stt-rt.soniox.com/transcribe-websocket"
    ).strip()


def _get_api_key() -> str:
    key = os.getenv("SONIOX_API_KEY") or os.getenv("SONIOX_TEMP_API_KEY")
    if not key:
        raise RuntimeError(
            "SONIOX_API_KEY (or SONIOX_TEMP_API_KEY) is required for provider=soniox"
        )
    return key


def _get_model() -> str:
    # Prefer explicit SONIOX_MODEL, else fallback to TRANSCRIBE_MODEL if plausible, else default
    m = os.getenv("SONIOX_MODEL")
    if m and m.strip():
        return m.strip()
    tm = os.getenv("TRANSCRIBE_MODEL", "").strip()
    if tm:
        return tm
    return "stt-rt-preview"


def _get_language_hints() -> list[str] | None:
    # Comma-separated languages or reuse OPENAI_TRANSCRIBE_LANGUAGE
    raw = os.getenv("SONIOX_LANGUAGE_HINTS")
    if raw and raw.strip():
        parts = [p.strip() for p in raw.split(",")]
        return [p for p in parts if p]
    one = os.getenv("OPENAI_TRANSCRIBE_LANGUAGE")
    if one and one.strip():
        return [one.strip()]
    return None


def _get_context() -> str | None:
    # Reuse provider-agnostic prompt as context to bias recognition
    ctx = provider_manager.get_provider_prompt()
    if ctx and ctx.strip():
        return ctx
    return None


def _get_enable_non_final_tokens(enable_incremental_results: bool) -> bool:
    # Expose override but default to following the app incremental-result preference.
    raw = os.getenv("SONIOX_ENABLE_NON_FINAL_TOKENS")
    if raw is None:
        return bool(enable_incremental_results)
    return raw.strip() not in ("0", "false", "False")


def _get_enable_endpoint_detection() -> bool:
    return os.getenv("SONIOX_ENABLE_ENDPOINT_DETECTION", "1").strip() not in (
        "0",
        "false",
        "False",
    )


def _get_enable_diarization() -> bool:
    return os.getenv("SONIOX_ENABLE_DIARIZATION", "0").strip() not in (
        "0",
        "false",
        "False",
    )


async def _ws_transcribe(
    payload_buf: io.BytesIO,
    enable_incremental_results: bool,
    task_id: str,
    time_start: float,
    record_stop: float,
    extensions: PreparedRequestExtensions | None = None,
    revision_sink: RevisionSink | None = None,
) -> TranscriptionResult:
    import websockets

    url = _get_ws_url()
    api_key = _get_api_key()
    model = _get_model()
    non_final = _get_enable_non_final_tokens(enable_incremental_results)
    cfg = build_websocket_config(
        api_key=api_key,
        model=model,
        task_id=task_id,
        enable_non_final_tokens=non_final,
        extensions=extensions,
    )

    # Prepare audio bytes
    try:
        payload_buf.seek(0)
    except Exception:
        pass
    try:
        audio_bytes = payload_buf.getvalue()
    except Exception:
        audio_bytes = payload_buf.read()

    if not audio_bytes:
        completed = time.time()
        return _failed(
            time_start,
            None,
            completed,
            FailureCategory.INPUT,
            FailureCode.INVALID_INPUT,
            retryable=False,
        )

    t_submit = time.time()
    current_text = ""
    last_emit = 0.0
    finished = False

    try:
        async with websockets.connect(url, max_size=None, ping_interval=20) as ws:
            await ws.send(json.dumps(cfg))

            # Send the full audio buffer as a binary frame
            await ws.send(audio_bytes)

            # End the stream: empty frame. Some servers accept empty binary or text.
            try:
                await ws.send(b"")
            except Exception:
                try:
                    await ws.send("")
                except Exception:
                    pass

            # Receive responses until finished or close
            while True:
                try:
                    msg = await ws.recv()
                except websockets.exceptions.ConnectionClosedOK:
                    break
                except websockets.exceptions.ConnectionClosedError as exc:
                    completed = time.time()
                    logger.exception("Soniox WebSocket closed unexpectedly")
                    return _failed(
                        time_start,
                        t_submit,
                        completed,
                        FailureCategory.CONNECTION,
                        FailureCode.CONNECT_FAILED,
                        retryable=True,
                        provider_code=type(exc).__name__,
                    )

                if isinstance(msg, (bytes, bytearray)):
                    # Unexpected binary response; ignore
                    continue

                s = msg.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except Exception as exc:
                    completed = time.time()
                    logger.exception("Soniox WebSocket returned malformed JSON")
                    return _failed(
                        time_start,
                        t_submit,
                        completed,
                        FailureCategory.RESPONSE,
                        FailureCode.RESPONSE_PARSE_ERROR,
                        retryable=False,
                        provider_code=type(exc).__name__,
                    )

                if isinstance(obj, dict):
                    if obj.get("error_code"):
                        provider_code = str(obj.get("error_code"))
                        completed = time.time()
                        return _failed(
                            time_start,
                            t_submit,
                            completed,
                            FailureCategory.PROVIDER,
                            FailureCode.PROVIDER_ERROR,
                            retryable=False,
                            provider_code=provider_code,
                        )

                    tokens = obj.get("tokens")
                    if isinstance(tokens, list):
                        # Rebuild current text from tokens each message to avoid duplication
                        try:
                            current_text = "".join(
                                t.get("text", "") for t in tokens if isinstance(t, dict)
                            )
                        except Exception:
                            # Fallback: stringify
                            parts = []
                            for t in tokens:
                                if isinstance(t, dict) and isinstance(
                                    t.get("text"), str
                                ):
                                    parts.append(t["text"])
                            current_text = "".join(parts)

                        if (
                            enable_incremental_results
                            and current_text
                            and revision_sink is not None
                        ):
                            now = time.time()
                            if now - last_emit >= 0.05:
                                last_emit = now
                                await revision_sink(
                                    TranscriptionRevision(
                                        current_text,
                                        RevisionStability.REVISABLE,
                                        emitted_at=now,
                                    )
                                )

                    if obj.get("finished") is True:
                        finished = True
                        break

    except asyncio.CancelledError:
        completed = time.time()
        return TranscriptionResult.cancelled(
            CancellationReason.INPUT_CANCELLED,
            _timing(time_start, t_submit, completed),
            transport={"websocket": True},
        )
    except Exception as exc:
        completed = time.time()
        logger.exception("Soniox WebSocket transcription failed")
        return _failed(
            time_start,
            t_submit,
            completed,
            FailureCategory.CONNECTION,
            FailureCode.CONNECT_FAILED,
            retryable=True,
            provider_code=type(exc).__name__,
        )

    t_complete = time.time()
    if not finished:
        return _failed(
            time_start,
            t_submit,
            t_complete,
            FailureCategory.PROTOCOL,
            FailureCode.PROTOCOL_ERROR,
            retryable=True,
        )
    return TranscriptionResult.success(
        current_text,
        _timing(time_start, t_submit, t_complete),
        transport={"websocket": True},
    )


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
    provider_code: str | None = None,
) -> TranscriptionResult:
    return TranscriptionResult.failure(
        TranscriptionFailure.create(
            category,
            code,
            "Soniox 实时转录失败",
            retryable=retryable,
            provider_code=provider_code,
        ),
        _timing(started, submitted, completed),
        transport={"websocket": True},
    )


def build_websocket_config(
    *,
    api_key: str,
    model: str,
    task_id: str,
    enable_non_final_tokens: bool,
    extensions: PreparedRequestExtensions | None = None,
) -> dict:
    """Build realtime config, consuming only the matching typed projection."""

    cfg: dict = {
        "api_key": api_key,
        "model": model,
        "audio_format": "auto",
        "enable_non_final_tokens": bool(enable_non_final_tokens),
        "enable_endpoint_detection": bool(_get_enable_endpoint_detection()),
        "enable_speaker_diarization": bool(_get_enable_diarization()),
        "client_reference_id": task_id,
    }
    if extensions is None:
        lang_hints = _get_language_hints()
        if lang_hints:
            cfg["language_hints"] = lang_hints
        context = _get_context()
        if context:
            cfg["context"] = context
    else:
        cfg.update(
            get_soniox_projection_payload(
                extensions,
                expected_profile_id=SONIOX_REALTIME_PROFILE_ID,
            )
        )
    return cfg


async def transcribe_with_retries(
    payload_buf: io.BytesIO,
    payload_mime: str,
    enable_incremental_results: bool,
    task_id: str,
    time_start: float,
    record_stop: float,
    max_retries: int,
    base_delay: float,
    extensions: PreparedRequestExtensions | None = None,
    revision_sink: RevisionSink | None = None,
) -> TranscriptionResult:
    """Retry wrapper for Soniox WebSocket transcription with optional incremental results.

    Returns one typed terminal result.
    """
    last_result: TranscriptionResult | None = None

    for attempt in range(max_retries):
        # Reset buffer position each attempt
        try:
            payload_buf.seek(0)
        except Exception:
            pass

        try:
            last_result = await _ws_transcribe(
                payload_buf,
                enable_incremental_results,
                task_id,
                time_start,
                record_stop,
                extensions,
                revision_sink,
            )
            if last_result.failure is None or not last_result.failure.retryable:
                return last_result
        except asyncio.CancelledError:
            completed = time.time()
            return TranscriptionResult.cancelled(
                CancellationReason.INPUT_CANCELLED,
                _timing(time_start, None, completed),
                transport={"websocket": True},
            )
        except RuntimeError as exc:
            completed = time.time()
            logger.exception("Soniox WebSocket configuration failed")
            missing_key = "SONIOX_API_KEY" in str(exc)
            return _failed(
                time_start,
                None,
                completed,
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
            completed = time.time()
            logger.exception("Soniox WebSocket retry attempt failed")
            last_result = _failed(
                time_start,
                None,
                completed,
                FailureCategory.INTERNAL,
                FailureCode.INTERNAL_ERROR,
                retryable=False,
                provider_code=type(exc).__name__,
            )
            return last_result

        if attempt + 1 >= max_retries:
            break
        delay = base_delay * (2**attempt) + random.uniform(0.0, 0.1)
        await asyncio.sleep(delay)

    if last_result is not None:
        return last_result
    completed = time.time()
    return _failed(
        time_start,
        None,
        completed,
        FailureCategory.INTERNAL,
        FailureCode.INTERNAL_ERROR,
        retryable=False,
    )
