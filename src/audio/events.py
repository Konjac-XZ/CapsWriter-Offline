"""The ordered boundary and PCM messages of a single audio capture."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypeAlias

import numpy as np


@dataclass(frozen=True, slots=True)
class RecordingOptions:
    trim_long_pauses: bool
    long_pause_ms: int = 1000
    speech_pad_ms: int = 150
    boundary_silence_ms: int = 100
    auto_speed: float = 1.0


@dataclass(frozen=True, slots=True)
class RecordingStarted:
    recording_id: str
    time: float
    options: RecordingOptions
    tick: float | None = None

    def elapsed_until(self, event: AudioChunk | RecordingFinished) -> float:
        # Replayed events may contain only wall-clock timestamps.
        if self.tick is not None and event.tick is not None:
            return event.tick - self.tick
        return event.time - self.time


@dataclass(frozen=True, slots=True, eq=False)
class AudioChunk:
    recording_id: str
    time: float
    data: np.ndarray
    tick: float | None = None


@dataclass(frozen=True, slots=True)
class RecordingFinished:
    recording_id: str
    time: float
    tick: float | None = None


@dataclass(frozen=True, slots=True)
class RecordingCancelled:
    recording_id: str
    time: float


AudioEvent: TypeAlias = (
    RecordingStarted | AudioChunk | RecordingFinished | RecordingCancelled
)
