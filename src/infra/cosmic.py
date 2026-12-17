from asyncio import AbstractEventLoop, Queue, Task
from typing import Any, Union

import sounddevice as sd

from src.pipeline.dictation import DictationSession


class Cosmic:
    """Process-local state shared by the recording pipeline."""

    on: bool | float = False
    queue_in: Queue
    queue_out: Queue
    loop: Union[None, AbstractEventLoop] = None
    stream: Union[None, sd.InputStream] = None
    transcribe_subtitles = False
    builtin_microphone_warning_shown = False
    first_audio_seen = False
    dictation = DictationSession()
    vision_context: dict[str, Any] = {}
    vision_context_task: Task[None] | None = None
    vision_context_last_error: str | None = None
    active_reflection_task: Task[Any] | None = None
    reflection_worker_task: Task[Any] | None = None
