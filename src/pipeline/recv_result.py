"""Consume typed transcription events and own delivery side effects."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum

import clipman
import pangu

from src.audio.rename_audio import rename_audio
from src.infra.config import config as Config
from src.infra.cosmic import Cosmic
from src.infra.daily_input_stats import record_input_characters
from src.infra.gui_output import gui_event, gui_log_event
from src.infra.runtime_logging import log_event, log_exception
from src.pipeline.regex_replace import apply_regex_replacements
from src.pipeline.type_result import type_result
from src.pipeline.write_md import write_md
from src.polish.llm_polish import (
    PolishRequestContext,
    polish_text,
    record_finalized_text,
    should_polish_text,
    translate_text,
)
from src.polish.postprocessors.duplicate_sentence_end_punctuation import (
    SENTENCE_END_PUNCTUATION,
)
from src.transcribe.events import (
    RecordingMode,
    TranscriptionCancelledEvent,
    TranscriptionEmptyEvent,
    TranscriptionEvent,
    TranscriptionFailureEvent,
    TranscriptionFinalEvent,
    TranscriptionRevisionEvent,
)
from src.tsf_ipc import get_tsf_speech_tip_bridge
from src.tsf_ipc.protocol import CompositionStyle
from src.tsf_ipc.revision_coalescer import LatestTextRevisionCoalescer

logger = logging.getLogger("capswriter.pipeline.recv_result")


class DeliveryOutcome(StrEnum):
    CANCELLED = "cancelled"
    COMMITTED = "committed"
    FALLBACK_PASTED = "fallback_pasted"
    TARGET_CHANGED = "target_changed"
    SUPPRESSED = "suppressed"
    FAILED = "failed"


def _apply_final_output_constraints(
    text: str,
    *,
    strip_trailing_sentence_punctuation: bool,
) -> str:
    if not strip_trailing_sentence_punctuation:
        return text

    constrained = text.rstrip()
    while constrained and constrained[-1] in SENTENCE_END_PUNCTUATION:
        constrained = constrained[:-1].rstrip()
    return constrained


def _emit_status_overlay(action: str, state: str | None = None) -> None:
    if not Config.show_listening_overlay:
        return
    payload: dict[str, object] = {"action": action}
    if state is not None:
        payload["state"] = state
    gui_event("status_overlay", **payload)


def _elapsed_ms(started_at: float | None, completed_at: float | None) -> float | None:
    if (
        started_at is None
        or completed_at is None
        or not math.isfinite(started_at)
        or not math.isfinite(completed_at)
        or completed_at < started_at
    ):
        return None
    return round((completed_at - started_at) * 1000, 1)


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


async def _handle_revision(tsf_bridge, event: TranscriptionRevisionEvent) -> None:
    revision = event.revision
    if revision is None or Cosmic.is_abandoned(event.task_id):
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


async def _deliver_final(tsf_bridge, task_id: str, text: str) -> DeliveryOutcome:
    if Cosmic.is_abandoned(task_id):
        await _cancel_composition(tsf_bridge, task_id)
        return DeliveryOutcome.CANCELLED
    if tsf_bridge.owns_task(task_id):
        if await tsf_bridge.commit(task_id, text):
            return DeliveryOutcome.COMMITTED
        rolled_back = await _cancel_composition(tsf_bridge, task_id)
        if Cosmic.is_abandoned(task_id):
            return DeliveryOutcome.CANCELLED
        if not rolled_back:
            return DeliveryOutcome.SUPPRESSED
    elif getattr(
        tsf_bridge, "take_failed_termination_rollback", lambda _task_id: False
    )(task_id):
        return DeliveryOutcome.SUPPRESSED

    check_target = getattr(tsf_bridge, "can_fallback_to_foreground", lambda _: True)

    def allow_input() -> bool:
        return check_target(task_id) and not Cosmic.is_abandoned(task_id)

    try:
        if not allow_input() or not await type_result(text, allow_input=allow_input):
            if Cosmic.is_abandoned(task_id):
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


async def _stop_if_abandoned(tsf_bridge, event: TranscriptionFinalEvent) -> bool:
    if not Cosmic.is_abandoned(event.task_id):
        return False
    for task in (event.polish_prefetch_task, event.polish_warmup_task):
        if task is not None and not task.done():
            task.cancel()
    await _cancel_composition(tsf_bridge, event.task_id)
    return True


async def _handle_final(tsf_bridge, event: TranscriptionFinalEvent) -> None:
    if await _stop_if_abandoned(tsf_bridge, event):
        return
    if event.timing is None:
        raise RuntimeError("Final transcription event is missing timing")
    raw_asr = event.text
    log_event(
        logger,
        "INFO",
        "transcription.asr_result",
        f"ASR 原文：{raw_asr}",
        task_id=event.task_id,
        chars=len(raw_asr),
    )
    asr_text = apply_regex_replacements(raw_asr, stage="asr")
    if not asr_text.strip():
        from src.audio.send_audio import _cancel_warmup_before_request

        if event.polish_prefetch_task is not None:
            event.polish_prefetch_task.cancel()
        await _cancel_warmup_before_request(event.polish_warmup_task, stage="polish")
        await _cancel_composition(tsf_bridge, event.task_id)
        return

    text = asr_text
    polish_started = time.monotonic()
    translation_requested = event.recording_mode is RecordingMode.TRANSLATE
    polish_requested = should_polish_text(text)
    polish_succeeded = False
    translation_succeeded = False
    polish_textbox_context: str | None = None
    polish_history_context: list[str] | None = None
    strip_trailing_sentence_punctuation = False
    polish_request_started: float | None = None
    polish_first_text_at: float | None = None
    polish_request_completed: float | None = None
    translation_request_started: float | None = None
    translation_first_text_at: float | None = None
    translation_request_completed: float | None = None

    async def apply_working_text(revised_text: str) -> None:
        # Ownership can change while a preceding revision waits for its ACK,
        # for example when a host processor defers to final paste.
        if Cosmic.is_abandoned(event.task_id):
            return
        if not tsf_bridge.owns_task(event.task_id):
            return
        await tsf_bridge.begin_or_revise(
            event.task_id,
            revised_text,
            CompositionStyle.POLISHING,
        )

    if polish_requested:
        from src.audio.send_audio import _cancel_warmup_before_request

        await _cancel_warmup_before_request(event.polish_warmup_task, stage="polish")
        # The final ASR event can contain a suffix that was not present in the
        # last streaming revision. Keep the complete ASR hypothesis visible
        # until the first cumulative polish revision replaces it.
        if await _stop_if_abandoned(tsf_bridge, event):
            return
        await tsf_bridge.begin_or_revise(
            event.task_id,
            text,
            CompositionStyle.TRANSCRIPTION,
        )

        if await _stop_if_abandoned(tsf_bridge, event):
            return
        revision_stream = LatestTextRevisionCoalescer(
            apply_working_text,
            label=event.task_id,
        )
        first_polished_revision = True

        async def on_polished_text(revised_text: str) -> None:
            nonlocal first_polished_revision, polish_first_text_at
            if polish_first_text_at is None and revised_text.strip():
                polish_first_text_at = time.monotonic()
            revision_stream.submit(revised_text)
            if first_polished_revision:
                first_polished_revision = False
                # Give the dispatch worker a chance to capture the first
                # revision before a buffered provider emits the remainder.
                await asyncio.sleep(0)

        def capture_polish_context(context: PolishRequestContext) -> None:
            nonlocal polish_textbox_context, polish_history_context
            nonlocal strip_trailing_sentence_punctuation
            polish_textbox_context = context.textbox_context
            polish_history_context = list(context.history)
            strip_trailing_sentence_punctuation = (
                context.strip_trailing_sentence_punctuation
            )

        def mark_polish_request_started() -> None:
            nonlocal polish_request_started
            polish_request_started = time.monotonic()
            _emit_status_overlay("show", "polishing")

        polish_task = asyncio.create_task(
            polish_text(
                text,
                raise_on_failure=True,
                task_id=event.task_id,
                on_text=on_polished_text,
                on_request_context=capture_polish_context,
                on_symbol_retrieval_start=lambda: _emit_status_overlay(
                    "show", "retrieving"
                ),
                on_request_ready=mark_polish_request_started,
                prepared_context=event.polish_prefetch_task,
            ),
            name=f"polish:{event.task_id}",
        )
        Cosmic.active_polish_task = polish_task
        try:
            text = await polish_task
            # A final COMMIT must never overtake the latest streamed revision.
            await revision_stream.flush()
            polish_succeeded = True
        except asyncio.CancelledError:
            await revision_stream.cancel()
            if await _stop_if_abandoned(tsf_bridge, event):
                return
            raise
        except Exception as exc:
            log_exception(
                logger,
                "WARNING",
                "polish.request_failed",
                "文本润色失败，改用识别结果",
                exc,
                task_id=event.task_id,
            )
            text = asr_text
        finally:
            polish_request_completed = time.monotonic()
            await revision_stream.close(flush=False)
            if Cosmic.active_polish_task is polish_task:
                Cosmic.active_polish_task = None
    if await _stop_if_abandoned(tsf_bridge, event):
        return
    text = pangu.spacing_text(text)
    text = _apply_final_output_constraints(
        text,
        strip_trailing_sentence_punctuation=strip_trailing_sentence_punctuation,
    )
    polish_elapsed = time.monotonic() - polish_started if polish_requested else 0.0
    if not text.strip():
        await _cancel_composition(tsf_bridge, event.task_id)
        if strip_trailing_sentence_punctuation:
            log_event(
                logger,
                "WARNING",
                "delivery.final_output_suppressed",
                "应用上下文规则后，最终输出已被抑制",
                task_id=event.task_id,
                constraint="strip_trailing_sentence_punctuation",
            )
        return
    if polish_succeeded:
        log_event(
            logger,
            "INFO",
            "polish.result",
            f"润色结果：{text}",
            task_id=event.task_id,
            chars=len(text),
            polish_requested=polish_requested,
            polish_succeeded=polish_succeeded,
            translation_requested=translation_requested,
            translation_succeeded=False,
            changed=text != raw_asr,
        )
    if translation_requested:
        if not polish_requested:
            from src.audio.send_audio import _cancel_warmup_before_request

            await _cancel_warmup_before_request(
                event.polish_warmup_task, stage="translation"
            )
            if await _stop_if_abandoned(tsf_bridge, event):
                return
            await tsf_bridge.begin_or_revise(
                event.task_id, text, CompositionStyle.TRANSCRIPTION
            )
        elif tsf_bridge.owns_task(event.task_id):
            # Show the complete postprocessed source until translation replaces it.
            await tsf_bridge.begin_or_revise(
                event.task_id, text, CompositionStyle.POLISHING
            )

        if await _stop_if_abandoned(tsf_bridge, event):
            return
        polished_source = text
        translation_stream = LatestTextRevisionCoalescer(
            apply_working_text, label=event.task_id
        )

        async def on_translated_text(revised_text: str) -> None:
            nonlocal translation_first_text_at
            if translation_first_text_at is None and revised_text.strip():
                translation_first_text_at = time.monotonic()
            translation_stream.submit(revised_text)
            await asyncio.sleep(0)

        translation_request_started = time.monotonic()
        _emit_status_overlay("show", "translating")
        translation_task = asyncio.create_task(
            translate_text(polished_source, on_text=on_translated_text),
            name=f"translate:{event.task_id}",
        )
        Cosmic.active_polish_task = translation_task
        try:
            translated_text = _apply_final_output_constraints(
                (await translation_task).strip(),
                strip_trailing_sentence_punctuation=strip_trailing_sentence_punctuation,
            )
            if not translated_text:
                raise ValueError("translation returned empty text")
            await translation_stream.flush()
            text = translated_text
            translation_succeeded = True
        except asyncio.CancelledError:
            await translation_stream.cancel()
            if await _stop_if_abandoned(tsf_bridge, event):
                return
            raise
        except Exception as exc:
            log_exception(
                logger,
                "WARNING",
                "translation.request_failed",
                "翻译失败，改用润色结果",
                exc,
                task_id=event.task_id,
            )
            text = polished_source
        finally:
            translation_request_completed = time.monotonic()
            await translation_stream.close(flush=False)
            if Cosmic.active_polish_task is translation_task:
                Cosmic.active_polish_task = None
    if translation_succeeded or not polish_succeeded:
        result_label = "翻译结果" if translation_succeeded else "识别结果"
        log_event(
            logger,
            "INFO",
            "translation.result"
            if translation_succeeded
            else "transcription.final_text",
            f"{result_label}：{text}",
            task_id=event.task_id,
            chars=len(text),
            polish_requested=polish_requested,
            polish_succeeded=polish_succeeded,
            translation_requested=translation_requested,
            translation_succeeded=translation_succeeded,
            changed=text != raw_asr,
        )
    asr_started_at = (
        event.recording_stopped_at
        if event.recording_stopped_at is not None
        else event.timing.submitted_at or event.timing.started_at
    )
    asr_elapsed = max(0.0, event.timing.completed_at - asr_started_at)
    translation_elapsed_seconds = (
        translation_request_completed - translation_request_started
        if translation_request_started is not None
        and translation_request_completed is not None
        else 0.0
    )
    total_elapsed = asr_elapsed + polish_elapsed + translation_elapsed_seconds
    timing_message = (
        f"总耗时：{total_elapsed:.2f}s = {asr_elapsed:.2f}s + {polish_elapsed:.2f}s"
    )
    if translation_requested:
        timing_message += f" + {translation_elapsed_seconds:.2f}s"
    log_event(
        logger,
        "INFO",
        "transcription.total_elapsed",
        timing_message,
        task_id=event.task_id,
        total_elapsed_ms=round(total_elapsed * 1000, 1),
        asr_elapsed_ms=round(asr_elapsed * 1000, 1),
        polish_elapsed_ms=round(polish_elapsed * 1000, 1) if polish_requested else None,
        translation_elapsed_ms=(
            round(translation_elapsed_seconds * 1000, 1)
            if translation_requested
            else None
        ),
    )
    delivery = await _deliver_final(tsf_bridge, event.task_id, text)
    if delivery is DeliveryOutcome.CANCELLED:
        return
    # Retain failed deliveries for recovery, but never publish abandoned text.
    Cosmic.last_request_final_text = text
    if delivery in {
        DeliveryOutcome.SUPPRESSED,
        DeliveryOutcome.FAILED,
        DeliveryOutcome.TARGET_CHANGED,
    }:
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
                task_id=event.task_id,
            )
        event_id = log_event(
            logger,
            "ERROR",
            "delivery.final_failed",
            "无法安全上屏最终转录结果",
            task_id=event.task_id,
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
                "最终结果已复制到剪贴板"
                if clipboard_copied
                else "复制最终结果到剪贴板失败"
            ),
            event_id,
            task_id=event.task_id,
            clipboard_copied=clipboard_copied,
        )
        return

    asr_elapsed_ms = _elapsed_ms(
        event.timing.submitted_at,
        event.timing.completed_at,
    )
    audio_duration = event.audio_duration_seconds
    Cosmic.last_request_metrics = {
        "transcription_speed_ratio": (
            round(audio_duration * 1000 / asr_elapsed_ms, 3)
            if audio_duration is not None
            and math.isfinite(audio_duration)
            and audio_duration > 0
            and asr_elapsed_ms is not None
            and asr_elapsed_ms > 0
            else None
        ),
        "transcription_ttft_ms": _elapsed_ms(
            event.timing.submitted_at,
            event.first_text_at,
        ),
        "polish_elapsed_ms": _elapsed_ms(
            polish_request_started, polish_request_completed
        ),
        "polish_ttft_ms": _elapsed_ms(polish_request_started, polish_first_text_at),
        "translation_elapsed_ms": _elapsed_ms(
            translation_request_started, translation_request_completed
        ),
        "translation_ttft_ms": _elapsed_ms(
            translation_request_started, translation_first_text_at
        ),
    }

    # All persistent/user side effects are gated by confirmed delivery.
    file_audio = None
    if Config.save_audio and event.task_id in Cosmic.audio_files:
        with _after_delivery(event.task_id, "重命名录音"):
            file_audio = rename_audio(event.task_id, text, event.timing.started_at)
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
        tracked_session_id = getattr(
            tsf_bridge, "take_committed_session_id", lambda _task_id: None
        )(event.task_id)
    if not translation_succeeded:
        with _after_delivery(event.task_id, "保存历史"):
            record_finalized_text(
                text,
                tracked_session_id,
                asr_text=raw_asr,
                polish_textbox_context=polish_textbox_context,
                polish_history_context=polish_history_context,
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
        polish_elapsed_ms=round(polish_elapsed * 1000, 1),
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
    prefetch = getattr(Cosmic, "active_polish_task", None)
    if isinstance(prefetch, asyncio.Task) and not prefetch.done():
        prefetch.cancel()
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
            Cosmic.active_task_id = event.task_id
            if isinstance(event, TranscriptionRevisionEvent):
                await _handle_revision(tsf_bridge, event)
                continue
            if isinstance(event, TranscriptionFinalEvent):
                await _handle_final(tsf_bridge, event)
            elif isinstance(event, TranscriptionEmptyEvent):
                await _handle_empty(tsf_bridge, event)
            elif isinstance(event, TranscriptionFailureEvent):
                await _handle_failure(tsf_bridge, event)
            elif isinstance(event, TranscriptionCancelledEvent):
                await _handle_cancelled(tsf_bridge, event)
            else:
                raise TypeError(f"Unsupported pipeline event: {type(event).__name__}")
            _emit_status_overlay("hide")
            Cosmic.abandoned_task_ids.discard(event.task_id)
            if Cosmic.active_task_id == event.task_id:
                Cosmic.abandon_requested = False
                Cosmic.active_task_id = None
        finally:
            Cosmic.queue_out.task_done()
            if not isinstance(event, TranscriptionRevisionEvent):
                release = getattr(tsf_bridge, "release_input_target", None)
                if release is not None:
                    release(event.task_id)
