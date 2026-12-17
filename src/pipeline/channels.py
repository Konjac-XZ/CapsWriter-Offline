"""One recording pipeline's input, admission state and output queue."""

import asyncio
from dataclasses import dataclass, field

from src.audio.recording import AudioCapture
from src.pipeline.dictation import DictationSession
from src.transcribe.events import TranscriptionEvent


@dataclass(slots=True)
class DictationChannels:
    capture: AudioCapture = field(default_factory=AudioCapture)
    dictation: DictationSession = field(default_factory=DictationSession)
    queue_out: asyncio.Queue[TranscriptionEvent] = field(default_factory=asyncio.Queue)
    loop: asyncio.AbstractEventLoop | None = None
