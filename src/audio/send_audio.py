import os
import io
import asyncio
import time
from contextlib import asynccontextmanager, contextmanager, nullcontext
from collections.abc import AsyncIterator, Callable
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
    TranscriptionOutcome,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.provider.provider_settings import use_resolved_model
from src.infra.cosmic import Cosmic
from src.audio.create_file import create_file
from src.audio.finish_file import finish_file
from src.audio.retry_cache import (
    RetryRecording,
    reserve_latest_recording,
    mime_for_path,
    write_recording_archive,
    write_optional_trimmed_recording,
)
from src.audio.write_file import write_file
from src.audio.silence import DetectionStatus, PreparedAudio, prepare_audio
from src.audio.recording_decode import decode_recording, payload_duration_seconds
from src.audio.recording import discard_input_ready
from src.infra.config import config as Config
from src.infra.runtime_logging import log_event, log_exception
import logging
from src.pipeline.dictation import DictationTask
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
from src.transcribe.providers import context_capture_policy_for_model
from src.transcribe.streaming import StreamingTranscriptionSession
from src.tsf_ipc import get_tsf_speech_tip_bridge
from src.polish.llm_polish import (
    PolishRequestContext,
    prefetch_request_context,
    should_polish_text,
)
from src.polish.providers import PolishProviderConfig, get_polish_provider
from src.infra.async_submission import consume_detached_task
from src.infra.transport_warmup import (
    TransportWarmupResult,
    cancel_warmup_before_request,
)

logger = logging.getLogger("capswriter.audio.send_audio")


@dataclass(frozen=True, slots=True)
class EncodedAudio:
    data: bytes
    mime: str
    encode_ms: float
    sample_rate: int | None
    channels: int | None


@dataclass(frozen=True, slots=True, kw_only=True)
class FileUpload:
    audio: EncodedAudio
    started_at: float
    stopped_at: float
    finish_received_at: float
    duration: float
    preprocessing: dict[str, object] | None = None

    @property
    def submitted_duration(self) -> float:
        if self.preprocessing is None:
            return self.duration
        return cast(float, self.preprocessing["submitted_duration_seconds"])


@dataclass(frozen=True, slots=True)
class RecordingOptions:
    trim_long_pauses: bool
    long_pause_ms: int = 1000
    speech_pad_ms: int = 150
    boundary_silence_ms: int = 100
    auto_speed: float = 1.0


@dataclass(frozen=True, slots=True, kw_only=True)
class CapturedRecording:
    audio: np.ndarray
    duration: float
    started_at: float
    stopped_at: float
    finish_received_at: float
    options: RecordingOptions
    model: ResolvedModel | None
    streaming_session: StreamingTranscriptionSession | None = None
    cancelled: bool = False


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
    job: DictationTask,
    time_start: float,
) -> EncodedAudio:
    """Archive the full recording; reuse this payload when no shortening is needed."""
    task_id = job.task_id
    await asyncio.to_thread(reserve_latest_recording, task_id, time_start, job.mode)
    audio_proc, actual_sr = preprocess_audio(audio_concat)
    (
        payload_buf,
        payload_mime,
        encode_ms,
        payload_sr,
        payload_ch,
    ) = await make_audio_payload(audio_proc, actual_sr)
    encoded = EncodedAudio(
        _payload_bytes(payload_buf), payload_mime, encode_ms, payload_sr, payload_ch
    )
    if audio_concat.size == 0 or not encoded.data:
        return encoded
    if payload_mime != "audio/mpeg":
        log_event(
            logger,
            "WARNING",
            "recording.mp3_fallback",
            "MP3 编码不可用，录音已回落为 WAV",
            task_id=task_id,
        )
    try:
        job.recording_path = await asyncio.to_thread(
            write_recording_archive,
            encoded.data,
            encoded.mime,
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
    return encoded


async def _prepare_file_upload(
    audio: np.ndarray,
    original: EncodedAudio,
    *,
    job: DictationTask,
    options: RecordingOptions,
) -> tuple[EncodedAudio, PreparedAudio]:
    task_id = job.task_id
    analysis = await asyncio.to_thread(
        prepare_audio,
        audio,
        48000,
        trim_enabled=options.trim_long_pauses,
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
    if not analysis.changed or job.cancelled:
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
    return EncodedAudio(payload, mime, elapsed, rate, channels), analysis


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
    payload: EncodedAudio, job: DictationTask, recorded_at: float
) -> None:
    worker = asyncio.create_task(
        asyncio.to_thread(
            _store_trimmed_recording,
            payload.data,
            payload.mime,
            task_id=job.task_id,
            recorded_at=recorded_at,
            optional_original=job.saved_audio_path,
        )
    )
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        worker.add_done_callback(consume_detached_task)
        raise


async def _publish_result(
    machine: TranscriptionTaskMachine,
    result: TranscriptionResult,
    stopped_at: float,
    duration: float,
    submitted_duration: float,
) -> bool:
    """Transfer pending context and warm-up only when a final event takes them."""
    job = machine.job
    attach = bool(result.text and should_polish_text(result.text))
    emitted = await machine.emit_result(
        result,
        recording_stopped_at=stopped_at,
        audio_duration_seconds=duration,
        submitted_audio_duration_seconds=submitted_duration,
        polish_prefetch_task=job.context_prefetch if attach else None,
        polish_warmup_task=job.polish_warmup if attach else None,
    )
    if emitted and attach:
        job.context_prefetch = None
        job.polish_warmup = None
    return emitted


async def _submit_payload(
    *,
    upload: FileUpload,
    resolved_model: ResolvedModel,
    machine: TranscriptionTaskMachine,
) -> bool:
    job = machine.job
    task_id = job.task_id
    if job.cancelled:
        return False
    audio = upload.audio

    max_retries = int(os.getenv("OPENAI_TRANSCRIBE_RETRIES", "3"))
    base_delay = float(os.getenv("OPENAI_TRANSCRIBE_BACKOFF_BASE", "0.05"))

    context_task = job.context_prefetch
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
        job.context_prefetch = context_task
    captured_context, asr_context_timed_out = await _await_asr_context(
        context_task, capture_model
    )
    recognition_context = enrich_recognition_context(
        build_recognition_context(resolved_model),
        captured_context,
    )

    await cancel_warmup_before_request(
        job.asr_warmup,
        stage="asr",
    )
    if job.cancelled:
        return False
    t_presubmit = time.time()
    result = await transcribe_audio(
        io.BytesIO(audio.data),
        audio.mime,
        task_id,
        upload.started_at,
        upload.stopped_at,
        max_retries,
        base_delay,
        context=recognition_context,
        options=build_recognition_options(resolved_model),
        resolved_model=resolved_model,
        revision_sink=machine.emit_revision,
    )
    if job.cancelled:
        await machine.cancel(CancellationReason.USER_ABORT, result.timing)
        return False

    if os.getenv("CAPSWRITER_DEBUG_TIMING"):
        submitted = result.timing.submitted_at or result.timing.completed_at
        pre_submit_ms = (submitted - t_presubmit) * 1000.0
        queue_delay_ms = (upload.finish_received_at - upload.stopped_at) * 1000.0
        upload_s = result.timing.completed_at - submitted
        total_s = result.timing.completed_at - upload.stopped_at
        http2_flag = result.transport.get("http2")
        logger.debug(
            "transcription timing queue_ms=%.0f encode_ms=%.0f pre_submit_ms=%.0f upload_s=%.2f total_s=%.2f size_kb=%.1f sample_rate=%s channels=%s mime=%s http2=%s",
            queue_delay_ms,
            audio.encode_ms,
            pre_submit_ms,
            upload_s,
            total_s,
            len(audio.data) / 1024,
            audio.sample_rate,
            audio.channels,
            audio.mime,
            http2_flag,
        )

    model_meta = dict(result.model)
    model_meta.update(
        {
            "fell_back": fell_back,
            "fallback_attempted": fell_back,
            "completed_input_mode": InputMode.FILE_UPLOAD.value,
            "asr_context_capture_timed_out": asr_context_timed_out,
            "source": "retry" if job.retry else "mic",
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
            **(
                {"audio_preprocessing": upload.preprocessing}
                if upload.preprocessing
                else {}
            ),
        },
        model=model_meta,
    )
    return await _publish_result(
        machine,
        result,
        upload.stopped_at,
        upload.duration,
        upload.submitted_duration,
    )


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
                "启用实时转写链路 provider=%s task_id=%s",
                provider.name(),
                machine.task_id,
            )
    except Exception:
        pass
    return provider.create_bound_streaming_session(
        resolved_model,
        machine.task_id,
        time_start,
        revision_sink=machine.emit_revision,
    )


async def _open_recording_session(
    time_start: float, machine: TranscriptionTaskMachine
) -> tuple[ResolvedModel, StreamingTranscriptionSession | None]:
    from src.provider.provider_config import provider_manager

    task_id = machine.task_id
    resolved_model = provider_manager.resolve_model()
    context_task = asyncio.create_task(
        prefetch_request_context(resolved_model), name=f"request_context:{task_id}"
    )
    machine.job.context_prefetch = context_task
    machine.job.polish_warmup = asyncio.create_task(
        _warm_polish_transport(context_task), name=f"polish_transport_warmup:{task_id}"
    )
    with use_resolved_model(resolved_model):
        provider = prepare_provider_runtime(resolved_model)
        if resolved_model.input_mode is InputMode.FILE_UPLOAD:
            machine.job.asr_warmup = asyncio.create_task(
                provider.warm_transport(resolved_model),
                name=f"asr_transport_warmup:{task_id}",
            )
        streaming_session = None
        try:
            streaming_session = _create_streaming_session(
                resolved_model, time_start, machine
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
    machine: TranscriptionTaskMachine,
) -> CapturedRecording:
    """Consume only this recording's blocks and finalize optional output on every exit."""
    time_start = 0.0
    recording_id = None
    task_id = machine.task_id
    options: RecordingOptions | None = None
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
            machine.job.saved_audio_path = Path(file_path)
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
                if options is not None:
                    raise RuntimeError("A recording received a second begin marker")
                recording_id = task.get("recording_id")
                if recording_id is not None and recording_id != task_id:
                    logger.debug(
                        "Discarded stale recording begin marker id=%s", recording_id
                    )
                    continue
                time_start = task["time"]
                options = RecordingOptions(
                    trim_long_pauses=bool(
                        task.get("trim_long_pauses", Config.trim_long_pauses)
                    ),
                    long_pause_ms=task.get("long_pause_ms", Config.long_pause_ms),
                    speech_pad_ms=task.get("speech_pad_ms", Config.speech_pad_ms),
                    boundary_silence_ms=task.get(
                        "boundary_silence_ms", Config.boundary_silence_ms
                    ),
                    auto_speed=task.get("auto_speed", Config.auto_speed),
                )
                resolved_model, streaming_session = await _open_recording_session(
                    time_start, machine
                )
                continue
            if options is None or task.get("recording_id") != recording_id:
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
                    return CapturedRecording(
                        audio=np.zeros((0, 1), dtype=np.float32),
                        duration=duration,
                        started_at=time_start,
                        stopped_at=record_stop,
                        finish_received_at=t_finish_entry,
                        options=options,
                        model=resolved_model,
                        cancelled=True,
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
                return CapturedRecording(
                    audio=audio_concat,
                    duration=duration,
                    started_at=time_start,
                    stopped_at=record_stop,
                    finish_received_at=t_finish_entry,
                    options=options,
                    model=resolved_model,
                    streaming_session=streaming_session,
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
                    machine.job.saved_audio_path = None
                    if file_path is not None:
                        Path(file_path).unlink(missing_ok=True)


@asynccontextmanager
async def _sender(job: DictationTask) -> AsyncIterator[TranscriptionTaskMachine]:
    """Own one ASR producer through its terminal event and background cleanup."""
    machine = TranscriptionTaskMachine(job, Cosmic.queue_out)
    started_at = time.time()
    job.sender = asyncio.current_task()
    try:
        await machine.begin()
        try:
            get_tsf_speech_tip_bridge().reset_route_log()
        except Exception:
            logger.warning("重置 TSF 路由日志失败，继续转录", exc_info=True)
        yield machine
        if not machine.terminal and not job.cancelled:
            raise RuntimeError("ASR sender exited without a terminal event")
    except asyncio.CancelledError:
        if not machine.terminal:
            job.request_cancel()
        raise
    except Exception as exc:
        log_exception(
            logger,
            "ERROR",
            "transcription.retry_failed"
            if job.retry
            else "transcription.orchestration_failed",
            "重试最近录音失败" if job.retry else "转录流程执行失败",
            exc,
            task_id=job.task_id,
        )
        if not machine.terminal and not job.cancelled:
            failure = TranscriptionFailure.create(
                FailureCategory.INTERNAL,
                FailureCode.INTERNAL_ERROR,
                "重试转录失败，请稍后再试" if job.retry else "转录处理失败，请稍后重试",
                retryable=False,
                provider_code=type(exc).__name__,
            )
            await machine.emit_result(
                TranscriptionResult.failure(
                    failure, TranscriptionTiming(started_at, None, time.time())
                )
            )
    finally:
        try:
            if not machine.terminal:
                await machine.cancel(
                    CancellationReason.USER_ABORT,
                    TranscriptionTiming(started_at, None, time.time()),
                )
        finally:
            discard_input_ready(job.task_id)
            for task in (job.context_prefetch, job.asr_warmup, job.polish_warmup):
                if task is not None:
                    if not task.done():
                        task.cancel()
                    task.add_done_callback(consume_detached_task)
            job.context_prefetch = job.asr_warmup = job.polish_warmup = None
            Cosmic.dictation.finish_sender(job)


async def send_audio(*, job: DictationTask) -> None:
    task_id = job.task_id
    async with _sender(job) as machine:
        recording = await _gather_audio_once(machine)
        job.start_recognition()
        if recording.cancelled:
            if job.cancelled:
                return
            now = time.time()
            await machine.cancel(
                CancellationReason.INPUT_CANCELLED,
                TranscriptionTiming(recording.started_at or now, None, now),
            )
            return

        logger.debug(
            "录音已结束 duration_s=%.2f task_id=%s", recording.duration, task_id
        )
        with (
            use_resolved_model(recording.model)
            if recording.model is not None
            else nullcontext()
        ):
            archive_task = asyncio.create_task(
                _prepare_and_archive_recording(
                    audio_concat=recording.audio,
                    job=job,
                    time_start=recording.started_at,
                ),
                name=f"recording_archive:{task_id}",
            )
        Cosmic.dictation.track_archive(job, archive_task)
        try:
            await _recognize_recording(machine, recording, archive_task)
        finally:
            try:
                await asyncio.shield(archive_task)
            except asyncio.CancelledError:
                # ``to_thread`` work cannot be stopped once started.  Let its
                # atomic write finish and always retrieve its result so a
                # cancelled send cannot leak an unobserved task exception.
                archive_task.add_done_callback(consume_detached_task)
            except Exception as exc:
                log_exception(
                    logger,
                    "WARNING",
                    "recording.archive_background_failed",
                    "录音后台持久化失败",
                    exc,
                    task_id=task_id,
                )


async def _recognize_recording(
    machine: TranscriptionTaskMachine,
    recording: CapturedRecording,
    archive_task: asyncio.Task[EncodedAudio],
) -> None:
    job = machine.job
    task_id = job.task_id
    resolved_model = recording.model
    streaming_session = recording.streaming_session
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
            if job.cancelled:
                return
            can_file_fallback = bool(
                resolved_model is not None
                and InputMode.FILE_UPLOAD in resolved_model.input_modes
            )
            if realtime_result.outcome in {
                TranscriptionOutcome.SUCCESS,
                TranscriptionOutcome.CANCELLED,
            } or (
                not can_file_fallback
                and realtime_result.outcome
                in {TranscriptionOutcome.EMPTY, TranscriptionOutcome.FAILURE}
            ):
                with _timed_realtime_step("queue_final_result"):
                    await _publish_result(
                        machine,
                        realtime_result,
                        recording.stopped_at,
                        recording.duration,
                        recording.duration,
                    )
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
            recording.audio,
            original_payload,
            job=job,
            options=recording.options,
        )

    if analysis.changed and not job.cancelled:
        await _persist_trimmed_recording(prepared_payload, job, recording.started_at)

    if job.cancelled:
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
            duration_seconds=recording.duration,
            audio_preprocessing=skipped_diagnostics,
        )
        now = time.time()
        await machine.emit_result(
            TranscriptionResult.empty(
                TranscriptionTiming(recording.started_at, None, now),
                transport={"audio_preprocessing": skipped_diagnostics},
            )
        )
        return

    await _submit_payload(
        upload=FileUpload(
            audio=prepared_payload,
            started_at=recording.started_at,
            stopped_at=recording.stopped_at,
            finish_received_at=recording.finish_received_at,
            duration=recording.duration,
            preprocessing=analysis.diagnostics(),
        ),
        resolved_model=resolved_model,
        machine=machine,
    )


async def retry_latest_audio(recording: RetryRecording, *, job: DictationTask) -> None:
    task_id = job.task_id
    async with _sender(job) as machine:
        if not job.retry or job.mode != recording.mode:
            raise ValueError("Retry must preserve the archived recording mode")
        latest_path = job.recording_path = recording.path
        if job.cancelled:
            return
        from src.infra.config import ClientConfig, postprocessing_snapshot

        settings = ClientConfig.model_validate(postprocessing_snapshot())
        retry_options = RecordingOptions(
            settings.trim_long_pauses,
            settings.long_pause_ms,
            settings.speech_pad_ms,
            settings.boundary_silence_ms,
            settings.auto_speed,
        )
        process_enabled = (
            retry_options.trim_long_pauses or retry_options.auto_speed > 1.0
        )
        payload_bytes = await asyncio.to_thread(latest_path.read_bytes)
        if not payload_bytes:
            raise ValueError("最近录音缓存为空，无法重试")

        now = time.time()
        encoded = EncodedAudio(
            payload_bytes, mime_for_path(latest_path), 0.0, None, None
        )
        logger.info("重试最近请求 path=%s task_id=%s", latest_path.name, task_id)
        from src.provider.provider_config import provider_manager

        resolved_model = provider_manager.resolve_model()
        preprocessing = None
        duration = 0.0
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
                        encoded,
                        job=job,
                        options=retry_options,
                    )
                encoded = prepared
                preprocessing = analysis.diagnostics()
                preprocessing["explicit_retry"] = True
                duration = analysis.original_duration_seconds
                if analysis.changed and not job.cancelled:
                    try:
                        await _complete_file_io(
                            write_optional_trimmed_recording,
                            latest_path,
                            encoded.data,
                            encoded.mime,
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
            upload=FileUpload(
                audio=encoded,
                started_at=now,
                stopped_at=now,
                finish_received_at=now,
                duration=duration,
                preprocessing=preprocessing,
            ),
            resolved_model=resolved_model,
            machine=machine,
        )
