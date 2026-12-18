"""Single-owner state machine for transcription pipeline events."""

from __future__ import annotations

import asyncio
import logging
from enum import StrEnum
from time import monotonic
from typing import Any, Mapping

from src.pipeline.dictation import DictationTask, Phase
from src.provider.domain import (
    CancellationReason,
    ResolvedModel,
    RevisionStability,
    TranscriptionOutcome,
    TranscriptionResult,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.transcribe.events import (
    TranscriptionCancelledEvent,
    TranscriptionEmptyEvent,
    TranscriptionEvent,
    TranscriptionFailureEvent,
    TranscriptionFinalEvent,
    TranscriptionRevisionEvent,
)

logger = logging.getLogger(__name__)


class TranscriptionTaskState(StrEnum):
    CREATED = "created"
    ACTIVE_NO_REVISION = "active_no_revision"
    ACTIVE_WITH_REVISION = "active_with_revision"
    FALLBACK_ACTIVE = "fallback_active"
    SUCCEEDED = "succeeded"
    EMPTY = "empty"
    FAILED = "failed"
    CANCELLED = "cancelled"


_TERMINAL_STATES = frozenset(
    {
        TranscriptionTaskState.SUCCEEDED,
        TranscriptionTaskState.EMPTY,
        TranscriptionTaskState.FAILED,
        TranscriptionTaskState.CANCELLED,
    }
)


class TranscriptionTaskMachine:
    """Serialize revisions and the exactly-once terminal for one recording."""

    def __init__(
        self,
        job: DictationTask,
        queue: asyncio.Queue[TranscriptionEvent],
        *,
        model: Mapping[str, Any] | None = None,
    ) -> None:
        self.job = job
        self._queue = queue
        self._model = dict(model or {})
        self._state = TranscriptionTaskState.CREATED
        self._last_revision = ""
        self.final_file_model: ResolvedModel | None = None
        self._first_revision_at: float | None = None
        self._lock = asyncio.Lock()

    @property
    def task_id(self) -> str:
        return self.job.task_id

    @property
    def state(self) -> TranscriptionTaskState:
        return self._state

    @property
    def terminal(self) -> bool:
        return self._state in _TERMINAL_STATES

    async def begin(self) -> None:
        async with self._lock:
            if self._state is not TranscriptionTaskState.CREATED:
                raise RuntimeError(f"Task {self.task_id} has already started")
            self._state = TranscriptionTaskState.ACTIVE_NO_REVISION

    async def begin_fallback(self) -> None:
        async with self._lock:
            if self._state not in {
                TranscriptionTaskState.ACTIVE_NO_REVISION,
                TranscriptionTaskState.ACTIVE_WITH_REVISION,
            }:
                raise RuntimeError(
                    f"Task {self.task_id} cannot enter fallback from {self._state}"
                )
            self._state = TranscriptionTaskState.FALLBACK_ACTIVE
            self._first_revision_at = None
            self.job.first_text_tick = None
            self.job.asr_submitted_tick = None

    async def emit_live_revision(self, revision: TranscriptionRevision) -> None:
        """A retired live provider can still have callbacks queued on the loop."""
        await self.emit_revision(revision, live=True)

    async def emit_revision(
        self, revision: TranscriptionRevision, *, live: bool = False
    ) -> None:
        async with self._lock:
            if (
                self.terminal
                or self.job.cancelled
                or (live and self._state is TranscriptionTaskState.FALLBACK_ACTIVE)
            ):
                logger.debug(
                    "Rejected late transcript revision",
                    extra={
                        "event": "transcription.late_revision",
                        "task_id": self.task_id,
                    },
                )
                return
            if self.final_file_model is not None:
                # A provider may revise an earlier word. Keep the displayed
                # prefix intact until a compatible update or the final result.
                if (
                    self.job.phase is not Phase.RECORDING
                    or len(revision.text) <= len(self._last_revision)
                    or not revision.text.startswith(self._last_revision)
                ):
                    return
                revision = TranscriptionRevision(
                    revision.text, RevisionStability.APPEND_ONLY, revision.emitted_at
                )
            if self._state is TranscriptionTaskState.CREATED:
                self._state = TranscriptionTaskState.ACTIVE_NO_REVISION
            if (
                revision.stability is RevisionStability.APPEND_ONLY
                and not revision.text.startswith(self._last_revision)
            ):
                revision = TranscriptionRevision(
                    revision.text,
                    RevisionStability.REVISABLE,
                    revision.emitted_at,
                )
            self._last_revision = revision.text
            if self._first_revision_at is None:
                self._first_revision_at = revision.emitted_at
                self.job.first_text_tick = monotonic()
            if self._state is not TranscriptionTaskState.FALLBACK_ACTIVE:
                self._state = TranscriptionTaskState.ACTIVE_WITH_REVISION
            await self._queue.put(
                TranscriptionRevisionEvent(
                    task_id=self.task_id,
                    model=self._model,
                    revision=revision,
                )
            )

    async def emit_result(
        self,
        result: TranscriptionResult,
        *,
        polish_prefetch_task: asyncio.Task[Any] | None = None,
        polish_warmup_task: asyncio.Task[Any] | None = None,
        recording_stopped_at: float | None = None,
        audio_duration_seconds: float | None = None,
        submitted_audio_duration_seconds: float | None = None,
    ) -> bool:
        async with self._lock:
            if self.terminal:
                logger.debug(
                    "Rejected duplicate transcription terminal",
                    extra={
                        "event": "transcription.duplicate_terminal",
                        "task_id": self.task_id,
                    },
                )
                return False
            model = dict(result.model) or self._model
            event: TranscriptionEvent
            if result.outcome is TranscriptionOutcome.SUCCESS:
                terminal_state = TranscriptionTaskState.SUCCEEDED
                event = TranscriptionFinalEvent(
                    task_id=self.task_id,
                    model=model,
                    text=result.text,
                    recording_mode=self.job.mode,
                    timing=result.timing,
                    recording_stopped_at=recording_stopped_at,
                    audio_duration_seconds=audio_duration_seconds,
                    submitted_audio_duration_seconds=submitted_audio_duration_seconds,
                    first_text_at=(
                        self._first_revision_at
                        if self._first_revision_at is not None
                        else result.timing.completed_at
                    ),
                    polish_prefetch_task=polish_prefetch_task,
                    polish_warmup_task=polish_warmup_task,
                )
            elif result.outcome is TranscriptionOutcome.EMPTY:
                terminal_state = TranscriptionTaskState.EMPTY
                event = TranscriptionEmptyEvent(
                    task_id=self.task_id, model=model, timing=result.timing
                )
            elif result.outcome is TranscriptionOutcome.FAILURE:
                terminal_state = TranscriptionTaskState.FAILED
                event = TranscriptionFailureEvent(
                    task_id=self.task_id,
                    model=model,
                    failure=result.failure,
                    timing=result.timing,
                )
            else:
                terminal_state = TranscriptionTaskState.CANCELLED
                event = TranscriptionCancelledEvent(
                    task_id=self.task_id,
                    model=model,
                    reason=result.cancellation,
                    timing=result.timing,
                )
            completed_tick = monotonic()
            await self._queue.put(event)
            # A cancelled, blocked put did not hand off ownership to the receiver.
            self.job.asr_completed_tick = completed_tick
            if (
                self.job.first_text_tick is None
                and result.outcome is TranscriptionOutcome.SUCCESS
            ):
                self.job.first_text_tick = completed_tick
            self._state = terminal_state
            self.job.asr_text = result.text or ""
            return True

    async def cancel(
        self, reason: CancellationReason, timing: TranscriptionTiming
    ) -> bool:
        return await self.emit_result(TranscriptionResult.cancelled(reason, timing))
