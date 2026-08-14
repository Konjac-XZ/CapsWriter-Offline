from asyncio import AbstractEventLoop, Queue, Task
import logging
from typing import Any, Union

import sounddevice as sd
import websockets
from rich.console import Console
from rich.text import Text
from rich.theme import Theme

my_theme = Theme({"markdown.code": "cyan", "markdown.item.number": "yellow"})


class TerminalConsole(Console):
    """Render in a terminal, or emit a structured record for the GUI backend."""

    @staticmethod
    def _level_for_style(style: object) -> int:
        style_text = str(style or "").lower()
        if "red" in style_text:
            return logging.ERROR
        if any(token in style_text for token in ("yellow", "orange")):
            return logging.WARNING
        if any(token in style_text for token in ("dim", "black")):
            return logging.DEBUG
        return logging.INFO

    @staticmethod
    def _plain_text(objects: tuple[Any, ...]) -> str:
        try:
            return Text.assemble(*objects).plain.strip()
        except Exception:
            return " ".join(str(item) for item in objects).strip()

    def print(self, *objects: Any, **kwargs: Any) -> None:
        if self.is_terminal:
            super().print(*objects, **kwargs)
            return
        message = self._plain_text(objects)
        if message:
            logging.getLogger("capswriter.runtime").log(
                self._level_for_style(kwargs.get("style")),
                message,
                extra={"diagnostic_event": "runtime.console_message"},
            )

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
