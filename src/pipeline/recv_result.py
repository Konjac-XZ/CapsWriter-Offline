"""Consume typed transcription events and own delivery side effects."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager

import clipman

from src.audio.rename_audio import rename_audio
from src.infra.config import config as Config
from src.infra.cosmic import Cosmic
from src.infra.daily_input_stats import record_input_characters
from src.infra.gui_output import gui_event, gui_log_event
from src.infra.runtime_logging import log_event, log_exception
from src.pipeline.dictation import DeliveryOutcome, DictationTask, Phase
from src.pipeline.final_text import FinalText
from src.infra.async_submission import cancel_background
from src.pipeline.type_result import type_result
from src.pipeline.write_md import write_md
from src.polish.history import record_finalized_text
from src.transcribe.events import (
    TranscriptionCancelledEvent,
    TranscriptionEmptyEvent,
    TranscriptionEvent,
    TranscriptionFailureEvent,
    TranscriptionFinalEvent,
    TranscriptionRevisionEvent,
)
from src.tsf_ipc import get_tsf_speech_tip_bridge
from src.tsf_ipc.protocol import CompositionStyle

logger = logging.getLogger("capswriter.pipeline.recv_result")


def _emit_status_overlay(action: str, state: str | None = None) -> None:
    if not Config.show_listening_overlay:
        return
    payload: dict[str, object] = {"action": action}
    if state is not None:
        payload["state"] = state
    gui_event("status_overlay", **payload)


async def _cancel_composition(tsf_bridge, task_id: str) -> bool:
    try:
        return bool(await tsf_bridge.cancel(task_id))
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "delivery.composition_cancel_failed",
            "取消未完成的 TSF 输入失败",
            exc,
            task_id=task_id,
        )
        return False


async def _handle_revision(
    tsf_bridge, event: TranscriptionRevisionEvent, job: DictationTask
) -> None:
    revision = event.revision
    if revision is None or job.cancelled:
        return
    # Revisions only update an uncommitted TSF composition. When TSF has no
    # foreground context, retain the hypothesis in bridge/overlay state and
    # wait for one authoritative final paste; never append keyboard text.
    applied = await tsf_bridge.begin_or_revise(
        event.task_id,
        revision.text,
        CompositionStyle.TRANSCRIPTION,
    )
    log_event(
        logger,
        "TRACE",
        "transcription.revision_applied"
        if applied
        else "transcription.revision_deferred",
        "Transcription revision processed",
        task_id=event.task_id,
        stability=revision.stability.value,
        chars=len(revision.text),
    )


async def _deliver_final(tsf_bridge, job: DictationTask, text: str) -> DeliveryOutcome:
    task_id = job.task_id
    if job.cancelled:
        await _cancel_composition(tsf_bridge, task_id)
        return DeliveryOutcome.CANCELLED
    if tsf_bridge.owns_task(task_id):
        if await tsf_bridge.commit(task_id, text, cancelled=lambda: job.cancelled):
            return DeliveryOutcome.COMMITTED
        rolled_back = await _cancel_composition(tsf_bridge, task_id)
        if job.cancelled:
            return DeliveryOutcome.CANCELLED
        if not rolled_back:
            return DeliveryOutcome.SUPPRESSED
    elif tsf_bridge.take_failed_termination_rollback(task_id):
        return DeliveryOutcome.SUPPRESSED

    def allow_input() -> bool:
        return tsf_bridge.can_fallback_to_foreground(task_id) and not job.cancelled

    try:
        if not allow_input() or not await type_result(text, allow_input=allow_input):
            if job.cancelled:
                return DeliveryOutcome.CANCELLED
            return DeliveryOutcome.TARGET_CHANGED
    except Exception as exc:
        log_exception(
            logger,
            "ERROR",
            "delivery.fallback_paste_failed",
            "粘贴最终转录结果失败",
            exc,
            task_id=task_id,
        )
        return DeliveryOutcome.FAILED
    return DeliveryOutcome.FALLBACK_PASTED


@contextmanager
def _after_delivery(task_id: str, operation: str) -> Iterator[None]:
    """A secondary failure must not undo delivery or stop the consumer."""
    try:
        yield
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "delivery.side_effect_failed",
            f"文本已上屏，{operation}失败",
            exc,
            task_id=task_id,
            operation=operation,
        )


def release_preparation(event: TranscriptionEvent) -> None:
    """The sender transfers speculative work along with the final event."""
    if isinstance(event, TranscriptionFinalEvent):
        cancel_background(event.polish_warmup_task)
        cancel_background(event.polish_prefetch_task)


async def _handle_final(
    tsf_bridge, event: TranscriptionFinalEvent, job: DictationTask
) -> None:
    processing = FinalText(
        job, event, tsf_bridge, lambda state: _emit_status_overlay("show", state)
    )
    try:
        text = await processing.process()
    except asyncio.CancelledError:
        owner = asyncio.current_task()
        if not job.cancelled or (owner is not None and owner.cancelling()):
            raise
        await _cancel_composition(tsf_bridge, event.task_id)
        return
    finally:
        release_preparation(event)
    if not text:
        await _cancel_composition(tsf_bridge, event.task_id)
        return

    job.start_delivery()
    delivery = await _deliver_final(tsf_bridge, job, text)
    job.resolve_delivery(delivery, text)
    if job.phase is Phase.CANCELLED:
        return
    if job.phase is Phase.UNCONFIRMED:
        _recover_text(job.task_id, text, delivery)
        return

    job.metrics = processing.metrics()
    _record_delivery(tsf_bridge, processing)


def _recover_text(task_id: str, text: str, delivery: DeliveryOutcome) -> None:
    clipboard_copied = False
    try:
        clipman.init()
        clipman.set(text)
        clipboard_copied = True
    except Exception as exc:
        log_exception(
            logger,
            "ERROR",
            "delivery.clipboard_copy_failed",
            "复制最终结果到剪贴板失败",
            exc,
            task_id=task_id,
        )
    event_id = log_event(
        logger,
        "ERROR",
        "delivery.final_failed",
        "无法安全上屏最终转录结果",
        task_id=task_id,
        delivery=delivery.value,
        clipboard_copied=clipboard_copied,
    )
    reason = {
        DeliveryOutcome.TARGET_CHANGED: "输入目标已变化或无法确认，已停止自动上屏",
        DeliveryOutcome.FAILED: "粘贴最终转录结果失败",
        DeliveryOutcome.SUPPRESSED: "无法确认撤销未完成文本，已抑制最终输出以避免重复",
    }[delivery]
    gui_log_event(
        "ERROR",
        "delivery.final_failed",
        reason
        + "；"
        + (
            "最终结果已复制到剪贴板" if clipboard_copied else "复制最终结果到剪贴板失败"
        ),
        event_id,
        task_id=task_id,
        clipboard_copied=clipboard_copied,
    )
    return


def _record_delivery(tsf_bridge, processing: FinalText) -> None:
    event = processing.event
    job = processing.job
    text = job.final_text
    delivery = job.delivery
    assert event.timing is not None and delivery is not None
    # All persistent/user side effects are gated by confirmed delivery.
    file_audio = None
    if Config.save_audio and job.saved_audio_path is not None:
        with _after_delivery(event.task_id, "重命名录音"):
            file_audio = rename_audio(
                job.saved_audio_path, text, event.timing.started_at
            )
            if file_audio is not None:
                job.saved_audio_path = file_audio
    if Config.save_markdown:
        with _after_delivery(event.task_id, "保存 Markdown"):
            write_md(text, event.timing.started_at, file_audio)
    with _after_delivery(event.task_id, "更新输入统计"):
        count = record_input_characters(
            text,
            audio_duration_seconds=event.audio_duration_seconds or 0.0,
            submitted_audio_duration_seconds=event.submitted_audio_duration_seconds,
            log_interval=Config.daily_input_log_interval,
        )
        if count is not None:
            gui_event("daily_input_count", count=count)
    tracked_session_id = None
    with _after_delivery(event.task_id, "获取上屏会话"):
        tracked_session_id = tsf_bridge.take_committed_session_id(event.task_id)
    if job.translated_text is None:
        with _after_delivery(event.task_id, "保存历史"):
            record_finalized_text(
                text,
                tracked_session_id,
                get_tracked_text=tsf_bridge.get_tracked_text,
                asr_text=job.asr_text,
                polish_textbox_context=processing.textbox,
                polish_history_context=processing.history,
            )
    with _after_delivery(event.task_id, "播放完成提示音"):
        from src.keyboard.play_music import play_completion_sound

        play_completion_sound()
    log_event(
        logger,
        "DEBUG",
        "transcription.delivered",
        "语音识别结果已上屏",
        task_id=event.task_id,
        recognition="success",
        delivery=delivery.value,
        chars=len(text),
        polish_elapsed_ms=round(processing.polish_elapsed * 1000, 1),
    )


async def _handle_empty(tsf_bridge, event: TranscriptionEmptyEvent) -> None:
    await _cancel_composition(tsf_bridge, event.task_id)
    log_event(
        logger,
        "INFO",
        "transcription.empty",
        "未识别到语音",
        task_id=event.task_id,
    )


async def _handle_failure(tsf_bridge, event: TranscriptionFailureEvent) -> None:
    await _cancel_composition(tsf_bridge, event.task_id)
    failure = event.failure
    if failure is None:
        raise RuntimeError("Failure event is missing failure details")
    log_id = log_event(
        logger,
        "ERROR",
        "transcription.request_failed",
        "转录请求失败",
        task_id=event.task_id,
        failure_event_id=failure.event_id,
        category=failure.category.value,
        code=failure.code.value,
        retryable=failure.retryable,
        http_status=failure.http_status,
        provider_code=failure.provider_code,
    )
    gui_event(
        "transcription_failure",
        code=failure.code.value,
        message=failure.safe_message,
        event_id=failure.event_id,
        log_event_id=log_id,
    )


async def _handle_cancelled(tsf_bridge, event: TranscriptionCancelledEvent) -> None:
    await _cancel_composition(tsf_bridge, event.task_id)
    log_event(
        logger,
        "DEBUG",
        "transcription.cancelled",
        "Transcription task was cancelled",
        task_id=event.task_id,
        reason=event.reason.value if event.reason else "input_cancelled",
    )


async def recv_result() -> None:
    """Critical consumer: unexpected return or exception must stop the core."""
    tsf_bridge = get_tsf_speech_tip_bridge()
    while True:
        event: TranscriptionEvent = await Cosmic.queue_out.get()
        try:
            job = Cosmic.dictation.current
            if job is None or job.task_id != event.task_id or job.result_done:
                release_preparation(event)
                logger.debug("Ignoring late dictation event task_id=%s", event.task_id)
                continue
            if isinstance(event, TranscriptionRevisionEvent):
                await _handle_revision(tsf_bridge, event, job)
                continue
            try:
                if isinstance(event, TranscriptionFinalEvent):
                    await _handle_final(tsf_bridge, event, job)
                    if job.delivery is None:
                        job.finish_without_output(
                            Phase.CANCELLED if job.cancelled else Phase.EMPTY
                        )
                elif isinstance(event, TranscriptionEmptyEvent):
                    job.finish_without_output(Phase.EMPTY)
                    await _handle_empty(tsf_bridge, event)
                elif isinstance(event, TranscriptionFailureEvent):
                    job.finish_without_output(Phase.FAILED)
                    await _handle_failure(tsf_bridge, event)
                elif isinstance(event, TranscriptionCancelledEvent):
                    job.finish_without_output(Phase.CANCELLED)
                    await _handle_cancelled(tsf_bridge, event)
                else:
                    raise TypeError(
                        f"Unsupported pipeline event: {type(event).__name__}"
                    )
                _emit_status_overlay("hide")
            finally:
                try:
                    tsf_bridge.release_input_target(event.task_id)
                finally:
                    Cosmic.dictation.finish_result(job)
        finally:
            Cosmic.queue_out.task_done()
