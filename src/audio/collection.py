"""Read one ordered capture, preserving the complete PCM for archive or fallback."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import cast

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
from src.audio.pcm_store import PcmStore
from src.infra.async_submission import cancel_background
from src.infra.config import config as Config
from src.infra.runtime_logging import log_exception
from src.pipeline.dictation import DictationTask
from src.pipeline.transcription_state import TranscriptionTaskMachine
from src.provider.domain import ResolvedModel
from src.provider.provider_settings import use_resolved_model
from src.transcribe.live import (
    cancel_stream,
    begin_recording_session as open_recording_session,
    realtime_debug_enabled,
)
from src.transcribe.streaming import StreamingTranscriptionSession

logger = logging.getLogger("capswriter.audio.collection")

_MAX_PREVIEW_FRAMES = 48000 * 4
_SEND_TIMEOUT = 5.0
_OPEN_GRACE = 0.15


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
        self.opening: asyncio.Task[StreamingTranscriptionSession | None] | None = None
        self._debug_preview = False
        self.copy = RecordingCopy(job.task_id, start.time)
        self.channels = 1
        self.buffer = PcmStore()
        self.streamed_chunks = 0
        self._preview: asyncio.Queue[np.ndarray | None] = asyncio.Queue()
        self._queued_frames = 0
        self._sender: asyncio.Task[None] | None = None

    @property
    def duration(self) -> float:
        return self.buffer.size / (
            48000 * self.channels * np.dtype(np.float32).itemsize
        )

    def bind_preview(
        self,
        model: ResolvedModel | None,
        stream: asyncio.Task[StreamingTranscriptionSession | None]
        | StreamingTranscriptionSession
        | None,
    ) -> None:
        if stream is None:
            return
        if model is not None:
            with use_resolved_model(model):
                self._debug_preview = realtime_debug_enabled()
        if isinstance(stream, asyncio.Task):
            self.opening = cast(
                asyncio.Task[StreamingTranscriptionSession | None], stream
            )
            self.opening.add_done_callback(self._on_opened)
        else:
            self.stream = stream

    def _take_ready_stream(self) -> None:
        opening = self.opening
        if opening is not None and opening.done():
            self.opening = None
            self.stream = None if opening.cancelled() else opening.result()
            if self.stream is None:
                self._clear_preview()
        if self.stream is not None and self._sender is None:
            self._sender = asyncio.create_task(
                self._forward(self.stream), name=f"asr_preview:{self.job.task_id}"
            )

    def _on_opened(
        self, opening: asyncio.Task[StreamingTranscriptionSession | None]
    ) -> None:
        # A paused microphone might not supply another block to wake preview.
        if opening is self.opening:
            self._take_ready_stream()

    def _clear_preview(self) -> None:
        self._preview = asyncio.Queue()
        self._queued_frames = 0

    async def cancel_stream(self) -> None:
        opening, self.opening = self.opening, None
        if opening is not None:
            opening.remove_done_callback(self._on_opened)
            if opening.done() and not opening.cancelled():
                self.stream = opening.result()
            else:
                # _start_stream owns cancellation, including late connections.
                cancel_background(opening)
                await asyncio.wait({opening}, timeout=0.05)
        sender, self._sender = self._sender, None
        if sender is not None:
            if not sender.done():
                sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        self._clear_preview()
        stream, self.stream = self.stream, None
        if stream is not None:
            await cancel_stream(stream)

    async def _forward(self, stream: StreamingTranscriptionSession) -> None:
        while (data := await self._preview.get()) is not None:
            self._queued_frames -= len(data)
            if self.job.cancelled:
                return
            try:
                async with asyncio.timeout(_SEND_TIMEOUT):
                    await stream.send_audio(data)
                self.streamed_chunks += 1
                if self._debug_preview and (
                    self.streamed_chunks == 1 or self.streamed_chunks % 20 == 0
                ):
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
                self.stream = None
                self._clear_preview()
                await cancel_stream(stream)
                return

    async def flush(self) -> None:
        opening = self.opening
        if opening is not None:
            await asyncio.wait({opening}, timeout=_OPEN_GRACE)
            if not opening.done():
                logger.warning(
                    "实时转写尚未就绪，回退整段识别 task_id=%s", self.job.task_id
                )
                await self.cancel_stream()
                return
        self._take_ready_stream()
        sender = self._sender
        if sender is not None:
            self._preview.put_nowait(None)
            done, _ = await asyncio.wait({sender}, timeout=_SEND_TIMEOUT)
            if not done:
                await self.cancel_stream()
            else:
                await sender
                self._sender = None

    async def append(self, data: np.ndarray) -> None:
        self.channels = data.shape[1]
        await self.buffer.append(data)
        self._take_ready_stream()
        if self.stream is not None or self.opening is not None:
            if self._queued_frames + len(data) > _MAX_PREVIEW_FRAMES:
                logger.warning(
                    "实时转写积压，回退整段识别 task_id=%s", self.job.task_id
                )
                await self.cancel_stream()
            else:
                self._queued_frames += len(data)
                self._preview.put_nowait(data)
                # Let a fast sender catch up when draining a startup backlog.
                await asyncio.sleep(0)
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
            model, stream = await open_recording_session(start.time, machine)
            recording.bind_preview(model, stream)
        end, received_at = await _read_blocks(events, recording)
        saved_path = await recording.copy.close()
        accepted = isinstance(end, RecordingFinished) and not job.cancelled
        if accepted:
            await recording.flush()
            accepted = not job.cancelled
        audio = (
            await recording.buffer.samples(recording.channels)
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
        try:
            if not handed_off:
                await recording.discard()
        finally:
            recording.buffer.close()
