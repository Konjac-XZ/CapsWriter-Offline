"""One foreground dictation spans capture, ASR, optional processing and delivery."""

from __future__ import annotations

import asyncio
import threading
import uuid
from concurrent.futures import Future
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.transcribe.events import RecordingMode

if TYPE_CHECKING:
    from src.audio.events import AudioEvent


class Phase(StrEnum):
    RECORDING = "recording"
    RECOGNIZING = "recognizing"
    POLISHING = "polishing"
    TRANSLATING = "translating"
    DELIVERING = "delivering"
    DELIVERED = "delivered"
    UNCONFIRMED = "unconfirmed"
    EMPTY = "empty"
    FAILED = "failed"
    CANCELLED = "cancelled"


class DeliveryOutcome(StrEnum):
    CANCELLED = "cancelled"
    COMMITTED = "committed"
    FALLBACK_PASTED = "fallback_pasted"
    TARGET_CHANGED = "target_changed"
    SUPPRESSED = "suppressed"
    FAILED = "failed"


@dataclass(slots=True, eq=False)
class DictationTask:
    """Mutable work owned by the asyncio loop, except for cross-thread cancellation."""

    task_id: str
    mode: RecordingMode
    retry: bool = False
    _phase: Phase = field(init=False)
    # The loop can receive callbacks after its reader failed. Never recycle the
    # same PCM queue for another dictation, even when old frames are still pending.
    audio_events: asyncio.Queue[AudioEvent] = field(
        default_factory=asyncio.Queue, init=False, repr=False
    )
    recording_path: Path | None = None
    saved_audio_path: Path | None = None
    sender: asyncio.Task[Any] | None = None
    archive: asyncio.Task[Any] | None = None
    processor: asyncio.Task[str] | None = None
    context_prefetch: asyncio.Task[Any] | None = None
    asr_warmup: asyncio.Task[Any] | None = None
    polish_warmup: asyncio.Task[Any] | None = None
    asr_text: str = ""
    polished_text: str | None = None
    translated_text: str | None = None
    final_text: str = ""
    delivery: DeliveryOutcome | None = None
    metrics: dict[str, float | None] = field(default_factory=dict)
    # Local intervals only. Never mix these monotonic readings with provider timestamps.
    recording_stopped_tick: float | None = None
    asr_submitted_tick: float | None = None
    first_text_tick: float | None = None
    asr_completed_tick: float | None = None
    _abort: threading.Event = field(default_factory=threading.Event, init=False)
    _sender_done: Future[None] = field(default_factory=Future, init=False, repr=False)
    _result_done: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self._phase = Phase.RECOGNIZING if self.retry else Phase.RECORDING

    @property
    def phase(self) -> Phase:
        return self._phase

    def _advance(self, target: Phase, *allowed_from: Phase) -> None:
        if self.phase not in allowed_from:
            raise RuntimeError(f"Illegal dictation transition {self.phase} -> {target}")
        self._phase = target

    def start_recognition(self) -> None:
        self._advance(Phase.RECOGNIZING, Phase.RECORDING)

    def start_processing(self, stage: Phase) -> None:
        if stage is Phase.POLISHING:
            self._advance(stage, Phase.RECOGNIZING)
        elif stage is Phase.TRANSLATING:
            self._advance(stage, Phase.RECOGNIZING, Phase.POLISHING)
        else:
            raise ValueError(stage)

    def start_delivery(self) -> None:
        self._advance(
            Phase.DELIVERING, Phase.RECOGNIZING, Phase.POLISHING, Phase.TRANSLATING
        )

    def resolve_delivery(self, outcome: DeliveryOutcome, text: str) -> None:
        if outcome is DeliveryOutcome.CANCELLED:
            target = Phase.CANCELLED
        elif outcome in (DeliveryOutcome.COMMITTED, DeliveryOutcome.FALLBACK_PASTED):
            target = Phase.DELIVERED
        else:
            target = Phase.UNCONFIRMED
        self._advance(target, Phase.DELIVERING)
        self.delivery = outcome
        if target is not Phase.CANCELLED:
            self.final_text = text

    def finish_without_output(self, reason: Phase) -> None:
        if reason not in (Phase.EMPTY, Phase.FAILED, Phase.CANCELLED):
            raise ValueError(reason)
        self._advance(
            reason,
            Phase.RECORDING,
            Phase.RECOGNIZING,
            Phase.POLISHING,
            Phase.TRANSLATING,
        )

    @property
    def cancelled(self) -> bool:
        return self._abort.is_set()

    async def wait_for_sender(self) -> None:
        """Include an admitted sender that has not had its first loop turn yet."""
        await asyncio.shield(asyncio.wrap_future(self._sender_done))

    def request_cancel(self) -> None:
        self._abort.set()

    def cancel_work(self) -> None:
        """Signal immediately from any thread, then interrupt only this job's I/O."""
        self.request_cancel()
        for task in (self.processor, self.sender):
            if task is None:
                continue
            loop = task.get_loop()
            try:
                loop.call_soon_threadsafe(self._cancel_if_owned, task)
            except RuntimeError:
                if not loop.is_closed():
                    raise

    def _cancel_if_owned(self, task: asyncio.Task[Any]) -> None:
        # A delayed callback must not interrupt a coroutine after it has handed
        # off its work, or issue a second cancellation inside provider.close().
        if task is not self.sender and task is not self.processor:
            return
        if not task.done() and not task.cancelling():
            task.cancel()

    @property
    def result_done(self) -> bool:
        return self._result_done


@dataclass(frozen=True, slots=True)
class LastResult:
    """Retain the recoverable text and its metrics without keeping asyncio tasks."""

    text: str = ""
    metrics: dict[str, float | None] = field(
        default_factory=lambda: {
            "transcription_speed_ratio": None,
            "transcription_ttft_ms": None,
            "polish_elapsed_ms": None,
            "polish_ttft_ms": None,
        }
    )


class DictationSession:
    """A single queue consumer is allowed. Delivery and recording cleanup must finish before reuse.

    The recording worker and asyncio loop compete only at admission. Never hold
    the lock across I/O, awaits, callbacks or acquisition of the capture lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: DictationTask | None = None
        self._owner_id: str | None = None
        self._closing = False
        self.latest = LastResult()

    def claim(
        self, mode: RecordingMode, *, retry: bool = False, task_id: str | None = None
    ) -> DictationTask | None:
        with self._lock:
            if self._closing or self._current is not None:
                return None
            job = DictationTask(task_id or uuid.uuid4().hex, mode, retry)
            self._current = job
            self._owner_id = job.task_id
            return job

    def stop_accepting(self) -> DictationTask | None:
        """Atomically close both retry and microphone admission before shutdown."""
        with self._lock:
            self._closing = True
            return self._current

    @property
    def current(self) -> DictationTask | None:
        with self._lock:
            return self._current

    @property
    def owner_id(self) -> str | None:
        # A deferred mute/stream cleanup still belongs to the last capture.
        with self._lock:
            return self._owner_id

    @property
    def busy(self) -> bool:
        return self.current is not None

    @property
    def transcribing(self) -> bool:
        job = self.current
        return job is not None and not job._sender_done.done()

    def abort_start(self, job: DictationTask) -> None:
        """Roll back admission when no producer was scheduled."""
        with self._lock:
            if self._current is job:
                self._current = None
                if not job._sender_done.done():
                    job._sender_done.set_result(None)

    def _release_if_done(self, job: DictationTask) -> None:
        # Called under _lock. Archive writes can outlive a cancelled sender.
        if job._sender_done.done() and job._result_done and job.archive is None:
            self._current = None

    def track_archive(self, job: DictationTask, task: asyncio.Task[Any]) -> None:
        with self._lock:
            if self._current is not job or job.archive is not None:
                raise RuntimeError("Archive must belong to the current recording")
            job.archive = task

        def finished(completed: asyncio.Task[Any]) -> None:
            with self._lock:
                if self._current is job and job.archive is completed:
                    job.archive = None
                    self._release_if_done(job)

        task.add_done_callback(finished)

    def finish_sender(self, job: DictationTask) -> None:
        with self._lock:
            if self._current is job and not job._sender_done.done():
                job.sender = None
                job._sender_done.set_result(None)
                self._release_if_done(job)

    def finish_result(self, job: DictationTask) -> None:
        with self._lock:
            if self._current is job and not job._result_done:
                job._result_done = True
                if job.final_text:
                    self.latest = LastResult(job.final_text, dict(job.metrics))
                self._release_if_done(job)
