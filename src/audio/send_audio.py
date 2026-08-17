import os
import io
import asyncio
import time
import uuid
import wave
from contextlib import contextmanager
from typing import Any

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
    get_latest_audio_path,
    mime_for_path,
    write_retry_cache,
)
from src.audio.write_file import write_file
from src.infra.config import config as Config
from src.infra.gui_output import gui_event
from src.infra.runtime_logging import log_exception
import logging
from src.pipeline.transcription_state import TranscriptionTaskMachine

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
from src.transcribe.streaming import StreamingTranscriptionSession
from src.polish.llm_polish import (
    PolishRequestContext,
    prefetch_request_context,
    should_polish_text,
)
from src.polish.providers import PolishProviderConfig, get_polish_provider
from src.infra.transport_warmup import TransportWarmupResult

logger = logging.getLogger("capswriter.audio.send_audio")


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
    return await provider.warm_transport()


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


def _encode_retry_wav(audio_concat: np.ndarray) -> bytes:
    if audio_concat.size == 0:
        return b""
    if audio_concat.ndim == 1:
        audio_concat = audio_concat.reshape(-1, 1)

    channels = int(audio_concat.shape[1]) if audio_concat.ndim == 2 else 1
    audio_safe = np.nan_to_num(
        audio_concat, copy=True, nan=0.0, posinf=1.0, neginf=-1.0
    )
    pcm = (np.clip(audio_safe, -1.0, 1.0) * (2**15 - 1)).astype(np.int16).tobytes()

    wav_buf = io.BytesIO()
    with wave.open(wav_buf, "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(2)
        wav_file.setframerate(48000)
        wav_file.writeframes(pcm)
    return wav_buf.getvalue()


def _cache_recording_for_retry(
    *,
    audio_concat: np.ndarray,
    task_id: str,
    duration: float,
    time_start: float,
    record_stop: float,
) -> None:
    retry_audio = _encode_retry_wav(audio_concat)
    if not retry_audio:
        return

    try:
        write_retry_cache(
            retry_audio,
            "audio/wav",
            {
                "source_task_id": task_id,
                "record_duration_s": float(duration),
                "time_start": time_start,
                "time_stop": record_stop,
                "cache_stage": "recording_finished",
            },
        )
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "retry_cache.wav_write_failed",
            "Failed to save retry WAV cache",
            exc,
            task_id=task_id,
        )


async def _cache_recording_in_worker(
    *,
    audio_concat: np.ndarray,
    task_id: str,
    duration: float,
    time_start: float,
    record_stop: float,
) -> None:
    """Encode and persist the playback WAV away from the asyncio event loop."""
    await asyncio.to_thread(
        _cache_recording_for_retry,
        audio_concat=audio_concat,
        task_id=task_id,
        duration=duration,
        time_start=time_start,
        record_stop=record_stop,
    )


async def _cache_upload_payload_after_wav(
    *,
    wav_cache_task: asyncio.Task[None],
    payload_bytes: bytes,
    payload_mime: str,
    task_id: str,
    duration: float,
    time_start: float,
    record_stop: float,
) -> None:
    """Reuse the upload encoding as retry payload and keep its playback WAV."""
    await wav_cache_task
    if not payload_bytes:
        return
    try:
        await asyncio.to_thread(
            write_retry_cache,
            payload_bytes,
            payload_mime,
            {
                "source_task_id": task_id,
                "record_duration_s": float(duration),
                "time_start": time_start,
                "time_stop": record_stop,
                "cache_stage": "upload_encoded",
            },
            keep_source_wav=True,
        )
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "retry_cache.upload_write_failed",
            "Failed to save retry upload cache",
            exc,
            task_id=task_id,
        )


def _consume_background_task_result(task: asyncio.Task[None]) -> None:
    """Retrieve a detached cache task result after caller cancellation."""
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
    machine: TranscriptionTaskMachine,
) -> bool:
    if hasattr(payload_buf, "seek"):
        payload_buf.seek(0)
    if Cosmic.abandon_requested or task_id in Cosmic.abandoned_task_ids:
        return False
    payload_bytes = _payload_bytes(payload_buf)

    if cache_retry_audio and payload_bytes:
        try:
            write_retry_cache(
                payload_bytes,
                payload_mime,
                {
                    "source_task_id": task_id,
                    "record_duration_s": float(duration),
                    "time_start": time_start,
                    "time_stop": record_stop,
                },
            )
        except Exception as exc:
            log_exception(
                logger,
                "WARNING",
                "retry_cache.write_failed",
                "Failed to save retry audio cache",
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
    if resolved_model.adapter_type == "qwen-audio" and context_task is None:
        context_task = asyncio.create_task(
            prefetch_request_context(),
            name=f"request_context:{task_id}",
        )
        owns_context_task = True
    captured_context, asr_context_timed_out = await _await_qwen_asr_context(
        context_task, resolved_model
    )
    recognition_context = enrich_recognition_context(
        build_recognition_context(resolved_model),
        captured_context,
    )

    await _cancel_warmup_before_request(
        getattr(Cosmic, "active_asr_warmup_task", None),
        stage="asr",
    )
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
        transport=result.transport,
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


async def _await_qwen_asr_context(
    context_task: asyncio.Task | None,
    resolved_model: ResolvedModel,
) -> tuple[PolishRequestContext | None, bool]:
    if resolved_model.adapter_type != "qwen-audio" or context_task is None:
        return None, False
    try:
        from src.transcribe.qwen_audio.qwen_audio_transcribe_http import (
            get_asr_context_capture_timeout_seconds,
            should_use_asr_context,
        )

        with use_resolved_model(resolved_model):
            if not should_use_asr_context():
                return None, False
            timeout = get_asr_context_capture_timeout_seconds()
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


async def _gather_audio_once(
    task_id: str,
    machine: TranscriptionTaskMachine,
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
    """Read from queue until finish or cancel, write file if enabled, and assemble audio.

    Returns (audio_concat, duration, time_start, record_stop, t_finish_entry, cancel_reason). If canceled, audio is empty and
    record_stop may be current time, and cancel_reason is non-None ("cancel").
    """
    time_start = 0.0
    cache: list[np.ndarray] = []
    all_data: list[np.ndarray] = []
    duration = 0.0
    file_path, file = "", None
    streaming_session: StreamingTranscriptionSession | None = None
    resolved_model: ResolvedModel | None = None
    streamed_chunks = 0

    while task := await Cosmic.queue_in.get():
        Cosmic.queue_in.task_done()
        ttype = task.get("type")
        if ttype == "begin":
            time_start = task["time"]
            from src.provider.provider_config import provider_manager

            resolved_model = provider_manager.resolve_model()
            context_task = asyncio.create_task(
                prefetch_request_context(),
                name=f"request_context:{task_id}",
            )
            Cosmic.active_context_prefetch_task = context_task
            Cosmic.active_polish_warmup_task = asyncio.create_task(
                _warm_polish_transport(context_task),
                name=f"polish_transport_warmup:{task_id}",
            )
            provider = prepare_provider_runtime(resolved_model)
            if resolved_model.input_mode is InputMode.FILE_UPLOAD:
                Cosmic.active_asr_warmup_task = asyncio.create_task(
                    provider.warm_transport(resolved_model),
                    name=f"asr_transport_warmup:{task_id}",
                )
            try:
                streaming_session = _create_streaming_session(
                    resolved_model, task_id, time_start, machine
                )
                if streaming_session is not None:
                    await streaming_session.start()
            except Exception as exc:
                streaming_session = None
                log_exception(
                    logger,
                    "WARNING",
                    "transcription.streaming_start_failed",
                    "实时转写启动失败，回退到录完上传",
                    exc,
                    task_id=task_id,
                )
        elif ttype == "data":
            if task["time"] - time_start < Config.threshold:
                cache.append(task["data"])
                continue
            if Config.save_audio and not file_path:
                file_path, file = create_file(task["data"].shape[1], time_start)
                Cosmic.audio_files[task_id] = file_path
            if cache:
                data = np.concatenate(cache)
                cache.clear()
            else:
                data = task["data"]
            # Queue data already owns its memory (the PortAudio callback copied
            # it before crossing threads), while concatenated threshold data is
            # also newly allocated.  Retaining another full copy here only
            # increases memory traffic and the recording's peak footprint.
            all_data.append(data)
            duration += len(data) / 48000
            if streaming_session is not None:
                try:
                    await streaming_session.send_audio(data)
                    streamed_chunks += 1
                    try:
                        from src.transcribe.qwen_audio_legacy.settings import (
                            should_show_realtime_logs,
                        )

                        if should_show_realtime_logs() and (
                            streamed_chunks == 1 or streamed_chunks % 20 == 0
                        ):
                            logger.debug(
                                "实时转写已发送音频块 chunks=%s duration_s=%.2f",
                                streamed_chunks,
                                duration,
                            )
                    except Exception:
                        pass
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
                        pass
                    streaming_session = None
            if Config.save_audio and file is not None:
                write_file(file, data)
        elif ttype == "finish":
            record_stop = task.get("time", time.time())
            t_finish_entry = time.time()
            if Config.save_audio and file is not None:
                finish_file(file)
            if all_data:
                audio_concat = np.concatenate(all_data)
            else:
                audio_concat = np.zeros((0, 1), dtype=np.float32)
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
        elif ttype == "cancel":
            # no audio to upload; caller will emit blank result
            now = time.time()
            if streaming_session is not None:
                try:
                    await streaming_session.cancel()
                except Exception:
                    pass
            return (
                np.zeros((0, 1), dtype=np.float32),
                duration,
                time_start,
                now,
                now,
                "cancel",
                None,
                resolved_model,
            )

    # Shouldn't reach here normally
    now = time.time()
    if streaming_session is not None:
        try:
            await streaming_session.cancel()
        except Exception:
            pass
    return (
        np.zeros((0, 1), dtype=np.float32),
        duration,
        time_start,
        now,
        now,
        "cancel",
        None,
        resolved_model,
    )


async def send_audio():
    task_id = str(uuid.uuid1())
    machine = TranscriptionTaskMachine(task_id, Cosmic.queue_out)
    await machine.begin()
    message_queued = False
    polish_prefetch_task: asyncio.Task | None = None
    wav_cache_task: asyncio.Task[None] | None = None
    upload_cache_task: asyncio.Task[None] | None = None
    try:
        from src.personalization.reflection import cancel_active_reflection

        cancel_active_reflection()
        Cosmic.transcribe_busy = True
        Cosmic.active_task_id = task_id
        current_task = asyncio.current_task()
        if current_task is not None:
            Cosmic.active_send_task = current_task
        # Gather audio once (until finish or cancel)
        (
            audio_concat,
            duration,
            time_start,
            record_stop,
            t_finish_entry,
            cancel_reason,
            streaming_session,
            resolved_model,
        ) = await _gather_audio_once(task_id, machine)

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
        wav_cache_task = asyncio.create_task(
            _cache_recording_in_worker(
                audio_concat=audio_concat,
                task_id=task_id,
                duration=duration,
                time_start=time_start,
                record_stop=record_stop,
            ),
            name=f"retry_wav:{task_id}",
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
                    "Streaming transcription failed; attempting file fallback",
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
                    await wav_cache_task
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
            # Preprocess audio and build the upload for the task-bound model.
            audio_proc, actual_sr = preprocess_audio(audio_concat)
            (
                payload_buf,
                payload_mime,
                encode_ms,
                payload_sr,
                payload_ch,
            ) = await make_audio_payload(audio_proc, actual_sr)

        payload_bytes = _payload_bytes(payload_buf)
        upload_cache_task = asyncio.create_task(
            _cache_upload_payload_after_wav(
                wav_cache_task=wav_cache_task,
                payload_bytes=payload_bytes,
                payload_mime=payload_mime,
                task_id=task_id,
                duration=duration,
                time_start=time_start,
                record_stop=record_stop,
            ),
            name=f"retry_upload:{task_id}",
        )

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
            machine=machine,
        )
        if message_queued:
            polish_prefetch_task = None
    except Exception as e:
        _emit_status_overlay("hide")
        log_exception(
            logger,
            "ERROR",
            "transcription.orchestration_failed",
            "Transcription orchestration failed",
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
        pending_cache_task = upload_cache_task or wav_cache_task
        if pending_cache_task is not None:
            try:
                await asyncio.shield(pending_cache_task)
            except asyncio.CancelledError:
                # ``to_thread`` work cannot be stopped once started.  Let its
                # atomic write finish and always retrieve its result so a
                # cancelled send cannot leak an unobserved task exception.
                pending_cache_task.add_done_callback(_consume_background_task_result)
            except Exception as exc:
                log_exception(
                    logger,
                    "WARNING",
                    "retry_cache.background_write_failed",
                    "Retry cache background write failed",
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


async def retry_latest_audio() -> None:
    task_id = str(uuid.uuid1())
    machine = TranscriptionTaskMachine(task_id, Cosmic.queue_out)
    await machine.begin()
    latest_path = get_latest_audio_path()
    if latest_path is None:
        logger.warning("没有可重试的最近录音")
        return

    try:
        from src.personalization.reflection import cancel_active_reflection

        cancel_active_reflection()
        Cosmic.transcribe_busy = True
        payload_bytes = latest_path.read_bytes()
        if not payload_bytes:
            logger.warning("最近录音缓存为空，无法重试")
            return

        now = time.time()
        payload_mime = mime_for_path(latest_path)
        logger.info("重试最近请求 path=%s task_id=%s", latest_path.name, task_id)
        await _submit_payload(
            payload_buf=io.BytesIO(payload_bytes),
            payload_mime=payload_mime,
            task_id=task_id,
            time_start=now,
            record_stop=now,
            t_finish_entry=now,
            encode_ms=0.0,
            payload_sr=None,
            payload_ch=None,
            duration=0.0,
            source="retry",
            cache_retry_audio=False,
            machine=machine,
        )
    except Exception as e:
        log_exception(
            logger,
            "ERROR",
            "transcription.retry_failed",
            "Retrying the latest recording failed",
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
