"""Consume typed transcription events and own delivery side effects."""

from __future__ import annotations

import asyncio
import logging
from time import monotonic

import clipman

from src.audio.rename_audio import rename_audio
from src.pipeline.channels import TranscriptQueue
from src.infra.async_submission import cancel_background, wait_for_completion
from src.infra.config import config as Config
from src.pipeline.dictation import DictationSession
from src.infra.daily_input_stats import record_input_characters
from src.infra.gui_output import gui_event, gui_log_event
from src.infra.runtime_logging import log_event
from src.pipeline.delivery import (
    TextDeliveryService,
    cancel_composition as _cancel_composition,
)
from src.pipeline.delivery_effects import DeliveredText, DeliveryEffects, after_delivery
from src.pipeline.dictation import DeliveryOutcome, DictationTask, Phase
from src.pipeline.final_text import FinalText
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


def _delivery_service(tsf_bridge) -> TextDeliveryService:
    return TextDeliveryService(tsf_bridge, type_result, clipman, gui_log_event)


async def _deliver_final(tsf_bridge, job: DictationTask, text: str) -> DeliveryOutcome:
    """Dispatch only, for callers that own task transitions and recovery."""
    return await _delivery_service(tsf_bridge).dispatch(job, text)


def release_preparation(event: TranscriptionEvent) -> None:
    """The sender transfers speculative work along with the final event."""
    if isinstance(event, TranscriptionFinalEvent):
        cancel_background(event.polish_warmup_task)
        cancel_background(event.polish_prefetch_task)


async def _handle_final(
    tsf_bridge, event: TranscriptionFinalEvent, job: DictationTask
) -> FinalText | None:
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

    delivery_started = monotonic()
    await _delivery_service(tsf_bridge).deliver(job, text)
    if job.phase is not Phase.DELIVERED:
        return

    delivered = monotonic()
    job.metrics.update(processing.metrics())
    job.metrics["delivery_elapsed_ms"] = round((delivered - delivery_started) * 1000, 1)
    if job.recording_stopped_tick is not None:
        job.metrics["stop_to_delivery_ms"] = round(
            (delivered - job.recording_stopped_tick) * 1000, 1
        )
    return processing


async def _record_delivery(tsf_bridge, processing: FinalText) -> DeliveredText:
    event = processing.event
    job = processing.job
    text = job.final_text
    delivery = job.delivery
    assert event.timing is not None and delivery is not None
    save_history = None
    tracked_session_id = None
    with after_delivery(event.task_id, "获取上屏会话"):
        tracked_session_id = tsf_bridge.take_committed_session_id(event.task_id)
    if job.translated_text is None:
        with after_delivery(event.task_id, "保存历史"):
            save_history = await asyncio.to_thread(
                record_finalized_text,
                text,
                tracked_session_id,
                get_tracked_text=tsf_bridge.get_tracked_text,
                asr_text=job.asr_text,
                polish_textbox_context=processing.textbox,
                polish_history_context=processing.history,
                defer_save=True,
            )
    with after_delivery(event.task_id, "播放完成提示音"):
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
    return DeliveredText(
        task_id=event.task_id,
        text=text,
        started_at=event.timing.started_at,
        duration=event.audio_duration_seconds or 0.0,
        submitted_duration=event.submitted_audio_duration_seconds,
        audio_path=job.saved_audio_path if Config.save_audio else None,
        save_markdown=Config.save_markdown,
        log_interval=Config.daily_input_log_interval,
        save_history=save_history,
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


async def recv_result(
    session: DictationSession | None = None,
    results: asyncio.Queue[TranscriptionEvent] | None = None,
) -> None:
    """Critical consumer: unexpected return or exception must stop the core."""
    if session is None and results is None:
        from src.infra.cosmic import Cosmic as legacy

        session, results = legacy.dictation, legacy.queue_out
    if session is None or results is None:
        raise TypeError("session and results must be supplied together")
    effects = DeliveryEffects(
        rename=rename_audio,
        markdown=write_md,
        count=record_input_characters,
        publish_count=lambda count: gui_event("daily_input_count", count=count),
        task_done=results.task_done,
    )
    try:
        await _consume_results(effects, session, results)
    finally:
        await effects.drain()


async def _consume_results(
    effects: DeliveryEffects,
    session: DictationSession,
    results: asyncio.Queue[TranscriptionEvent],
) -> None:
    tsf_bridge = get_tsf_speech_tip_bridge()
    previewed_task: str | None = None
    while True:
        event: TranscriptionEvent = await results.get()
        record = None
        try:
            job = session.current
            if job is None or job.task_id != event.task_id or job.result_done:
                release_preparation(event)
                logger.debug("Ignoring late dictation event task_id=%s", event.task_id)
                continue
            if isinstance(event, TranscriptionRevisionEvent):
                if isinstance(results, TranscriptQueue) and results.superseded(
                    event, first=previewed_task != event.task_id
                ):
                    continue
                await _handle_revision(tsf_bridge, event, job)
                previewed_task = event.task_id
                continue
            previewed_task = None
            try:
                if isinstance(event, TranscriptionFinalEvent):
                    processing = await _handle_final(tsf_bridge, event, job)
                    if processing is not None:
                        # Once input has been sent, even a consumer shutdown
                        # must hand the confirmed record to the persistence queue.
                        stage = asyncio.create_task(
                            _record_delivery(tsf_bridge, processing)
                        )
                        try:
                            await wait_for_completion(stage)
                        finally:
                            record = stage.result()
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
                    session.finish_result(job)
        finally:
            if record is None:
                results.task_done()
            else:
                effects.submit(record)
