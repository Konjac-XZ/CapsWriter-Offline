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
from src.polish.llm_polish import PolishRequestContext, prefetch_request_context
from src.provider.domain import InputMode, ResolvedModel, TranscriptionResult
from src.transcribe.api import transcribe_audio
from src.transcribe.context_builder import (
    build_recognition_context,
    build_recognition_options,
    enrich_recognition_context,
)
from src.transcribe.providers import context_capture_policy_for_model

logger = logging.getLogger("capswriter.transcribe.file_submission")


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
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
        # The optional prefetch was cancelled, not the dictation.
        return None, False
    except Exception:
        return None, False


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
        return None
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
    transport = dict(result.transport)
    if upload.preprocessing:
        transport["audio_preprocessing"] = upload.preprocessing
    return replace(result, model=model_meta, transport=transport)
