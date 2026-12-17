"""Read one ordered capture, preserving the complete PCM for archive or fallback."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import numpy as np

from src.audio.events import (
    AudioChunk,
    AudioEvent,
    RecordingCancelled,
    RecordingFinished,
    RecordingOptions,
    RecordingStarted,
)
from src.audio.recording_copy import RecordingCopy
from src.infra.config import config as Config
from src.infra.runtime_logging import log_exception
from src.pipeline.dictation import DictationTask
from src.pipeline.transcription_state import TranscriptionTaskMachine
from src.provider.domain import ResolvedModel
from src.transcribe.live import (
    cancel_stream,
    open_recording_session,
    realtime_debug_enabled,
)
from src.transcribe.streaming import StreamingTranscriptionSession

logger = logging.getLogger("capswriter.audio.collection")


@dataclass(frozen=True, slots=True, kw_only=True)
class CapturedRecording:
    audio: np.ndarray
    duration: float
    started_at: float
    stopped_at: float
    finish_received_at: float
    options: RecordingOptions
    model: ResolvedModel | None
    streaming_session: StreamingTranscriptionSession | None = None
    cancelled: bool = False


class _RecordingBuffer:
    """Accumulate 48 kHz PCM, forwarding accepted blocks to the optional sinks."""

    def __init__(self, job: DictationTask, start: RecordingStarted) -> None:
        self.job = job
        self.start = start
        self.stream: StreamingTranscriptionSession | None = None
        self.copy = RecordingCopy(job.task_id, start.time)
        self.channels = 1
        self.buffer = bytearray()
        self.streamed_chunks = 0

    @property
    def duration(self) -> float:
        return len(self.buffer) / (
            48000 * self.channels * np.dtype(np.float32).itemsize
        )

    async def cancel_stream(self) -> None:
        stream, self.stream = self.stream, None
        if stream is not None:
            await cancel_stream(stream)

    async def append(self, data: np.ndarray) -> None:
        self.channels = data.shape[1]
        self.buffer.extend(data.data.cast("B"))
        if self.stream is not None:
            try:
                await self.stream.send_audio(data)
                self.streamed_chunks += 1
                if (
                    self.streamed_chunks == 1 or self.streamed_chunks % 20 == 0
                ) and realtime_debug_enabled():
                    logger.debug(
                        "实时转写已发送音频块 chunks=%s duration_s=%.2f",
                        self.streamed_chunks,
                        self.duration,
                    )
            except Exception as exc:
                log_exception(
                    logger,
                    "WARNING",
                    "transcription.streaming_send_failed",
                    "实时转写发送失败，回退到录完上传",
                    exc,
                    task_id=self.job.task_id,
                )
                await self.cancel_stream()
        if not self.job.cancelled:
            await self.copy.write(data)

    async def discard(self) -> None:
        try:
            await self.cancel_stream()
        finally:
            await self.copy.discard()


async def _next_event(events: asyncio.Queue[AudioEvent], task_id: str) -> AudioEvent:
    while True:
        event = await events.get()
        events.task_done()
        if event.recording_id == task_id:
            return event
        logger.debug("Discarded stale recording event id=%s", event.recording_id)


async def _read_blocks(
    events: asyncio.Queue[AudioEvent], recording: _RecordingBuffer
) -> tuple[RecordingFinished | RecordingCancelled, float]:
    pending: list[np.ndarray] = []
    job = recording.job
    threshold = Config.threshold
    while True:
        event = await _next_event(events, job.task_id)
        if isinstance(event, RecordingStarted):
            raise RuntimeError("A recording received a second begin marker")
        if isinstance(event, AudioChunk):
            if job.cancelled or not len(event.data):
                continue
            pending.append(event.data)
            if recording.start.elapsed_until(event) < threshold:
                continue
            await recording.append(
                np.concatenate(pending) if len(pending) > 1 else pending[0]
            )
            pending.clear()
            continue
        received_at = time.time()
        if isinstance(event, RecordingFinished) and event.tick is not None:
            job.metrics["recording_queue_delay_ms"] = round(
                (time.monotonic() - event.tick) * 1000, 1
            )
        if (
            isinstance(event, RecordingCancelled)
            or job.cancelled
            or recording.start.elapsed_until(event) < threshold
        ):
            return RecordingCancelled(job.task_id, event.time), received_at
        # The last frame may have arrived just before the key-up threshold.
        if pending:
            await recording.append(
                np.concatenate(pending) if len(pending) > 1 else pending[0]
            )
        return event, received_at


async def gather_audio_once(
    machine: TranscriptionTaskMachine,
) -> CapturedRecording:
    """Transfer the live session only after the optional writer has stopped."""
    job = machine.job
    events = job.audio_events
    start = await _next_event(events, job.task_id)
    while not isinstance(start, RecordingStarted):
        start = await _next_event(events, job.task_id)
    recording = _RecordingBuffer(job, start)
    handed_off = False
    model = None
    try:
        if not job.cancelled:
            model, recording.stream = await open_recording_session(start.time, machine)
        end, received_at = await _read_blocks(events, recording)
        saved_path = await recording.copy.close()
        accepted = isinstance(end, RecordingFinished) and not job.cancelled
        audio = (
            np.frombuffer(recording.buffer, dtype=np.float32).reshape(
                -1, recording.channels
            )
            if accepted
            else np.zeros((0, 1), dtype=np.float32)
        )
        result = CapturedRecording(
            audio=audio,
            duration=recording.duration,
            started_at=start.time,
            stopped_at=end.time,
            finish_received_at=received_at,
            options=start.options,
            model=model,
            streaming_session=recording.stream if accepted else None,
            cancelled=not accepted,
        )
        if accepted:
            job.saved_audio_path = saved_path
            handed_off = True
        return result
    finally:
        if not handed_off:
            await recording.discard()
