"""Serialize capture boundaries and accepted callback blocks onto the event loop."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import numpy as np

from src.audio.events import (
    AudioChunk,
    AudioEvent,
    RecordingCancelled,
    RecordingFinished,
    RecordingOptions,
    RecordingStarted,
)
from src.infra.config import postprocessing_snapshot

if TYPE_CHECKING:
    from src.pipeline.dictation import DictationTask


_LOGGER = logging.getLogger("capswriter.audio.recording")
InputReady = Callable[[str, float], None]


@dataclass(slots=True)
class _Capture:
    job: DictationTask
    started_at: float
    loop: asyncio.AbstractEventLoop
    on_input_ready: InputReady | None
    started_tick: float | None
    first_audio_seen: bool = False


def snapshot_recording_options() -> RecordingOptions:
    # Capture the five controls under the configuration writer's lock.
    return RecordingOptions(**cast(dict[str, Any], postprocessing_snapshot()))


class AudioCapture:
    """One active recording, independent of whether the device is kept open.

    Single-field reads take a snapshot. Hold lock across an identity check and
    a write, including downmixing a block that must precede the stop boundary.
    Never perform device I/O or call UI code under this lock.
    """

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._current: _Capture | None = None

    @property
    def active(self) -> bool:
        return self._current is not None

    @property
    def recording_id(self) -> str | None:
        current = self._current
        return current.job.task_id if current else None

    @property
    def started_at(self) -> float | None:
        current = self._current
        return current.started_at if current else None

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        current = self._current
        return current.loop if current else None

    @property
    def first_audio_seen(self) -> bool:
        current = self._current
        return current is not None and current.first_audio_seen

    def begin(
        self,
        job: DictationTask,
        started_at: float,
        *,
        loop: asyncio.AbstractEventLoop,
        on_input_ready: InputReady | None = None,
        started_tick: float | None = None,
    ) -> None:
        options = snapshot_recording_options()
        with self.lock:
            if self._current is not None:
                raise RuntimeError("A recording is already active")
            if job.retry:
                raise ValueError("Cannot start microphone capture for a retry")
            loop.call_soon_threadsafe(
                job.audio_events.put_nowait,
                RecordingStarted(job.task_id, started_at, options, started_tick),
            )
            self._current = _Capture(
                job, started_at, loop, on_input_ready, started_tick
            )

    def push(
        self,
        data: np.ndarray,
        captured_at: float,
        *,
        on_queued: Callable[[], None] | None = None,
    ) -> None:
        with self.lock:
            current = self._current
            if current is None or current.job.cancelled or not len(data):
                return
            tick = time.monotonic() if current.started_tick is not None else None
            chunk = AudioChunk(current.job.task_id, captured_at, data, tick)
            try:
                current.loop.call_soon_threadsafe(
                    self._enqueue, current.job.audio_events, chunk, on_queued
                )
                if not current.first_audio_seen:
                    current.first_audio_seen = True
                    current.loop.call_soon_threadsafe(
                        self.publish_input_ready, current.job.task_id, captured_at, tick
                    )
            except RuntimeError:
                # A device callback may race process shutdown.
                if not current.loop.is_closed():
                    raise

    @staticmethod
    def _enqueue(
        events: asyncio.Queue[AudioEvent],
        chunk: AudioChunk,
        on_queued: Callable[[], None] | None,
    ) -> None:
        events.put_nowait(chunk)
        if on_queued is not None:
            on_queued()

    def publish_input_ready(
        self, expected_id: str, captured_at: float, tick: float | None = None
    ) -> None:
        with self.lock:
            current = self._current
            if current is None or current.job.task_id != expected_id:
                return
            callback = current.on_input_ready
            current.on_input_ready = None
        if callback is not None:
            callback(expected_id, captured_at)
        elapsed = (
            tick - current.started_tick
            if tick is not None and current.started_tick is not None
            else captured_at - current.started_at
        )
        _LOGGER.debug(
            "Recording received first audio block task_id=%s key_to_first_audio_ms=%.1f",
            expected_id,
            max(0.0, elapsed * 1000.0),
        )

    def discard_input_ready(self, expected_id: str) -> None:
        with self.lock:
            if self._current is not None and self._current.job.task_id == expected_id:
                self._current.on_input_ready = None

    def finish(
        self, task_id: str, stopped_at: float, *, stopped_tick: float | None = None
    ) -> bool:
        return self._end(RecordingFinished(task_id, stopped_at, stopped_tick))

    def cancel(self, task_id: str, stopped_at: float) -> bool:
        return self._end(RecordingCancelled(task_id, stopped_at))

    def _end(self, event: RecordingFinished | RecordingCancelled) -> bool:
        with self.lock:
            current = self._current
            if current is None or current.job.task_id != event.recording_id:
                return False
            if (
                isinstance(event, RecordingFinished)
                and current.started_tick is not None
            ):
                if event.tick is None:
                    event = RecordingFinished(
                        event.recording_id, event.time, time.monotonic()
                    )
                current.job.recording_stopped_tick = event.tick
            self._current = None
            try:
                current.loop.call_soon_threadsafe(
                    current.job.audio_events.put_nowait, event
                )
            except RuntimeError:
                if not current.loop.is_closed():
                    raise
            return True
