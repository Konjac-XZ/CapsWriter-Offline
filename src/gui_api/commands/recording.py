from __future__ import annotations

import asyncio
import logging
import time

from src.audio.stream import set_input_device
from src.gui_api.protocol import Payload
from src.infra.config import config as Config
from src.pipeline.channels import DictationChannels

_LOGGER = logging.getLogger(__name__)
# Same QPC clock and window as BackendDeadlines.HotkeyMilliseconds.
_HOTKEY_MS = 1500


def _hotkey_current(observed: object) -> bool:
    return (
        isinstance(observed, (int, float))
        and not isinstance(observed, bool)
        and 0 <= observed < 2**53
        and 0 <= time.perf_counter() * 1000 - observed < _HOTKEY_MS
    )


async def handle_set_input_device(
    _channels: DictationChannels, payload: Payload
) -> object:
    devices = await asyncio.to_thread(
        set_input_device, str(payload.get("device_id", ""))
    )
    return {"input_devices": devices, "apply_mode": "immediate"}


async def handle_retry_latest(channels: DictationChannels, _payload: Payload) -> object:
    from src.audio.retry_request import start_retry

    start_retry("native_gui_retry_latest", channels=channels)
    return {"accepted": True}


async def handle_get_latest_audio(
    _channels: DictationChannels, _payload: Payload
) -> object:
    from src.audio.retry_cache import get_latest_playback_path

    path = get_latest_playback_path()
    return {"path": str(path) if path is not None else None}


async def handle_abandon_current(
    _channels: DictationChannels, _payload: Payload
) -> object:
    from src.keyboard.shortcut_handler import request_abandon_current_task

    request_abandon_current_task()
    return {"accepted": True, "queued": True}


async def handle_toggle_recording(
    channels: DictationChannels, payload: Payload
) -> object:
    from src.keyboard.shortcut_handler import (
        native_record_shortcut_matches,
        queue_recording_action,
        toggle_recording,
    )

    shortcut = str(payload.get("shortcut", ""))
    is_translation = shortcut.strip().casefold() == "f16"
    if (is_translation and not Config.translation_shortcut_enabled) or (
        not native_record_shortcut_matches(shortcut)
    ):
        return {"accepted": False, "recording": channels.capture.active}

    observed = payload.get("observed_monotonic_ms", time.perf_counter() * 1000)
    commands = channels.recording_commands
    sequence = payload.get("recording_sequence")
    if sequence is not None:
        if type(sequence) is not int or sequence <= commands.sequence:
            return {"accepted": False, "expired": True}
        commands.sequence = sequence
    if not _hotkey_current(observed):
        return {"accepted": False, "expired": True}

    feedback_id = payload.get("feedback_id")
    from src.transcribe.events import RecordingMode

    mode = RecordingMode.TRANSLATE if is_translation else RecordingMode.POLISH
    # Resolve each edge once, including keys pressed while a previous start
    # is still on the worker. If that start expires, the stop must stay a stop.
    in_flight = commands.pending is not None and not commands.pending.done()
    target_active = not (
        commands.target_active if in_flight else channels.capture.active
    )
    owner = None if in_flight else getattr(channels.capture, "recording_id", None)

    def toggle() -> None:
        if not _hotkey_current(observed):
            _LOGGER.warning("录音热键在工作线程排队期间过期：%s", feedback_id)
            return
        if channels.capture.active == target_active:
            return
        if owner is not None and channels.capture.recording_id != owner:
            return
        toggle_recording(
            mode,
            target_active=target_active,
            feedback_id=feedback_id
            if isinstance(feedback_id, str) and feedback_id
            else None,
        )

    # Acknowledge queue acceptance immediately so the stdin owner can read
    # a following abandon command while Core Audio restoration is slow.
    pending = queue_recording_action(toggle)
    if pending is not None and pending.cancelled():
        return {"accepted": False, "recording": channels.capture.active}
    commands.target_active = target_active
    commands.pending = pending
    return {"accepted": True, "queued": True}
