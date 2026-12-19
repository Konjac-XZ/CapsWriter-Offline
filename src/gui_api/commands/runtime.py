from __future__ import annotations

import asyncio
import os

from src.audio.retry_cache import get_latest_audio_levels
from src.audio.stream import (
    get_active_input_device_name,
    get_input_device_snapshot,
)
from src.gui_api.commands.models import model_snapshot
from src.gui_api.protocol import GUI_PROTOCOL_VERSION, Payload
from src.infra.daily_input_stats import get_today_input_usage
from src.infra.finalized_history import load_finalized_history
from src.personalization.reflection import get_reflection_status_snapshot
from src.pipeline.channels import DictationChannels
from src.polish.session_constraint import read_session_constraint
from src.tsf_ipc import get_tsf_speech_tip_bridge


def get_last_request_result(channels: DictationChannels) -> str:
    """Return the latest available final text without exposing it in snapshots."""
    live_result = channels.dictation.latest.text
    if live_result.strip():
        return live_result
    items = load_finalized_history()
    return items[-1].original_text if items else ""


def build_service_snapshot(channels: DictationChannels) -> dict[str, object]:
    active_model, models = model_snapshot()
    bridge = get_tsf_speech_tip_bridge()
    audio_levels = get_latest_audio_levels()
    job = channels.dictation.current
    daily_stats = get_today_input_usage()
    daily_input_count = daily_stats.character_count if daily_stats else 0
    daily_audio_duration = daily_stats.audio_duration_seconds if daily_stats else None
    return {
        "protocol_version": GUI_PROTOCOL_VERSION,
        "service": {
            "process_id": os.getpid(),
            "recording": channels.capture.active,
            "transcribing": job is not None,
            "active_task_id": job.task_id if job else None,
        },
        "active_model": active_model,
        "models": models,
        "input_devices": get_input_device_snapshot(),
        "active_input_device_name": get_active_input_device_name(),
        "daily_input_count": daily_input_count,
        "daily_delivery_count": daily_stats.delivery_count if daily_stats else 0,
        "daily_audio_duration_seconds": daily_audio_duration,
        "daily_submitted_audio_duration_seconds": (
            daily_stats.submitted_audio_duration_seconds if daily_stats else None
        ),
        "daily_input_density": (
            daily_input_count * 60 / daily_audio_duration
            if daily_audio_duration is not None and daily_audio_duration > 0
            else None
        ),
        "latest_audio_levels": {
            "average_dbfs": audio_levels[0] if audio_levels is not None else None,
            "peak_dbfs": audio_levels[1] if audio_levels is not None else None,
        },
        "latest_request_metrics": dict(channels.dictation.latest.metrics),
        "session_constraint": read_session_constraint(),
        "reflection": get_reflection_status_snapshot(),
        "tsf": bridge.get_status_snapshot(),
    }


async def handle_shutdown(_channels: DictationChannels, _payload: Payload) -> object:
    return {"accepted": True}


async def handle_get_snapshot(channels: DictationChannels, _payload: Payload) -> object:
    return await asyncio.to_thread(build_service_snapshot, channels)


async def handle_get_last_request_result(
    channels: DictationChannels, _payload: Payload
) -> object:
    return {"text": await asyncio.to_thread(get_last_request_result, channels)}


async def handle_get_polish_history(
    _channels: DictationChannels, _payload: Payload
) -> object:
    from src.polish.history import get_finalized_history

    return {"items": await asyncio.to_thread(get_finalized_history)}


async def handle_clear_history(
    _channels: DictationChannels, _payload: Payload
) -> object:
    from src.polish.history import clear_finalized_history

    cleared = await asyncio.to_thread(clear_finalized_history)
    if cleared is None:
        raise RuntimeError("清除最近上屏消息记录失败")
    return {"cleared": cleared}
