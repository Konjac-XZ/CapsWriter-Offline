"""Recording key decisions. No hooks, clocks or device dependencies."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto

from src.transcribe.events import RecordingMode


class RecordingAction(Enum):
    START = auto()
    FINISH = auto()
    IGNORE = auto()


class EscapeAction(Enum):
    PASS = auto()
    SUPPRESS = auto()
    CANCEL = auto()


@dataclass(slots=True)
class ShortcutInteraction:
    """The recording worker owns mode latches. Escape belongs to its hook."""

    _held: set[RecordingMode] = field(default_factory=set, init=False)
    _escape_consumed: bool = field(default=False, init=False)
    _context_held: bool = field(default=False, init=False)

    @staticmethod
    def toggle(*, capturing: bool) -> RecordingAction:
        # Both keys finish the active capture, preserving its original mode.
        return RecordingAction.FINISH if capturing else RecordingAction.START

    def record(
        self, mode: RecordingMode, event: str, *, capturing: bool
    ) -> RecordingAction:
        if event == "up":
            self._held.discard(mode)
        if event != "down" or mode in self._held:
            return RecordingAction.IGNORE
        self._held.add(mode)
        return self.toggle(capturing=capturing)

    def reset_recording_keys(self) -> None:
        self._held.clear()

    def escape(self, event: str, *, busy: bool) -> EscapeAction:
        if event == "up" and self._escape_consumed:
            self._escape_consumed = False
            return EscapeAction.SUPPRESS
        if event != "down":
            return EscapeAction.PASS
        if self._escape_consumed:
            # Repeats must not cancel a subsequent task before physical key up.
            return EscapeAction.SUPPRESS
        if not busy:
            return EscapeAction.PASS
        self._escape_consumed = True
        return EscapeAction.CANCEL

    def toggle_context(self, event: str) -> bool:
        if event == "up":
            self._context_held = False
        if event != "down" or self._context_held:
            return False
        self._context_held = True
        return True
