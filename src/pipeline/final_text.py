"""Turn one complete ASR hypothesis into text, without committing it."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable

import pangu

from src.infra.runtime_logging import log_event, log_exception
from src.infra.transport_warmup import cancel_warmup_before_request
from src.pipeline.dictation import DictationTask, Phase
from src.pipeline.regex_replace import apply_regex_replacements
from src.pipeline.text_stage import Revision, TextStage
from src.polish.llm_polish import (
    PolishRequestContext,
    polish_text,
    should_polish_text,
    translate_text,
)
from src.polish.postprocessors.duplicate_sentence_end_punctuation import (
    SENTENCE_END_PUNCTUATION,
)
from src.transcribe.events import RecordingMode, TranscriptionFinalEvent
from src.tsf_ipc.protocol import CompositionStyle

logger = logging.getLogger("capswriter.pipeline.recv_result")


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


class FinalText:
    """Keep model context and timings local to the lifetime of one final event."""

    def __init__(
        self,
        job: DictationTask,
        event: TranscriptionFinalEvent,
        bridge,
        show: Callable[[str], None],
    ):
        self.job = job
        self.event = event
        self.bridge = bridge
        self.show = show
        self.polish = TextStage(job, Phase.POLISHING, self._revise)
        self.translation = TextStage(job, Phase.TRANSLATING, self._revise)
        self.polish_requested = False
        self.translation_requested = job.mode is RecordingMode.TRANSLATE
        self.polish_elapsed = 0.0
        self.textbox: str | None = None
        self.history: list[str] | None = None
        self.strip_punctuation = False

    def _check_cancel(self) -> None:
        if self.job.cancelled:
            raise asyncio.CancelledError

    async def _revise(self, text: str) -> None:
        # The previous ACK can have retired the composition.
        if not self.job.cancelled and self.bridge.owns_task(self.job.task_id):
            await self.bridge.begin_or_revise(
                self.job.task_id, text, CompositionStyle.POLISHING
            )

    async def _preview(self, text: str, stage: str) -> None:
        await cancel_warmup_before_request(self.event.polish_warmup_task, stage=stage)
        self._check_cancel()
        await self.bridge.begin_or_revise(
            self.job.task_id, text, CompositionStyle.TRANSCRIPTION
        )

    def _capture_context(self, context: PolishRequestContext) -> None:
        self.textbox = context.textbox_context
        self.history = list(context.history)
        self.strip_punctuation = context.strip_trailing_sentence_punctuation

    def _constrain(self, text: str) -> str:
        return _apply_final_output_constraints(
            text, strip_trailing_sentence_punctuation=self.strip_punctuation
        )

    async def _polish(self, source: str) -> str:
        await self._preview(source, "polish")

        def ready() -> None:
            self.polish.mark_started()
            self.show("polishing")

        async def request(on_text: Revision) -> str:
            return await polish_text(
                source,
                raise_on_failure=True,
                task_id=self.job.task_id,
                on_text=on_text,
                on_request_context=self._capture_context,
                on_symbol_retrieval_start=lambda: self.show("retrieving"),
                on_request_ready=ready,
                prepared_context=self.event.polish_prefetch_task,
            )

        try:
            self.job.polished_text = await self.polish.run(request)
            return self.job.polished_text
        except Exception as exc:
            log_exception(
                logger,
                "WARNING",
                "polish.request_failed",
                "文本润色失败，改用识别结果",
                exc,
                task_id=self.job.task_id,
            )
            return source

    async def _translate(self, source: str) -> str:
        if self.polish_requested:
            await self._revise(source)
        else:
            await self._preview(source, "translation")
        self._check_cancel()
        self.translation.mark_started()
        self.show("translating")

        async def request(on_text: Revision) -> str:
            result = self._constrain(
                (await translate_text(source, on_text=on_text)).strip()
            )
            if not result:
                raise ValueError("translation returned empty text")
            return result

        try:
            self.job.translated_text = await self.translation.run(request)
            return self.job.translated_text
        except Exception as exc:
            log_exception(
                logger,
                "WARNING",
                "translation.request_failed",
                "翻译失败，改用润色结果",
                exc,
                task_id=self.job.task_id,
            )
            return source

    def _log_result(self, event: str, label: str, text: str) -> None:
        log_event(
            logger,
            "INFO",
            event,
            f"{label}：{text}",
            task_id=self.job.task_id,
            chars=len(text),
            polish_requested=self.polish_requested,
            polish_succeeded=self.job.polished_text is not None,
            translation_requested=self.translation_requested,
            translation_succeeded=self.job.translated_text is not None,
            changed=text != self.job.asr_text,
        )

    async def process(self) -> str:
        self._check_cancel()
        raw = self.job.asr_text = self.event.text
        log_event(
            logger,
            "INFO",
            "transcription.asr_result",
            f"ASR 原文：{raw}",
            task_id=self.job.task_id,
            chars=len(raw),
        )
        text = apply_regex_replacements(raw, stage="asr")
        if not text.strip():
            return ""

        started = time.monotonic()
        self.polish_requested = should_polish_text(text)
        if self.polish_requested:
            text = await self._polish(text)
        self._check_cancel()
        text = self._constrain(pangu.spacing_text(text))
        if self.polish_requested:
            self.polish_elapsed = time.monotonic() - started
        if not text.strip():
            if self.strip_punctuation:
                log_event(
                    logger,
                    "WARNING",
                    "delivery.final_output_suppressed",
                    "应用上下文规则后，最终输出已被抑制",
                    task_id=self.job.task_id,
                    constraint="strip_trailing_sentence_punctuation",
                )
            return ""
        if self.job.polished_text is not None:
            self.job.polished_text = text
            self._log_result("polish.result", "润色结果", text)
        if self.translation_requested:
            text = await self._translate(text)
            self._check_cancel()
        if self.job.translated_text is not None:
            self._log_result("translation.result", "翻译结果", text)
        elif self.job.polished_text is None:
            self._log_result("transcription.final_text", "识别结果", text)
        self._log_timing()
        return text

    def _log_timing(self) -> None:
        event = self.event
        assert event.timing is not None
        asr_started_at = (
            event.recording_stopped_at
            if event.recording_stopped_at is not None
            else event.timing.submitted_at or event.timing.started_at
        )
        start_tick = self.job.recording_stopped_tick
        if start_tick is None:
            start_tick = self.job.asr_submitted_tick
        if start_tick is not None and self.job.asr_completed_tick is not None:
            asr_elapsed = max(0.0, self.job.asr_completed_tick - start_tick)
        else:
            asr_elapsed = max(0.0, event.timing.completed_at - asr_started_at)
        translation_elapsed_seconds = self.translation.elapsed
        total_elapsed = asr_elapsed + self.polish_elapsed + translation_elapsed_seconds
        if start_tick is not None:
            total_elapsed = max(0.0, time.monotonic() - start_tick)
        self.job.metrics.update(
            total_elapsed_ms=round(total_elapsed * 1000, 1),
            asr_elapsed_ms=round(asr_elapsed * 1000, 1),
        )
        timing_message = f"总耗时：{total_elapsed:.2f}s，识别 {asr_elapsed:.2f}s，润色 {self.polish_elapsed:.2f}s"
        if self.translation_requested:
            timing_message += f"，翻译 {translation_elapsed_seconds:.2f}s"
        log_event(
            logger,
            "INFO",
            "transcription.total_elapsed",
            timing_message,
            task_id=event.task_id,
            total_elapsed_ms=round(total_elapsed * 1000, 1),
            asr_elapsed_ms=round(asr_elapsed * 1000, 1),
            polish_elapsed_ms=round(self.polish_elapsed * 1000, 1)
            if self.polish_requested
            else None,
            translation_elapsed_ms=(
                round(translation_elapsed_seconds * 1000, 1)
                if self.translation_requested
                else None
            ),
        )

    def metrics(self) -> dict[str, float | None]:
        event = self.event
        assert event.timing is not None
        if (
            self.job.asr_submitted_tick is not None
            and self.job.asr_completed_tick is not None
        ):
            submitted = self.job.asr_submitted_tick
            asr_elapsed_ms = _elapsed_ms(submitted, self.job.asr_completed_tick)
            ttft_ms = _elapsed_ms(submitted, self.job.first_text_tick)
        else:
            asr_elapsed_ms = _elapsed_ms(
                event.timing.submitted_at, event.timing.completed_at
            )
            ttft_ms = _elapsed_ms(event.timing.submitted_at, event.first_text_at)
        audio_duration = event.audio_duration_seconds
        return {
            "transcription_speed_ratio": (
                round(audio_duration * 1000 / asr_elapsed_ms, 3)
                if audio_duration is not None
                and math.isfinite(audio_duration)
                and audio_duration > 0
                and asr_elapsed_ms is not None
                and asr_elapsed_ms > 0
                else None
            ),
            "transcription_ttft_ms": ttft_ms,
            "polish_elapsed_ms": _elapsed_ms(
                self.polish.started_at, self.polish.completed_at
            ),
            "polish_ttft_ms": _elapsed_ms(
                self.polish.started_at, self.polish.first_text_at
            ),
            "translation_elapsed_ms": _elapsed_ms(
                self.translation.started_at, self.translation.completed_at
            ),
            "translation_ttft_ms": _elapsed_ms(
                self.translation.started_at, self.translation.first_text_at
            ),
        }
