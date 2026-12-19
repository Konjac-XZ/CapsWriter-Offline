"""One recording pipeline's input, admission state and output queue."""

import asyncio
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field

from src.audio.recording import AudioCapture
from src.pipeline.dictation import DictationSession
from src.transcribe.events import (
    TranscriptionEvent,
    TranscriptionFinalEvent,
    TranscriptionRevisionEvent,
)


class TranscriptQueue(asyncio.Queue[TranscriptionEvent]):
    """Bound full-text previews while retaining exactly one durable terminal.

    Only the event-loop thread mutates the queue. Replacing a queued value
    keeps its original unfinished-task count and does not require a wakeup.
    """

    _queue: deque[TranscriptionEvent]

    def put_nowait(self, item: TranscriptionEvent) -> None:
        if (
            isinstance(item, TranscriptionRevisionEvent)
            and len(self._queue) >= 4
            and isinstance(tail := self._queue[-1], TranscriptionRevisionEvent)
            and tail.task_id == item.task_id
        ):
            self._queue[-1] = item
            return
        super().put_nowait(item)

    def superseded(
        self, item: TranscriptionRevisionEvent, *, first: bool = False
    ) -> bool:
        # A successful result without polishing still needs its initial TSF
        # target. Otherwise a fast producer could turn a native commit into
        # an unguarded paste. A cancelled or failed result needs no preview.
        if first:
            for queued in self._queue:
                if queued.task_id != item.task_id:
                    break
                if not isinstance(queued, TranscriptionRevisionEvent):
                    return not isinstance(queued, TranscriptionFinalEvent)
            return False
        return bool(self._queue and self._queue[0].task_id == item.task_id)


@dataclass(slots=True)
class RecordingCommands:
    """Only the GUI command loop plans edges. The worker fulfills each intent."""

    sequence: int = 0
    target_active: bool = False
    pending: Future[None] | None = None


@dataclass(slots=True)
class DictationChannels:
    capture: AudioCapture = field(default_factory=AudioCapture)
    dictation: DictationSession = field(default_factory=DictationSession)
    queue_out: asyncio.Queue[TranscriptionEvent] = field(
        default_factory=TranscriptQueue
    )
    loop: asyncio.AbstractEventLoop | None = None
    recording_commands: RecordingCommands = field(default_factory=RecordingCommands)
