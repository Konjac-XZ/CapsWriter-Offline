"""Serialize recording boundaries and accepted callback blocks onto one queue."""

import threading
import uuid

from src.infra.cosmic import Cosmic
from src.infra.config import config as Config


capture_lock = threading.RLock()
_recording_id: str | None = None


def recording_id() -> str | None:
    """Read only while holding capture_lock."""
    return _recording_id


def begin_recording(time_start: float) -> None:
    global _recording_id
    with capture_lock:
        if Cosmic.loop is None:
            return
        _recording_id = uuid.uuid4().hex
        Cosmic.recording_owner = _recording_id
        Cosmic.loop.call_soon_threadsafe(
            Cosmic.queue_in.put_nowait,
            {
                "type": "begin",
                "time": time_start,
                "recording_id": _recording_id,
                "trim_long_pauses": Config.trim_long_pauses,
            },
        )
        Cosmic.first_audio_seen = False
        Cosmic.on = time_start


def end_recording(kind: str, time_stop: float) -> None:
    global _recording_id
    with capture_lock:
        Cosmic.on = False
        if Cosmic.loop is not None and _recording_id is not None:
            Cosmic.loop.call_soon_threadsafe(
                Cosmic.queue_in.put_nowait,
                {"type": kind, "time": time_stop, "recording_id": _recording_id},
            )
        _recording_id = None
