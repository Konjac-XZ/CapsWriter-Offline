from asyncio import AbstractEventLoop, Queue, Task
from typing import Any, Union

import sounddevice as sd
import websockets


class Cosmic:
    """Process-local state shared by the recording pipeline."""

    on: bool | float = False
    queue_in: Queue
    queue_out: Queue
    loop: Union[None, AbstractEventLoop] = None
    websocket: websockets.WebSocketClientProtocol | None = None
    audio_files = {}
    stream: Union[None, sd.InputStream] = None
    transcribe_subtitles = False
    builtin_microphone_warning_shown = False
    first_audio_seen = False
    recording_owner: str | None = None
    vision_context: dict[str, Any] = {}
    vision_context_task: Task[None] | None = None
    vision_context_last_error: str | None = None
    transcribe_busy = False
    abandon_requested = False
    active_task_id: str | None = None
    active_send_task: Task[Any] | None = None
    active_polish_task: Task[Any] | None = None
    active_reflection_task: Task[Any] | None = None
    active_context_prefetch_task: Task[Any] | None = None
    active_asr_warmup_task: Task[Any] | None = None
    active_polish_warmup_task: Task[Any] | None = None
    reflection_worker_task: Task[Any] | None = None
    abandoned_task_ids: set[str] = set()
    last_request_final_text: str = ""
    last_request_metrics: dict[str, float | None] = {
        "transcription_speed_ratio": None,
        "transcription_ttft_ms": None,
        "polish_elapsed_ms": None,
        "polish_ttft_ms": None,
    }

    @classmethod
    def is_abandoned(cls, task_id: str) -> bool:
        return task_id in cls.abandoned_task_ids or (
            cls.abandon_requested and cls.active_task_id == task_id
        )
