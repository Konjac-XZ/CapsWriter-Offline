"""Typed events exchanged between transcription orchestration and consumers."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Mapping, TypeAlias

from src.provider.domain import (
    CancellationReason,
    TranscriptionFailure,
    TranscriptionRevision,
    TranscriptionTiming,
)


class RecordingMode(StrEnum):
    POLISH = "polish"
    TRANSLATE = "translate"


@dataclass(frozen=True, slots=True)
class TranscriptionEventBase:
    task_id: str
    model: Mapping[str, Any] = field(default_factory=dict)
    emitted_at: float = field(default_factory=time.time)
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass(frozen=True, slots=True)
class TranscriptionRevisionEvent(TranscriptionEventBase):
    revision: TranscriptionRevision | None = None

    def __post_init__(self) -> None:
        if self.revision is None:
            raise ValueError("Revision event requires a transcript revision")


@dataclass(frozen=True, slots=True)
class TranscriptionFinalEvent(TranscriptionEventBase):
    text: str = ""
    recording_mode: RecordingMode = RecordingMode.POLISH
    timing: TranscriptionTiming | None = None
    recording_stopped_at: float | None = None
    audio_duration_seconds: float | None = None
    first_text_at: float | None = None
    polish_prefetch_task: asyncio.Task[Any] | None = None
    polish_warmup_task: asyncio.Task[Any] | None = None
    submitted_audio_duration_seconds: float | None = None

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError("Final transcript text cannot be empty")
        if self.timing is None:
            raise ValueError("Final event requires timing")


@dataclass(frozen=True, slots=True)
class TranscriptionEmptyEvent(TranscriptionEventBase):
    timing: TranscriptionTiming | None = None

    def __post_init__(self) -> None:
        if self.timing is None:
            raise ValueError("Empty event requires timing")


@dataclass(frozen=True, slots=True)
class TranscriptionFailureEvent(TranscriptionEventBase):
    failure: TranscriptionFailure | None = None
    timing: TranscriptionTiming | None = None

    def __post_init__(self) -> None:
        if self.failure is None:
            raise ValueError("Failure event requires a failure")
        if self.timing is None:
            raise ValueError("Failure event requires timing")


@dataclass(frozen=True, slots=True)
class TranscriptionCancelledEvent(TranscriptionEventBase):
    reason: CancellationReason | None = None
    timing: TranscriptionTiming | None = None

    def __post_init__(self) -> None:
        if self.reason is None:
            raise ValueError("Cancelled event requires a reason")
        if self.timing is None:
            raise ValueError("Cancelled event requires timing")


TranscriptionEvent: TypeAlias = (
    TranscriptionRevisionEvent
    | TranscriptionFinalEvent
    | TranscriptionEmptyEvent
    | TranscriptionFailureEvent
    | TranscriptionCancelledEvent
)
