import asyncio
import math
import threading

import numpy as np

from src.audio.recording import AudioCapture
from src.infra.config import config as Config
from src.infra.gui_output import gui_event


OVERLAY_LEVEL_FLOOR_DB = -55.0
OVERLAY_LEVEL_CEILING_DB = 0.0

_level_lock = threading.Lock()
_latest_level: tuple[str, float, float] | None = None
_level_available: asyncio.Event | None = None


def update_latest_level(indata: np.ndarray, recording_id: str) -> None:
    if not Config.show_listening_overlay or not indata.size:
        return
    try:
        rms = float(np.sqrt(np.mean(np.square(indata, dtype=np.float32))))
        db = 20.0 * math.log10(max(rms, 1e-8))
        peak_db = 20.0 * math.log10(max(float(np.max(np.abs(indata))), 1e-8))
        level = (db - OVERLAY_LEVEL_FLOOR_DB) / (
            OVERLAY_LEVEL_CEILING_DB - OVERLAY_LEVEL_FLOOR_DB
        )
        level = max(0.0, min(1.0, level))
    except Exception:
        return

    global _latest_level
    with _level_lock:
        if _latest_level is not None and _latest_level[0] == recording_id:
            peak_db = max(_latest_level[2], peak_db)
        _latest_level = recording_id, level, peak_db


def notify_level_available() -> None:
    if Config.show_listening_overlay and _level_available is not None:
        _level_available.set()


def _take_latest_level() -> tuple[str, float, float] | None:
    global _latest_level
    with _level_lock:
        latest = _latest_level
        _latest_level = None
        return latest


async def publish_overlay_levels(capture: AudioCapture) -> None:
    global _level_available
    available = asyncio.Event()
    with _level_lock:
        _level_available = available
        if _latest_level is not None:
            available.set()

    try:
        while True:
            await available.wait()
            available.clear()
            latest = _take_latest_level()
            if latest is None or not Config.show_listening_overlay:
                continue

            recording_id, level, peak_db = latest
            if recording_id != capture.recording_id:
                continue
            gui_event("status_overlay", action="level", level=level, peak_db=peak_db)
    finally:
        with _level_lock:
            if _level_available is available:
                _level_available = None
