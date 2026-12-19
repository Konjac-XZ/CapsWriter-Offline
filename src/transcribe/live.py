"""Bind the recognition model once and supervise the live transport."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import contextmanager

from src.infra.async_submission import wait_for_completion
from src.infra.runtime_logging import log_exception
from src.infra.transport_warmup import TransportWarmupResult
from src.pipeline.transcription_state import TranscriptionTaskMachine
from src.polish.llm_polish import PolishRequestContext, prefetch_request_context
from src.polish.providers import PolishProviderConfig, get_polish_provider
from src.provider.domain import InputMode, ResolvedModel, TranscriptionResult
from src.provider.provider_settings import use_resolved_model
from src.transcribe.api import prepare_provider_runtime
from src.transcribe.context_builder import build_recognition_context
from src.transcribe.context_snapshot import recognition_snapshot
from src.transcribe.providers import TranscriptionProvider
from src.transcribe.streaming import StreamingTranscriptionSession

logger = logging.getLogger("capswriter.transcribe.live")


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


def realtime_debug_enabled() -> bool:
    try:
        from src.transcribe.qwen_audio_legacy.settings import (
            should_show_realtime_logs,
        )

        return should_show_realtime_logs()
    except Exception:
        return False


@contextmanager
def timed_realtime_step(name: str):
    start = time.perf_counter()
    try:
        yield
    finally:
        if realtime_debug_enabled():
            logger.debug(
                "[timing][realtime-send] %s %.1fms",
                name,
                (time.perf_counter() - start) * 1000.0,
            )


async def cancel_stream(session: StreamingTranscriptionSession) -> None:
    """Best-effort release. A provider cleanup error cannot change task intent."""
    try:
        await wait_for_completion(asyncio.create_task(session.cancel()))
    except asyncio.CancelledError:
        owner = asyncio.current_task()
        if owner is not None and owner.cancelling():
            raise
    except Exception:
        logger.debug("关闭实时音频流失败", exc_info=True)


async def open_recording_session(
    time_start: float, machine: TranscriptionTaskMachine
) -> tuple[ResolvedModel, StreamingTranscriptionSession | None]:
    model, opening = await begin_recording_session(time_start, machine)
    return model, await opening if opening is not None else None


async def begin_recording_session(
    time_start: float, machine: TranscriptionTaskMachine
) -> tuple[ResolvedModel, asyncio.Task[StreamingTranscriptionSession | None] | None]:
    """Bind settings before the first yield. Only the handshake runs in parallel."""
    from src.provider.provider_config import provider_manager

    task_id = machine.task_id
    resolved_model = provider_manager.resolve_model()
    if (
        resolved_model.input_mode is InputMode.LIVE_AUDIO
        and resolved_model.final_redecode
        and InputMode.FILE_UPLOAD in resolved_model.input_modes
    ):
        # Bind both mode-specific settings before opening the live connection.
        machine.final_file_model = provider_manager.resolve_model(
            resolved_model.ref, InputMode.FILE_UPLOAD
        )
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
            return resolved_model, None

        return resolved_model, asyncio.create_task(
            _start_stream(time_start, machine, resolved_model, provider, context_task),
            name=f"asr_open:{task_id}",
        )


async def _start_stream(
    time_start: float,
    machine: TranscriptionTaskMachine,
    resolved_model: ResolvedModel,
    provider: TranscriptionProvider,
    context_task: asyncio.Task[PolishRequestContext | None],
) -> StreamingTranscriptionSession | None:
    task_id = machine.task_id
    owner = asyncio.current_task()
    with use_resolved_model(resolved_model):
        streaming_session = None
        try:
            policy = provider.context_capture_policy(resolved_model)
            waiting = time.monotonic()
            context = await recognition_snapshot(
                build_recognition_context(resolved_model),
                context_task,
                policy.timeout_seconds if policy is not None else None,
            )
            machine.job.metrics["asr_live_context_wait_ms"] = round(
                (time.monotonic() - waiting) * 1000, 2
            )
            if machine.job.cancelled or (owner and owner.cancelling()):
                return None
            if realtime_debug_enabled():
                logger.debug(
                    "启用实时转写链路 provider=%s task_id=%s", provider.name(), task_id
                )
            streaming_session = provider.create_bound_streaming_session(
                resolved_model,
                task_id,
                time_start,
                context=context,
                revision_sink=machine.emit_live_revision,
            )
            machine.job.asr_submitted_tick = time.monotonic()
            async with asyncio.timeout(30):
                await streaming_session.start()
        except BaseException as exc:
            if streaming_session is not None:
                await cancel_stream(streaming_session)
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
        else:
            # Some transports suppress cancellation while unwinding a connect.
            # Never transfer a session after the recorder has given up on it.
            if machine.job.cancelled or (owner and owner.cancelling()):
                await cancel_stream(streaming_session)
                return None
    return streaming_session


async def finish_stream(
    session: StreamingTranscriptionSession, task_id: str
) -> TranscriptionResult | None:
    """Transfer ownership to finish or close the transport on every exceptional exit."""
    try:
        with timed_realtime_step("streaming_session.finish"):
            return await session.finish()
    except BaseException as exc:
        await cancel_stream(session)
        if not isinstance(exc, Exception):
            raise
        log_exception(
            logger,
            "WARNING",
            "transcription.streaming_finish_failed",
            "流式转录失败，正在尝试回退到文件转录",
            exc,
            task_id=task_id,
        )
        return None
