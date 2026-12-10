"""Serialize recording boundaries and accepted callback blocks onto one queue."""

import threading
import uuid
from collections.abc import Callable

from src.infra.cosmic import Cosmic
from src.infra.config import postprocessing_snapshot


capture_lock = threading.RLock()
_recording_id: str | None = None
_input_ready: Callable[[str, float], None] | None = None


def recording_id() -> str | None:
    """Read only while holding capture_lock."""
    return _recording_id


def begin_recording(
    time_start: float, *, on_input_ready: Callable[[str, float], None] | None = None
) -> None:
    global _recording_id, _input_ready
    with capture_lock:
        if Cosmic.loop is None:
            return
        _recording_id = uuid.uuid4().hex
        _input_ready = on_input_ready
        Cosmic.recording_owner = _recording_id
        Cosmic.loop.call_soon_threadsafe(
            Cosmic.queue_in.put_nowait,
            {
                "type": "begin",
                "time": time_start,
                "recording_id": _recording_id,
                **postprocessing_snapshot(),
            },
        )
        Cosmic.first_audio_seen = False
        Cosmic.on = time_start


def publish_input_ready(expected_id: str, captured_at: float) -> None:
    """Run the first-frame notification on the asyncio loop."""
    global _input_ready
    with capture_lock:
        if _recording_id != expected_id:
            return
        callback = _input_ready
        _input_ready = None
    if callback is not None:
        callback(expected_id, captured_at)


def discard_input_ready(expected_id: str | None) -> None:
    global _input_ready
    with capture_lock:
        if _recording_id == expected_id:
            _input_ready = None


def end_recording(kind: str, time_stop: float) -> None:
    global _recording_id, _input_ready
    with capture_lock:
        Cosmic.on = False
        if Cosmic.loop is not None and _recording_id is not None:
            Cosmic.loop.call_soon_threadsafe(
                Cosmic.queue_in.put_nowait,
                {"type": kind, "time": time_stop, "recording_id": _recording_id},
            )
        _recording_id = None
        _input_ready = None
