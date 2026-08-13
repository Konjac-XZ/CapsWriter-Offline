from asyncio import AbstractEventLoop, Queue, Task
from typing import Any, Union

import sounddevice as sd
import websockets
from rich.console import Console
from rich.theme import Theme

my_theme = Theme({"markdown.code": "cyan", "markdown.item.number": "yellow"})


class TerminalConsole(Console):
    """Render Rich output only for an actual interactive terminal."""

    def print(self, *objects: Any, **kwargs: Any) -> None:
        if self.is_terminal:
            super().print(*objects, **kwargs)

    def line(self, count: int = 1) -> None:
        if self.is_terminal:
            super().line(count)


# Persistent diagnostics and WinUI frames use explicit structured APIs.
console = TerminalConsole(highlight=False, soft_wrap=False, theme=my_theme)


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
    usb_warning_shown = False
    vision_context: dict[str, Any] = {}
    vision_context_task: Task[None] | None = None
    vision_context_last_error: str | None = None
    transcribe_busy = False
    abandon_requested = False
    active_task_id: str | None = None
    active_send_task: Task[Any] | None = None
    active_polish_task: Task[Any] | None = None
    active_reflection_task: Task[Any] | None = None
    reflection_worker_task: Task[Any] | None = None
    abandoned_task_ids: set[str] = set()
