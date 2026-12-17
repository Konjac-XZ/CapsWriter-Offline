import os
import io
import asyncio
import time
import uuid
from contextlib import contextmanager, nullcontext
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, cast
from pathlib import Path

import numpy as np

from src.provider.domain import (
    CancellationReason,
    FailureCategory,
    FailureCode,
    InputMode,
    ResolvedModel,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.provider.provider_settings import use_resolved_model
from src.infra.cosmic import Cosmic
from src.audio.create_file import create_file
from src.audio.finish_file import finish_file
from src.audio.retry_cache import (
    RetryRecording,
    get_latest_recording,
    reserve_latest_recording,
    mime_for_path,
    write_recording_archive,
    write_optional_trimmed_recording,
)
from src.audio.write_file import write_file
from src.audio.silence import DetectionStatus, PreparedAudio, prepare_audio
from src.audio.recording_decode import decode_recording, payload_duration_seconds
from src.audio.recording import capture_lock, discard_input_ready, recording_id
from src.infra.config import config as Config
from src.infra.gui_output import gui_event
from src.infra.runtime_logging import log_event, log_exception
import logging
from src.pipeline.transcription_state import TranscriptionTaskMachine
from src.transcribe.events import RecordingMode

# New modules for clearer separation of concerns
from src.transcribe.openai.openai_transcribe_audio import preprocess_audio
from src.transcribe.openai.openai_transcribe_audio import make_audio_payload
from src.transcribe.api import prepare_provider_runtime, transcribe_audio
from src.transcribe.context_builder import (
    build_recognition_context,
    build_recognition_options,
    enrich_recognition_context,
)
from src.transcribe.providers import make_provider
from src.transcribe.providers import context_capture_policy_for_model
from src.transcribe.streaming import StreamingTranscriptionSession
from src.tsf_ipc import get_tsf_speech_tip_bridge
from src.polish.llm_polish import (
    PolishRequestContext,
    prefetch_request_context,
    should_polish_text,
)
from src.polish.providers import PolishProviderConfig, get_polish_provider
from src.infra.transport_warmup import TransportWarmupResult

logger = logging.getLogger("capswriter.audio.send_audio")

EncodedAudio = tuple[bytes, str, float, int, int]


@dataclass
class RecordingOptions:
    trim_long_pauses: bool
    long_pause_ms: int = 1000
    speech_pad_ms: int = 150
    boundary_silence_ms: int = 100
    auto_speed: float = 1.0


def _request_abandoned(task_id: str) -> bool:
    return Cosmic.abandon_requested or task_id in Cosmic.abandoned_task_ids


def _consume_detached_task(task: asyncio.Task[Any]) -> None:
    try:
        task.exception()
    except asyncio.CancelledError:
        pass


async def _cancel_warmup_before_request(
    task: asyncio.Task[Any] | None,
    *,
    stage: str,
) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
        task.add_done_callback(_consume_detached_task)
        logger.debug("Transport warm-up yielded to real request stage=%s", stage)
        # Give cancellation one event-loop turn to release any connection-pool
        # lease without waiting for a network timeout.
        await asyncio.sleep(0)
        return
    try:
        result = task.result()
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.debug(
            "Transport warm-up failed stage=%s error_type=%s",
            stage,
            type(exc).__name__,
        )
        return
    if isinstance(result, TransportWarmupResult):
        logger.debug(
            "Transport warm-up completed stage=%s supported=%s completed=%s elapsed_ms=%.1f error_type=%s",
            stage,
            result.supported,
            result.completed,
            result.elapsed_ms,
            result.error_type,
        )


async def _warm_polish_transport(
    context_task: asyncio.Task[PolishRequestContext | None],
) -> TransportWarmupResult:
    context = await asyncio.shield(context_task)
    if context is None or not context.api_key or not context.base_url:
        return TransportWarmupResult.unsupported()
    provider = await get_polish_provider(
        PolishProviderConfig(
            name=context.provider_name,
            api_key=context.api_key,
            base_url=context.base_url,
            timeout_s=context.timeout_s,
            options=context.provider_options,
        )
    )
    try:
        return await provider.warm_transport()
    finally:
        if not bool(context.provider_options.get("reuse_client", True)):
            await provider.close()


def _emit_status_overlay(action: str, state: str | None = None) -> None:
    if not Config.show_listening_overlay:
        return
    try:
        payload = {"action": action, "emitted_at": time.time()}
        if state:
            payload["state"] = state
        gui_event("status_overlay", **payload)
    except Exception:
        pass


def _realtime_debug_enabled() -> bool:
    try:
        from src.transcribe.qwen_audio_legacy.settings import (
            should_show_realtime_logs,
        )

        return should_show_realtime_logs()
    except Exception:
        return False


def _realtime_debug_log(message: str) -> None:
    if not _realtime_debug_enabled():
        return
    logger.debug("[timing][realtime-send] %s", message)


def _format_realtime_failure(
    status_code: int,
    transport_info: dict[str, Any] | None,
) -> str:
    info = transport_info or {}
    return (
        "实时转写返回为空，回退到录完上传"
        f" status={status_code}"
        f" error={info.get('error')!r}"
        f" reconnect_attempted={bool(info.get('reconnect_attempted'))}"
        f" audio_bytes_sent={int(info.get('audio_bytes_sent') or 0)}"
        f" events={info.get('event_types')}"
    )


@contextmanager
def _timed_realtime_step(name: str):
    start = time.perf_counter()
    try:
        yield
    finally:
        _realtime_debug_log(f"{name} {(time.perf_counter() - start) * 1000.0:.1f}ms")


def _payload_bytes(payload_buf) -> bytes:
    if hasattr(payload_buf, "getvalue"):
        return payload_buf.getvalue()
    if (
        hasattr(payload_buf, "tell")
        and hasattr(payload_buf, "seek")
        and hasattr(payload_buf, "read")
    ):
        pos = payload_buf.tell()
        payload_buf.seek(0)
        data = payload_buf.read()
        payload_buf.seek(pos)
        return data
    return bytes(payload_buf)


async def _prepare_and_archive_recording(
    *,
    audio_concat: np.ndarray,
    task_id: str,
    time_start: float,
    recording_mode: RecordingMode = RecordingMode.POLISH,
) -> tuple[bytes, str, float, int, int]:
    """Archive the full recording; reuse this payload when no shortening is needed."""
    await asyncio.to_thread(
        reserve_latest_recording, task_id, time_start, recording_mode
    )
    audio_proc, actual_sr = preprocess_audio(audio_concat)
    (
        payload_buf,
        payload_mime,
        encode_ms,
        payload_sr,
        payload_ch,
    ) = await make_audio_payload(audio_proc, actual_sr)
    payload_bytes = _payload_bytes(payload_buf)
    if audio_concat.size == 0 or not payload_bytes:
        return payload_bytes, payload_mime, encode_ms, payload_sr, payload_ch
    if payload_mime != "audio/mpeg":
        log_event(
            logger,
            "WARNING",
            "recording.mp3_fallback",
            "MP3 编码不可用，录音已回落为 WAV",
            task_id=task_id,
        )
    try:
        await asyncio.to_thread(
            write_recording_archive,
            payload_bytes,
            payload_mime,
            task_id=task_id,
            recorded_at=time_start,
        )
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "recording.archive_write_failed",
            "录音持久化失败",
            exc,
            task_id=task_id,
        )
    return payload_bytes, payload_mime, encode_ms, payload_sr, payload_ch


async def _prepare_file_upload(
    audio: np.ndarray,
    original: EncodedAudio,
    *,
    trim_enabled: bool,
    task_id: str,
    options: RecordingOptions | None = None,
) -> tuple[EncodedAudio, PreparedAudio]:
    options = options or RecordingOptions(trim_enabled)
    analysis = await asyncio.to_thread(
        prepare_audio,
        audio,
        48000,
        trim_enabled=trim_enabled,
        long_pause_ms=options.long_pause_ms,
        speech_pad_ms=options.speech_pad_ms,
        boundary_silence_ms=options.boundary_silence_ms,
        auto_speed=options.auto_speed,
    )
    logger.debug(
        "Upload audio preprocessing task_id=%s details=%s",
        task_id,
        analysis.diagnostics(),
    )
    if analysis.status is DetectionStatus.UNAVAILABLE:
        log_event(
            logger,
            "WARNING",
            "transcription.silence_detection_unavailable",
            "本地语音检测不可用，跳过静音裁剪",
            task_id=task_id,
            audio_preprocessing=analysis.diagnostics(),
        )
    if analysis.error and "Acceleration failed:" in analysis.error:
        logger.warning(
            "音频倍速失败，保留裁剪结果 task_id=%s error=%s", task_id, analysis.error
        )
    if not analysis.changed or _request_abandoned(task_id):
        return original, analysis
    accelerated = (
        analysis.submitted_duration_seconds < analysis.trimmed_duration_seconds
    )
    try:
        processed, sample_rate = preprocess_audio(analysis.audio)
        buffer, mime, elapsed, rate, channels = await make_audio_payload(
            processed, sample_rate
        )
        payload = _payload_bytes(buffer)
        if not payload:
            raise ValueError("Shortened audio encoder returned an empty payload")
        actual_duration = await asyncio.to_thread(
            payload_duration_seconds, payload, mime
        )
        analysis = replace(analysis, submitted_duration_seconds=actual_duration)
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "transcription.shortened_audio_encode_failed",
            "缩短录音编码失败，上传完整录音",
            exc,
            task_id=task_id,
        )
        return original, replace(
            analysis,
            audio=audio,
            retained_ranges=((0, len(audio)),),
            submitted_duration_seconds=analysis.original_duration_seconds,
            error=f"Encoding failed: {type(exc).__name__}: {exc}",
        )
    original_seconds = analysis.original_duration_seconds
    submitted_seconds = analysis.trimmed_duration_seconds
    removed_seconds = original_seconds - submitted_seconds
    removed_percent = removed_seconds / original_seconds * 100
    if removed_seconds > 0:
        log_event(
            logger,
            "INFO",
            "transcription.silence_trimmed",
            f"静音裁剪：{original_seconds:.2f} 秒 → {submitted_seconds:.2f} 秒，"
            f"减少 {removed_seconds:.2f} 秒（{removed_percent:.1f}%）",
            task_id=task_id,
            original_duration_seconds=round(original_seconds, 3),
            submitted_duration_seconds=round(submitted_seconds, 3),
            removed_duration_seconds=round(removed_seconds, 3),
            removed_percent=round(removed_percent, 1),
            preprocessing_ms=round(analysis.processing_ms, 1),
        )
    if accelerated:
        log_event(
            logger,
            "INFO",
            "transcription.audio_accelerated",
            f"音频倍速：{analysis.trimmed_duration_seconds:.2f} 秒 → "
            f"{analysis.submitted_duration_seconds:.2f} 秒，减少 "
            f"{analysis.trimmed_duration_seconds - analysis.submitted_duration_seconds:.2f} 秒",
            task_id=task_id,
            auto_speed=analysis.auto_speed,
            original_duration_seconds=round(analysis.trimmed_duration_seconds, 3),
            submitted_duration_seconds=round(analysis.submitted_duration_seconds, 3),
        )
    return (payload, mime, elapsed, rate, channels), analysis


def _store_trimmed_recording(
    payload: bytes,
    mime: str,
    *,
    task_id: str,
    recorded_at: float,
    optional_original: Path | None,
) -> None:
    try:
        write_recording_archive(
            payload, mime, task_id=task_id, recorded_at=recorded_at, trimmed=True
        )
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "recording.trimmed_archive_write_failed",
            "缩短版录音持久化失败，完整录音仍保留",
            exc,
            task_id=task_id,
        )
    if optional_original is not None:
        try:
            write_optional_trimmed_recording(optional_original, payload, mime)
        except Exception as exc:
            log_exception(
                logger,
                "WARNING",
                "recording.trimmed_copy_write_failed",
                "缩短版录音文件保存失败，完整录音仍保留",
                exc,
                task_id=task_id,
            )


async def _persist_trimmed_recording(
    payload: EncodedAudio, task_id: str, recorded_at: float
) -> None:
    original = Cosmic.audio_files.get(task_id)
    worker = asyncio.create_task(
        asyncio.to_thread(
            _store_trimmed_recording,
            payload[0],
            payload[1],
            task_id=task_id,
            recorded_at=recorded_at,
            optional_original=Path(original) if original else None,
        )
    )
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        worker.add_done_callback(_consume_background_task_result)
        raise


def _consume_background_task_result(task: asyncio.Task[Any]) -> None:
    """Retrieve a detached archive task result after caller cancellation."""
    try:
        task.exception()
    except asyncio.CancelledError:
        pass


async def _submit_payload(
    *,
    payload_buf,
    payload_mime: str,
    task_id: str,
    time_start: float,
    record_stop: float,
    t_finish_entry: float,
    encode_ms: float,
    payload_sr: int | None,
    payload_ch: int | None,
    duration: float,
    source: str,
    cache_retry_audio: bool,
    polish_prefetch_task: asyncio.Task | None = None,
    polish_warmup_task: asyncio.Task | None = None,
    resolved_model: ResolvedModel | None = None,
    preprocessing: dict[str, object] | None = None,
    machine: TranscriptionTaskMachine,
) -> bool:
    if hasattr(payload_buf, "seek"):
        payload_buf.seek(0)
    if Cosmic.abandon_requested or task_id in Cosmic.abandoned_task_ids:
        return False
    payload_bytes = _payload_bytes(payload_buf)

    if cache_retry_audio and payload_bytes:
        try:
            write_recording_archive(
                payload_bytes,
                payload_mime,
                task_id=task_id,
                recorded_at=time_start,
            )
        except Exception as exc:
            log_exception(
                logger,
                "WARNING",
                "recording.archive_write_failed",
                "录音持久化失败",
                exc,
                task_id=task_id,
            )

    max_retries = int(os.getenv("OPENAI_TRANSCRIBE_RETRIES", "3"))
    base_delay = float(os.getenv("OPENAI_TRANSCRIBE_BACKOFF_BASE", "0.05"))

    context_task = polish_prefetch_task
    owns_context_task = False
    if resolved_model is None:
        from src.provider.provider_config import provider_manager

        resolved_model = provider_manager.resolve_model()
    capture_model = resolved_model
    fell_back = resolved_model.input_mode is InputMode.LIVE_AUDIO
    if fell_back:
        if InputMode.FILE_UPLOAD not in resolved_model.input_modes:
            raise RuntimeError(
                f"模型 {resolved_model.ref.key} 不支持文件上传，无法提交录音文件"
            )
        from src.provider.provider_config import provider_manager

        resolved_model = provider_manager.resolve_model(
            resolved_model.ref, InputMode.FILE_UPLOAD
        )
    if (
        context_capture_policy_for_model(capture_model) is not None
        and context_task is None
    ):
        context_task = asyncio.create_task(
            prefetch_request_context(capture_model),
            name=f"request_context:{task_id}",
        )
        owns_context_task = True
    captured_context, asr_context_timed_out = await _await_asr_context(
        context_task, capture_model
    )
    recognition_context = enrich_recognition_context(
        build_recognition_context(resolved_model),
        captured_context,
    )

    await _cancel_warmup_before_request(
        getattr(Cosmic, "active_asr_warmup_task", None),
        stage="asr",
    )
    if _request_abandoned(task_id):
        return False
    t_presubmit = time.time()
    upload_buf = io.BytesIO(payload_bytes)
    result = await transcribe_audio(
        upload_buf,
        payload_mime,
        task_id,
        time_start,
        record_stop,
        max_retries,
        base_delay,
        context=recognition_context,
        options=build_recognition_options(resolved_model),
        resolved_model=resolved_model,
        revision_sink=machine.emit_revision,
    )
    if Cosmic.abandon_requested or task_id in Cosmic.abandoned_task_ids:
        await machine.cancel(CancellationReason.USER_ABORT, result.timing)
        return False

    if os.getenv("CAPSWRITER_DEBUG_TIMING"):
        submitted = result.timing.submitted_at or result.timing.completed_at
        pre_submit_ms = (submitted - t_presubmit) * 1000.0
        queue_delay_ms = (t_finish_entry - record_stop) * 1000.0
        upload_s = result.timing.completed_at - submitted
        total_s = result.timing.completed_at - record_stop
        http2_flag = result.transport.get("http2")
        logger.debug(
            "transcription timing queue_ms=%.0f encode_ms=%.0f pre_submit_ms=%.0f upload_s=%.2f total_s=%.2f size_kb=%.1f sample_rate=%s channels=%s mime=%s http2=%s",
            queue_delay_ms,
            encode_ms,
            pre_submit_ms,
            upload_s,
            total_s,
            len(payload_bytes) / 1024,
            payload_sr,
            payload_ch,
            payload_mime,
            http2_flag,
        )

    model_meta = dict(result.model)
    model_meta.update(
        {
            "fell_back": fell_back,
            "fallback_attempted": fell_back,
            "completed_input_mode": InputMode.FILE_UPLOAD.value,
            "asr_context_capture_timed_out": asr_context_timed_out,
            "source": source,
        }
    )
    result = TranscriptionResult(
        result.outcome,
        result.text,
        result.timing,
        _failure=result.failure,
        cancellation=result.cancellation,
        transport={
            **result.transport,
            **({"audio_preprocessing": preprocessing} if preprocessing else {}),
        },
        model=model_meta,
    )
    context_task_attached = False
    if result.text and should_polish_text(result.text) and context_task is not None:
        context_task_attached = True
    await machine.emit_result(
        result,
        polish_prefetch_task=context_task if context_task_attached else None,
        polish_warmup_task=polish_warmup_task if context_task_attached else None,
        recording_stopped_at=record_stop,
        audio_duration_seconds=duration,
        submitted_audio_duration_seconds=(
            cast(float, preprocessing["submitted_duration_seconds"])
            if preprocessing is not None
            else duration
        ),
    )
    if context_task_attached:
        Cosmic.active_context_prefetch_task = None
        Cosmic.active_polish_warmup_task = None
    if (
        owns_context_task
        and context_task is not None
        and not context_task_attached
        and not context_task.done()
    ):
        context_task.cancel()
    return True


async def _await_asr_context(
    context_task: asyncio.Task | None,
    resolved_model: ResolvedModel,
) -> tuple[PolishRequestContext | None, bool]:
    if context_task is None:
        return None, False
    try:
        policy = context_capture_policy_for_model(resolved_model)
        if policy is None:
            return None, False
        timeout = policy.timeout_seconds
        if timeout <= 0:
            if not context_task.done():
                return None, True
            return context_task.result(), False
        context = await asyncio.wait_for(asyncio.shield(context_task), timeout=timeout)
        return context, False
    except asyncio.TimeoutError:
        return None, True
    except asyncio.CancelledError:
        raise
    except Exception:
        return None, False


def _create_streaming_session(
    resolved_model: ResolvedModel,
    task_id: str,
    time_start: float,
    machine: TranscriptionTaskMachine,
) -> StreamingTranscriptionSession | None:
    if resolved_model.input_mode is not InputMode.LIVE_AUDIO:
        return None
    provider = make_provider(resolved_model.adapter_type)
    if InputMode.LIVE_AUDIO not in provider.supported_input_modes():
        raise ValueError(f"适配器 {provider.name()} 不支持模型声明的实时音频模式")
    try:
        from src.transcribe.qwen_audio_legacy.settings import (
            should_show_realtime_logs,
        )

        if should_show_realtime_logs():
            logger.debug(
                "启用实时转写链路 provider=%s task_id=%s", provider.name(), task_id
            )
    except Exception:
        pass
    return provider.create_bound_streaming_session(
        resolved_model,
        task_id,
        time_start,
        revision_sink=machine.emit_revision,
    )


async def _open_recording_session(
    task_id: str, time_start: float, machine: TranscriptionTaskMachine
) -> tuple[ResolvedModel, StreamingTranscriptionSession | None]:
    from src.provider.provider_config import provider_manager

    resolved_model = provider_manager.resolve_model()
    context_task = asyncio.create_task(
        prefetch_request_context(resolved_model), name=f"request_context:{task_id}"
    )
    Cosmic.active_context_prefetch_task = context_task
    Cosmic.active_polish_warmup_task = asyncio.create_task(
        _warm_polish_transport(context_task), name=f"polish_transport_warmup:{task_id}"
    )
    with use_resolved_model(resolved_model):
        provider = prepare_provider_runtime(resolved_model)
        if resolved_model.input_mode is InputMode.FILE_UPLOAD:
            Cosmic.active_asr_warmup_task = asyncio.create_task(
                provider.warm_transport(resolved_model),
                name=f"asr_transport_warmup:{task_id}",
            )
        streaming_session = None
        try:
            streaming_session = _create_streaming_session(
                resolved_model, task_id, time_start, machine
            )
            if streaming_session is not None:
                await streaming_session.start()
        except BaseException as exc:
            if streaming_session is not None:
                try:
                    await streaming_session.cancel()
                except Exception:
                    logger.debug("关闭启动失败的实时音频流失败", exc_info=True)
            streaming_session = None
            if not isinstance(exc, Exception):
                raise
            log_exception(
                logger,
                "WARNING",
                "transcription.streaming_start_failed",
                "实时转写启动失败，回退到录完上传",
                exc,
                task_id=task_id,
            )
    return resolved_model, streaming_session


async def _complete_file_io(operation: Callable[..., Any], *args: Any) -> None:
    """Finish a file operation before cancellation can close its writer."""
    worker = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.shield(worker)
        raise


async def _gather_audio_once(
    task_id: str,
    machine: TranscriptionTaskMachine,
    options: RecordingOptions | None = None,
) -> tuple[
    np.ndarray,
    float,
    float,
    float,
    float,
    str | None,
    StreamingTranscriptionSession | None,
    ResolvedModel | None,
]:
    """Consume only this recording's blocks and finalize optional output on every exit."""
    time_start = 0.0
    recording_id = None
    started = False
    completed = False
    cache: list[np.ndarray] = []
    audio_bytes = bytearray()
    audio_channels = 1
    duration = 0.0
    file_path, file = None, None
    streaming_session: StreamingTranscriptionSession | None = None
    resolved_model: ResolvedModel | None = None
    streamed_chunks = 0

    async def append_audio(data: np.ndarray) -> None:
        nonlocal audio_channels, duration, file_path, file
        nonlocal streaming_session, streamed_chunks
        if Config.save_audio and file is None:
            file_path, file = create_file(data.shape[1], time_start)
            Cosmic.audio_files[task_id] = file_path
        audio_channels = data.shape[1]
        audio_bytes.extend(data.data.cast("B"))
        duration += len(data) / 48000
        if streaming_session is not None:
            try:
                await streaming_session.send_audio(data)
                streamed_chunks += 1
                if _realtime_debug_enabled() and (
                    streamed_chunks == 1 or streamed_chunks % 20 == 0
                ):
                    logger.debug(
                        "实时转写已发送音频块 chunks=%s duration_s=%.2f",
                        streamed_chunks,
                        duration,
                    )
            except Exception as exc:
                log_exception(
                    logger,
                    "WARNING",
                    "transcription.streaming_send_failed",
                    "实时转写发送失败，回退到录完上传",
                    exc,
                    task_id=task_id,
                )
                try:
                    await streaming_session.cancel()
                except Exception:
                    logger.debug("关闭失败的实时音频流失败", exc_info=True)
                streaming_session = None
        if file is not None:
            await _complete_file_io(write_file, file, data)

    try:
        while True:
            task = await Cosmic.queue_in.get()
            Cosmic.queue_in.task_done()
            ttype = task.get("type")
            if ttype == "begin":
                if started:
                    raise RuntimeError("A recording received a second begin marker")
                recording_id = task.get("recording_id")
                time_start = task["time"]
                if options is not None:
                    options.trim_long_pauses = bool(
                        task.get("trim_long_pauses", Config.trim_long_pauses)
                    )
                    options.long_pause_ms = task.get(
                        "long_pause_ms", Config.long_pause_ms
                    )
                    options.speech_pad_ms = task.get(
                        "speech_pad_ms", Config.speech_pad_ms
                    )
                    options.boundary_silence_ms = task.get(
                        "boundary_silence_ms", Config.boundary_silence_ms
                    )
                    options.auto_speed = task.get("auto_speed", Config.auto_speed)
                started = True
                resolved_model, streaming_session = await _open_recording_session(
                    task_id, time_start, machine
                )
                continue
            if not started or task.get("recording_id") != recording_id:
                logger.debug("Discarded stale recording queue item type=%s", ttype)
                continue
            if ttype == "data":
                cache.append(task["data"])
                if task["time"] - time_start < Config.threshold:
                    continue
                data = np.concatenate(cache) if len(cache) > 1 else cache[0]
                cache.clear()
                await append_audio(data)
            elif ttype in {"finish", "cancel"}:
                record_stop = task.get("time", time.time())
                t_finish_entry = time.time()
                accepted = (
                    ttype == "finish" and record_stop - time_start >= Config.threshold
                )
                if not accepted:
                    if streaming_session is not None:
                        await streaming_session.cancel()
                        streaming_session = None
                    return (
                        np.zeros((0, 1), dtype=np.float32),
                        duration,
                        time_start,
                        record_stop,
                        t_finish_entry,
                        "cancel",
                        None,
                        resolved_model,
                    )
                if cache:
                    await append_audio(np.concatenate(cache))
                    cache.clear()
                if audio_bytes:
                    audio_concat = np.frombuffer(audio_bytes, dtype=np.float32).reshape(
                        -1, audio_channels
                    )
                else:
                    audio_concat = np.zeros((0, 1), dtype=np.float32)
                completed = True
                return (
                    audio_concat,
                    duration,
                    time_start,
                    record_stop,
                    t_finish_entry,
                    None,
                    streaming_session,
                    resolved_model,
                )
    finally:
        if not completed and streaming_session is not None:
            try:
                await streaming_session.cancel()
            except Exception:
                logger.debug("关闭取消的实时音频流失败", exc_info=True)
        if file is not None:
            try:
                await _complete_file_io(finish_file, file)
            except BaseException:
                completed = False
                raise
            finally:
                if not completed:
                    Cosmic.audio_files.pop(task_id, None)
                    if file_path is not None:
                        Path(file_path).unlink(missing_ok=True)


async def send_audio(recording_mode: RecordingMode = RecordingMode.POLISH):
    with capture_lock:
        input_owner = recording_id()
    task_id = str(uuid.uuid1())
    started_at = time.time()
    machine = TranscriptionTaskMachine(
        task_id, Cosmic.queue_out, recording_mode=recording_mode
    )
    await machine.begin()
    get_tsf_speech_tip_bridge().reset_route_log()
    message_queued = False
    polish_prefetch_task: asyncio.Task | None = None
    archive_task: asyncio.Task[tuple[bytes, str, float, int, int]] | None = None
    try:
        Cosmic.transcribe_busy = True
        Cosmic.active_task_id = task_id
        current_task = asyncio.current_task()
        if current_task is not None:
            Cosmic.active_send_task = current_task
        # Gather audio once (until finish or cancel)
        options = RecordingOptions(Config.trim_long_pauses)
        (
            audio_concat,
            duration,
            time_start,
            record_stop,
            t_finish_entry,
            cancel_reason,
            streaming_session,
            resolved_model,
        ) = await _gather_audio_once(task_id, machine, options)

        if cancel_reason is not None:
            if Cosmic.abandon_requested or task_id in Cosmic.abandoned_task_ids:
                return
            now = time.time()
            await machine.cancel(
                CancellationReason.INPUT_CANCELLED,
                TranscriptionTiming(time_start or now, None, now),
            )
            message_queued = True
            return

        logger.debug("录音已结束 duration_s=%.2f task_id=%s", duration, task_id)
        with (
            use_resolved_model(resolved_model)
            if resolved_model is not None
            else nullcontext()
        ):
            archive_task = asyncio.create_task(
                _prepare_and_archive_recording(
                    audio_concat=audio_concat,
                    task_id=task_id,
                    time_start=time_start,
                    recording_mode=recording_mode,
                ),
                name=f"recording_archive:{task_id}",
            )
        polish_prefetch_task = getattr(Cosmic, "active_context_prefetch_task", None)
        polish_warmup_task = getattr(Cosmic, "active_polish_warmup_task", None)

        if streaming_session is not None:
            try:
                with _timed_realtime_step("streaming_session.finish"):
                    realtime_result = await streaming_session.finish()
            except Exception as exc:
                log_exception(
                    logger,
                    "WARNING",
                    "transcription.streaming_finish_failed",
                    "流式转录失败，正在尝试回退到文件转录",
                    exc,
                    task_id=task_id,
                )
            else:
                if Cosmic.abandon_requested or task_id in Cosmic.abandoned_task_ids:
                    return
                can_file_fallback = bool(
                    resolved_model is not None
                    and InputMode.FILE_UPLOAD in resolved_model.input_modes
                )
                if realtime_result.outcome.value in {"success", "cancelled"} or (
                    not can_file_fallback
                    and realtime_result.outcome.value in {"empty", "failure"}
                ):
                    with _timed_realtime_step("queue_final_result"):
                        await machine.emit_result(
                            realtime_result,
                            recording_stopped_at=record_stop,
                            audio_duration_seconds=duration,
                            submitted_audio_duration_seconds=duration,
                            polish_prefetch_task=(
                                polish_prefetch_task
                                if realtime_result.text
                                and should_polish_text(realtime_result.text)
                                else None
                            ),
                            polish_warmup_task=(
                                polish_warmup_task
                                if realtime_result.text
                                and should_polish_text(realtime_result.text)
                                else None
                            ),
                        )
                    if realtime_result.text and should_polish_text(
                        realtime_result.text
                    ):
                        polish_prefetch_task = None
                        Cosmic.active_context_prefetch_task = None
                        Cosmic.active_polish_warmup_task = None
                    message_queued = True
                    await asyncio.shield(archive_task)
                    return
                # A retryable/non-terminal streaming failure is intentionally
                # held inside orchestration while the file fallback runs.

        if (
            resolved_model is not None
            and InputMode.FILE_UPLOAD not in resolved_model.input_modes
        ):
            raise RuntimeError(
                f"模型 {resolved_model.ref.key} 的实时转写失败，且不支持文件上传回退"
            )

        if resolved_model is None:
            raise RuntimeError("录音任务没有绑定转录模型")
        await machine.begin_fallback()
        with use_resolved_model(resolved_model):
            original_payload = await asyncio.shield(archive_task)
            prepared_payload, analysis = await _prepare_file_upload(
                audio_concat,
                original_payload,
                trim_enabled=options.trim_long_pauses,
                task_id=task_id,
                options=options,
            )
            (
                payload_bytes,
                payload_mime,
                encode_ms,
                payload_sr,
                payload_ch,
            ) = prepared_payload

        if analysis.changed and not _request_abandoned(task_id):
            await _persist_trimmed_recording(prepared_payload, task_id, time_start)

        if _request_abandoned(task_id):
            return
        if analysis.status is DetectionStatus.NO_SPEECH:
            skipped_diagnostics = {
                **analysis.diagnostics(),
                "submitted_duration_seconds": 0.0,
                "removed_duration_seconds": 0.0,
                "request_skipped": True,
            }
            log_event(
                logger,
                "INFO",
                "transcription.no_speech_skipped",
                "未检测到语音，已保留完整录音并跳过 ASR；手动重试仍可提交",
                task_id=task_id,
                duration_seconds=duration,
                audio_preprocessing=skipped_diagnostics,
            )
            now = time.time()
            message_queued = await machine.emit_result(
                TranscriptionResult.empty(
                    TranscriptionTiming(time_start, None, now),
                    transport={"audio_preprocessing": skipped_diagnostics},
                )
            )
            return

        message_queued = await _submit_payload(
            payload_buf=io.BytesIO(payload_bytes),
            payload_mime=payload_mime,
            task_id=task_id,
            time_start=time_start,
            record_stop=record_stop,
            t_finish_entry=t_finish_entry,
            encode_ms=encode_ms,
            payload_sr=payload_sr,
            payload_ch=payload_ch,
            duration=duration,
            source="mic",
            cache_retry_audio=False,
            polish_prefetch_task=polish_prefetch_task,
            polish_warmup_task=polish_warmup_task,
            resolved_model=resolved_model,
            preprocessing=analysis.diagnostics(),
            machine=machine,
        )
        if message_queued:
            polish_prefetch_task = None
    except asyncio.CancelledError:
        discard_input_ready(input_owner)
        if not machine.terminal:
            now = time.time()
            message_queued = await machine.cancel(
                CancellationReason.USER_ABORT,
                TranscriptionTiming(started_at, None, now),
            )
        raise
    except Exception as e:
        discard_input_ready(input_owner)
        _emit_status_overlay("hide")
        log_exception(
            logger,
            "ERROR",
            "transcription.orchestration_failed",
            "转录流程执行失败",
            e,
            task_id=task_id,
        )
        if not machine.terminal:
            now = time.time()
            failure = TranscriptionFailure.create(
                FailureCategory.INTERNAL,
                FailureCode.INTERNAL_ERROR,
                "转录处理失败，请稍后重试",
                retryable=False,
                provider_code=type(e).__name__,
            )
            await machine.emit_result(
                TranscriptionResult.failure(
                    failure,
                    TranscriptionTiming(now, None, now),
                )
            )
            message_queued = True
    finally:
        if not machine.terminal and (
            Cosmic.abandon_requested or task_id in Cosmic.abandoned_task_ids
        ):
            now = time.time()
            message_queued = await machine.cancel(
                CancellationReason.USER_ABORT,
                TranscriptionTiming(started_at, None, now),
            )
        if archive_task is not None:
            try:
                await asyncio.shield(archive_task)
            except asyncio.CancelledError:
                # ``to_thread`` work cannot be stopped once started.  Let its
                # atomic write finish and always retrieve its result so a
                # cancelled send cannot leak an unobserved task exception.
                archive_task.add_done_callback(_consume_background_task_result)
            except Exception as exc:
                log_exception(
                    logger,
                    "WARNING",
                    "recording.archive_background_failed",
                    "录音后台持久化失败",
                    exc,
                    task_id=task_id,
                )
        if polish_prefetch_task is not None and not polish_prefetch_task.done():
            polish_prefetch_task.cancel()
        if getattr(Cosmic, "active_task_id", None) == task_id and not message_queued:
            Cosmic.active_task_id = None
        if getattr(Cosmic, "active_send_task", None) is asyncio.current_task():
            Cosmic.active_send_task = None
        for attr_name in (
            "active_context_prefetch_task",
            "active_asr_warmup_task",
            "active_polish_warmup_task",
        ):
            active = getattr(Cosmic, attr_name, None)
            if active is not None and not active.done():
                active.cancel()
                active.add_done_callback(_consume_detached_task)
            setattr(Cosmic, attr_name, None)
        if task_id in Cosmic.abandoned_task_ids and not message_queued:
            Cosmic.abandoned_task_ids.discard(task_id)
            Cosmic.abandon_requested = False
        Cosmic.transcribe_busy = False


async def retry_latest_audio(recording: RetryRecording | None = None) -> None:
    recording = recording or get_latest_recording()
    if recording is None:
        logger.warning("没有可重试的最近录音")
        return
    latest_path = recording.path
    task_id = str(uuid.uuid1())
    with capture_lock:
        Cosmic.recording_owner = task_id
        Cosmic.abandon_requested = False
    machine = TranscriptionTaskMachine(
        task_id, Cosmic.queue_out, recording_mode=recording.mode
    )
    await machine.begin()
    get_tsf_speech_tip_bridge().reset_route_log()

    try:
        Cosmic.transcribe_busy = True
        from src.infra.config import ClientConfig, postprocessing_snapshot

        settings = ClientConfig.model_validate(postprocessing_snapshot())
        retry_options = RecordingOptions(
            settings.trim_long_pauses,
            settings.long_pause_ms,
            settings.speech_pad_ms,
            settings.boundary_silence_ms,
            settings.auto_speed,
        )
        trim_enabled = retry_options.trim_long_pauses
        process_enabled = trim_enabled or retry_options.auto_speed > 1.0
        payload_bytes = await asyncio.to_thread(latest_path.read_bytes)
        if not payload_bytes:
            logger.warning("最近录音缓存为空，无法重试")
            return

        now = time.time()
        payload_mime = mime_for_path(latest_path)
        logger.info("重试最近请求 path=%s task_id=%s", latest_path.name, task_id)
        from src.provider.provider_config import provider_manager

        resolved_model = provider_manager.resolve_model()
        preprocessing = None
        duration = 0.0
        encode_ms = 0.0
        payload_sr = payload_ch = None
        if not process_enabled:
            try:
                audio = await asyncio.to_thread(decode_recording, latest_path)
                duration = len(audio) / 48000
            except Exception as exc:
                log_exception(
                    logger,
                    "WARNING",
                    "transcription.retry_duration_failed",
                    "读取重试录音时长失败，仍提交完整录音",
                    exc,
                    task_id=task_id,
                )
        if process_enabled:
            try:
                audio = await asyncio.to_thread(decode_recording, latest_path)
                with use_resolved_model(resolved_model):
                    prepared, analysis = await _prepare_file_upload(
                        audio,
                        (payload_bytes, payload_mime, 0.0, 48000, 1),
                        trim_enabled=trim_enabled,
                        task_id=task_id,
                        options=retry_options,
                    )
                payload_bytes, payload_mime, encode_ms, payload_sr, payload_ch = (
                    prepared
                )
                preprocessing = analysis.diagnostics()
                preprocessing["explicit_retry"] = True
                duration = analysis.original_duration_seconds
                if not analysis.changed:
                    payload_sr = payload_ch = None
                elif not _request_abandoned(task_id):
                    try:
                        await _complete_file_io(
                            write_optional_trimmed_recording,
                            latest_path,
                            payload_bytes,
                            payload_mime,
                        )
                    except Exception as exc:
                        log_exception(
                            logger,
                            "WARNING",
                            "recording.trimmed_copy_write_failed",
                            "重试录音的缩短版保存失败，完整录音仍保留",
                            exc,
                            task_id=task_id,
                        )
                # Deliberately never reject an explicit retry for NO_SPEECH.
            except Exception as exc:
                log_exception(
                    logger,
                    "WARNING",
                    "transcription.retry_preprocessing_failed",
                    "重试录音预处理失败，仍提交完整录音",
                    exc,
                    task_id=task_id,
                )
        await _submit_payload(
            payload_buf=io.BytesIO(payload_bytes),
            payload_mime=payload_mime,
            task_id=task_id,
            time_start=now,
            record_stop=now,
            t_finish_entry=now,
            encode_ms=encode_ms,
            payload_sr=payload_sr,
            payload_ch=payload_ch,
            duration=duration,
            source="retry",
            cache_retry_audio=False,
            resolved_model=resolved_model,
            preprocessing=preprocessing,
            machine=machine,
        )
    except Exception as e:
        log_exception(
            logger,
            "ERROR",
            "transcription.retry_failed",
            "重试最近录音失败",
            e,
            task_id=task_id,
        )
        if not machine.terminal:
            now = time.time()
            await machine.emit_result(
                TranscriptionResult.failure(
                    TranscriptionFailure.create(
                        FailureCategory.INTERNAL,
                        FailureCode.INTERNAL_ERROR,
                        "重试转录失败，请稍后再试",
                        retryable=False,
                        provider_code=type(e).__name__,
                    ),
                    TranscriptionTiming(now, None, now),
                )
            )
    finally:
        Cosmic.transcribe_busy = False
