"""Run a bound file ASR request and preserve context and transport metadata."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import time
from dataclasses import replace

from src.audio.upload import FileUpload
from src.infra.transport_warmup import cancel_warmup_before_request
from src.pipeline.transcription_state import TranscriptionTaskMachine
from src.polish.llm_polish import prefetch_request_context
from src.provider.domain import InputMode, ResolvedModel, TranscriptionResult
from src.transcribe.api import transcribe_audio
from src.transcribe.context_builder import (
    build_recognition_context,
    build_recognition_options,
)
from src.transcribe.context_snapshot import recognition_snapshot
from src.transcribe.contracts import ContextCaptureStatus
from src.transcribe.providers import context_capture_policy_for_model

logger = logging.getLogger("capswriter.transcribe.file_submission")


def resolve_file_model(model: ResolvedModel) -> ResolvedModel:
    if model.input_mode is InputMode.FILE_UPLOAD:
        return model
    if InputMode.FILE_UPLOAD not in model.input_modes:
        raise RuntimeError(f"模型 {model.ref.key} 不支持文件上传，无法提交录音文件")
    from src.provider.provider_config import provider_manager

    return provider_manager.resolve_model(model.ref, InputMode.FILE_UPLOAD)


async def transcribe_file(
    *,
    upload: FileUpload,
    resolved_model: ResolvedModel,
    machine: TranscriptionTaskMachine,
    final_redecode: bool = False,
) -> TranscriptionResult | None:
    job = machine.job
    task_id = job.task_id
    if job.cancelled:
        return None
    audio = upload.audio

    max_retries = int(os.getenv("OPENAI_TRANSCRIBE_RETRIES", "3"))
    base_delay = float(os.getenv("OPENAI_TRANSCRIBE_BACKOFF_BASE", "0.05"))

    context_task = job.context_prefetch
    capture_model = resolved_model
    fell_back = resolved_model.input_mode is InputMode.LIVE_AUDIO
    resolved_model = resolve_file_model(capture_model)
    policy = context_capture_policy_for_model(capture_model)
    if policy is not None and context_task is None:
        context_task = asyncio.create_task(
            prefetch_request_context(capture_model),
            name=f"request_context:{task_id}",
        )
        job.context_prefetch = context_task
    waiting = time.monotonic()
    recognition_context = await recognition_snapshot(
        build_recognition_context(resolved_model),
        context_task,
        policy.timeout_seconds if policy is not None else None,
    )
    job.metrics["asr_context_wait_ms"] = round((time.monotonic() - waiting) * 1000, 2)
    asr_context_timed_out = (
        recognition_context.capture_status is ContextCaptureStatus.TIMED_OUT
    )

    await cancel_warmup_before_request(
        job.asr_warmup,
        stage="asr",
    )
    if job.cancelled:
        return None
    submitted_tick = time.monotonic()
    if not final_redecode or job.asr_submitted_tick is None:
        job.asr_submitted_tick = submitted_tick
    result = await transcribe_audio(
        io.BytesIO(audio.data),
        audio.mime,
        task_id,
        upload.started_at,
        upload.stopped_at,
        1 if final_redecode else max_retries,
        base_delay,
        context=recognition_context,
        options=build_recognition_options(resolved_model),
        resolved_model=resolved_model,
        revision_sink=None if final_redecode else machine.emit_revision,
    )

    request_ms = (time.monotonic() - submitted_tick) * 1000
    job.metrics["asr_file_request_ms"] = round(request_ms, 2)
    if os.getenv("CAPSWRITER_DEBUG_TIMING"):
        queue_delay_ms = job.metrics.get("recording_queue_delay_ms")
        if queue_delay_ms is None:
            queue_delay_ms = (
                max(0.0, upload.finish_received_at - upload.stopped_at) * 1000
            )
        logger.debug(
            "transcription timing task_id=%s queue_ms=%.0f encode_ms=%.0f context_ms=%.0f request_ms=%.0f size_kb=%.1f sample_rate=%s channels=%s mime=%s http2=%s",
            task_id,
            queue_delay_ms,
            audio.encode_ms,
            job.metrics["asr_context_wait_ms"],
            request_ms,
            len(audio.data) / 1024,
            audio.sample_rate,
            audio.channels,
            audio.mime,
            result.transport.get("http2"),
        )

    model_meta = dict(result.model)
    if final_redecode:
        model_meta.update(
            requested_input_mode=InputMode.LIVE_AUDIO.value, final_redecode=True
        )
    model_meta.update(
        {
            "fell_back": fell_back,
            "fallback_attempted": fell_back,
            "completed_input_mode": InputMode.FILE_UPLOAD.value,
            "asr_context_capture_timed_out": asr_context_timed_out,
            "source": "retry" if job.retry else "mic",
        }
    )
    transport = dict(result.transport)
    if upload.preprocessing:
        transport["audio_preprocessing"] = upload.preprocessing
    return replace(result, model=model_meta, transport=transport)
