"""Orchestrate one live dictation or retry through a single ASR terminal event."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext

from src.audio.collection import CapturedRecording, gather_audio_once
from src.audio.recording import snapshot_recording_options
from src.audio.recording_archive import (
    persist_retry_copy,
    persist_trimmed_recording,
    prepare_and_archive_recording,
)
from src.audio.retry_cache import RetryRecording
from src.audio.silence import DetectionStatus
from src.audio.upload import (
    EncodedAudio,
    FileUpload,
    prepare_file_upload,
    prepare_retry_upload,
)
from src.infra.async_submission import cancel_background, wait_for_completion
from src.pipeline.channels import DictationChannels
from src.infra.runtime_logging import log_event, log_exception
from src.pipeline.dictation import DictationTask
from src.pipeline.transcription_state import TranscriptionTaskMachine
from src.polish.llm_polish import should_polish_text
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
from src.transcribe.file_submission import transcribe_file
from src.transcribe.live import finish_stream, timed_realtime_step
from src.tsf_ipc import get_tsf_speech_tip_bridge

logger = logging.getLogger("capswriter.audio.send_audio")


@asynccontextmanager
async def _sender(
    job: DictationTask, channels: DictationChannels
) -> AsyncIterator[TranscriptionTaskMachine]:
    """Own one ASR producer through its terminal event and background cleanup."""
    machine = TranscriptionTaskMachine(job, channels.queue_out)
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
                    failure,
                    TranscriptionTiming.from_wall_clock(started_at, None, time.time()),
                )
            )
    finally:
        try:
            if not machine.terminal:
                await machine.cancel(
                    CancellationReason.USER_ABORT,
                    TranscriptionTiming.from_wall_clock(started_at, None, time.time()),
                )
        finally:
            channels.capture.discard_input_ready(job.task_id)
            cancel_background(job.asr_warmup)
            cancel_background(job.polish_warmup)
            cancel_background(job.context_prefetch)
            job.context_prefetch = job.asr_warmup = job.polish_warmup = None
            channels.dictation.finish_sender(job)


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
    result = await transcribe_file(
        upload=upload, resolved_model=resolved_model, machine=machine
    )
    if result is None:
        return False
    if machine.job.cancelled:
        await machine.cancel(CancellationReason.USER_ABORT, result.timing)
        return False
    return await _publish_result(
        machine, result, upload.stopped_at, upload.duration, upload.submitted_duration
    )


@asynccontextmanager
async def _archiving(
    job: DictationTask,
    recording: CapturedRecording,
    channels: DictationChannels,
    file_model: ResolvedModel | None = None,
) -> AsyncIterator[asyncio.Task[EncodedAudio]]:
    # Bind the original model when spawning the encoder even if the GUI switches
    # models while a real-time result is already being delivered.
    model = file_model or recording.model
    with use_resolved_model(model) if model is not None else nullcontext():
        archive = asyncio.create_task(
            prepare_and_archive_recording(
                audio_concat=recording.audio,
                job=job,
                time_start=recording.started_at,
            ),
            name=f"recording_archive:{job.task_id}",
        )
    channels.dictation.track_archive(job, archive)
    try:
        yield archive
    finally:
        try:
            await wait_for_completion(archive)
        except Exception as exc:
            # A successful live transcript remains usable on a storage failure.
            log_exception(
                logger,
                "WARNING",
                "recording.archive_background_failed",
                "录音后台持久化失败",
                exc,
                task_id=job.task_id,
            )


async def send_audio(*, job: DictationTask, channels: DictationChannels) -> None:
    async with _sender(job, channels) as machine:
        recording = await gather_audio_once(machine)
        job.start_recognition()
        if recording.cancelled:
            if not job.cancelled:
                await machine.cancel(
                    CancellationReason.INPUT_CANCELLED,
                    TranscriptionTiming.from_wall_clock(
                        recording.started_at, None, time.time()
                    ),
                )
            return

        logger.debug(
            "录音已结束 duration_s=%.2f task_id=%s", recording.duration, job.task_id
        )
        async with _archiving(
            job, recording, channels, machine.final_file_model
        ) as archive:
            if machine.final_file_model is not None:
                await _complete_hybrid(
                    machine, recording, archive, machine.final_file_model
                )
                return
            if await _complete_live(machine, recording):
                return
            await _recognize_file(machine, recording, archive)


async def _complete_hybrid(
    machine: TranscriptionTaskMachine,
    recording: CapturedRecording,
    archive: asyncio.Task[EncodedAudio],
    file_model: ResolvedModel,
) -> None:
    """Keep the live result as a backup, publish only one authoritative text."""
    live = (
        await finish_stream(recording.streaming_session, machine.task_id)
        if recording.streaming_session is not None
        else None
    )
    if machine.job.cancelled:
        return
    if live is not None and live.outcome is TranscriptionOutcome.CANCELLED:
        await machine.emit_result(live)
        return

    try:
        # Reuse the complete original payload without VAD cuts or speed changes.
        audio = await asyncio.shield(archive)
        if machine.job.cancelled:
            return
        if not audio.data:
            raise ValueError("Empty full-recording payload")
        with use_resolved_model(file_model):
            result = await transcribe_file(
                upload=FileUpload(
                    audio=audio,
                    started_at=recording.started_at,
                    stopped_at=recording.stopped_at,
                    finish_received_at=recording.finish_received_at,
                    duration=recording.duration,
                ),
                resolved_model=file_model,
                machine=machine,
                final_redecode=True,
            )
    except Exception as exc:
        if live is None or live.outcome is not TranscriptionOutcome.SUCCESS:
            raise
        log_exception(
            logger,
            "WARNING",
            "transcription.final_redecode_failed",
            "整段重识别异常，保留实时结果",
            exc,
            task_id=machine.task_id,
        )
        result = live
    if machine.job.cancelled or result is None:
        return
    if (
        result.outcome in (TranscriptionOutcome.EMPTY, TranscriptionOutcome.FAILURE)
        and live is not None
        and live.outcome is TranscriptionOutcome.SUCCESS
    ):
        logger.warning(
            "整段重识别未返回可用文字，保留实时结果 task_id=%s outcome=%s",
            machine.task_id,
            result.outcome.value,
        )
        result = live
    await _publish_result(
        machine, result, recording.stopped_at, recording.duration, recording.duration
    )


async def _complete_live(
    machine: TranscriptionTaskMachine, recording: CapturedRecording
) -> bool:
    """Return False only when file recognition is still needed."""
    if recording.streaming_session is None:
        return False
    result = await finish_stream(recording.streaming_session, machine.task_id)
    if machine.job.cancelled:
        return True
    if result is None:
        return False
    can_upload = (
        recording.model is not None
        and InputMode.FILE_UPLOAD in recording.model.input_modes
    )
    if can_upload and result.outcome in (
        TranscriptionOutcome.EMPTY,
        TranscriptionOutcome.FAILURE,
    ):
        failure = result.failure
        logger.debug(
            "实时转写未完成，回退到文件上传 task_id=%s outcome=%s status=%s error=%r "
            "reconnect_attempted=%s audio_bytes_sent=%s events=%s",
            machine.task_id,
            result.outcome.value,
            failure.http_status if failure else result.transport.get("http_status"),
            failure.safe_message if failure else result.transport.get("error"),
            bool(result.transport.get("reconnect_attempted")),
            result.transport.get("audio_bytes_sent", 0),
            result.transport.get("event_types"),
        )
        return False
    with timed_realtime_step("queue_final_result"):
        await _publish_result(
            machine,
            result,
            recording.stopped_at,
            recording.duration,
            recording.duration,
        )
    return True


async def _recognize_file(
    machine: TranscriptionTaskMachine,
    recording: CapturedRecording,
    archive_task: asyncio.Task[EncodedAudio],
) -> None:
    job = machine.job
    task_id = job.task_id
    resolved_model = recording.model
    if resolved_model is None:
        raise RuntimeError("录音任务没有绑定转录模型")
    if InputMode.FILE_UPLOAD not in resolved_model.input_modes:
        raise RuntimeError(
            f"模型 {resolved_model.ref.key} 的实时转写失败，且不支持文件上传回退"
        )
    if resolved_model.input_mode is InputMode.LIVE_AUDIO:
        await machine.begin_fallback()
    if job.cancelled:
        return
    with use_resolved_model(resolved_model):
        original_payload = await asyncio.shield(archive_task)
        prepared_payload, analysis = await prepare_file_upload(
            recording.audio,
            original_payload,
            job=job,
            options=recording.options,
        )

    if analysis.changed and not job.cancelled:
        await persist_trimmed_recording(prepared_payload, job, recording.started_at)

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
                TranscriptionTiming.from_wall_clock(recording.started_at, None, now),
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
            shortened=analysis.changed,
        ),
        resolved_model=resolved_model,
        machine=machine,
    )


async def retry_latest_audio(
    recording: RetryRecording, *, job: DictationTask, channels: DictationChannels
) -> None:
    from src.provider.provider_config import provider_manager

    async with _sender(job, channels) as machine:
        if not job.retry or job.mode != recording.mode:
            raise ValueError("Retry must preserve the archived recording mode")
        job.recording_path = recording.path
        if job.cancelled:
            return
        options = snapshot_recording_options()
        logger.info("重试最近请求 path=%s task_id=%s", recording.path.name, job.task_id)
        model = provider_manager.resolve_model()
        with use_resolved_model(model):
            upload = await prepare_retry_upload(recording.path, job, options)
        if upload.shortened and not job.cancelled:
            await persist_retry_copy(job, recording.path, upload.audio)
        if not job.cancelled:
            await _submit_payload(upload=upload, resolved_model=model, machine=machine)
