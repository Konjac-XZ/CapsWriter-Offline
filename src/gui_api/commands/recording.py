from __future__ import annotations

import asyncio

from src.audio.stream import set_input_device
from src.gui_api.protocol import Payload
from src.infra.config import config as Config
from src.pipeline.channels import DictationChannels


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

    feedback_id = payload.get("feedback_id")
    from src.transcribe.events import RecordingMode

    mode = RecordingMode.TRANSLATE if is_translation else RecordingMode.POLISH

    def toggle() -> None:
        toggle_recording(
            mode,
            feedback_id=feedback_id
            if isinstance(feedback_id, str) and feedback_id
            else None,
        )

    # Acknowledge queue acceptance immediately so the stdin owner can read
    # a following abandon command while Core Audio restoration is slow.
    queue_recording_action(toggle)
    return {"accepted": True, "queued": True}
