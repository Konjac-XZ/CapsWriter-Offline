"""Provider-declared context capture needs for an ASR request."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AsrContextCapturePolicy:
    timeout_seconds: float
    history_enabled: bool
    history_max_messages: int
    textbox_enabled: bool
