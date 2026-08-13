"""Typed events exchanged between transcription orchestration and consumers."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Mapping, TypeAlias, Any

from src.provider.domain import (
    CancellationReason,
    RevisionStability,
    TranscriptionFailure,
    TranscriptionTiming,
)


@dataclass(frozen=True, slots=True)
class TranscriptionEventBase:
    task_id: str
    timing: TranscriptionTiming
    model: Mapping[str, Any] = field(default_factory=dict)
    emitted_at: float = field(default_factory=time.time)
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass(frozen=True, slots=True)
class TranscriptionRevisionEvent(TranscriptionEventBase):
    text: str = ""
    revision: int = 0
    stability: RevisionStability = RevisionStability.REVISABLE

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError("Revision event text cannot be empty")
        if self.revision < 1:
            raise ValueError("Revision number must be positive")


@dataclass(frozen=True, slots=True)
class TranscriptionFinalEvent(TranscriptionEventBase):
    text: str = ""
    polish_prefetch_task: object | None = None

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError("Final transcript text cannot be empty")


@dataclass(frozen=True, slots=True)
class TranscriptionEmptyEvent(TranscriptionEventBase):
    pass


@dataclass(frozen=True, slots=True)
class TranscriptionFailureEvent(TranscriptionEventBase):
    failure: TranscriptionFailure | None = None

    def __post_init__(self) -> None:
        if self.failure is None:
            raise ValueError("Failure event requires a failure")


@dataclass(frozen=True, slots=True)
class TranscriptionCancelledEvent(TranscriptionEventBase):
    reason: CancellationReason = CancellationReason.INPUT_CANCELLED


TranscriptionEvent: TypeAlias = (
    TranscriptionRevisionEvent
    | TranscriptionFinalEvent
    | TranscriptionEmptyEvent
    | TranscriptionFailureEvent
    | TranscriptionCancelledEvent
)
