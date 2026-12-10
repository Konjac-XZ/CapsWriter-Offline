import asyncio
import logging
import threading
import time
from typing import Any, cast

import comtypes
import numpy as np
import sounddevice as sd
from pycaw.pycaw import AudioUtilities

from src.audio.default_input import (
    DefaultInputNotifications,
    get_default_input,
    list_input_devices,
)
from src.audio.level_publisher import notify_level_available, update_latest_level
from src.audio.input_volume import maximize_input_volumes
from src.audio.recording import capture_lock, publish_input_ready, recording_id
from src.infra.config import config as Config
from src.infra.cosmic import Cosmic
from src.infra.state_db import get_app_state, set_app_state

_LOGGER = logging.getLogger("capswriter.audio.stream")
# ponytail: one input stream, one lock; split ownership only for multi-input capture.
_lock = threading.RLock()
_wake = threading.Event()
_shutdown = threading.Event()
_endpoint_id: str | None = None
_device_name = ""
_input_devices: list[tuple[str, str]] = []
_volume_device_ids: frozenset[str] | None = None
_volume_endpoint_id: str | None = None
_preferred_endpoint_id: str | None = None
_stream_token: object | None = None
_running: bool = False
_last_callback_warning = 0.0
INPUT_DEVICE_STATE_KEY = "audio.input_device_id"


def _enqueue_audio(item: dict[str, object]) -> None:
    Cosmic.queue_in.put_nowait(item)
    notify_level_available()


def _report_first_audio(
    owner: str | None, captured_at: float, started_at: float
) -> None:
    if owner is not None:
        publish_input_ready(owner, captured_at)
    _LOGGER.debug(
        "Recording received first audio block key_to_first_audio_ms=%.1f",
        max(0.0, (captured_at - started_at) * 1000.0),
    )


def record_callback(
    indata: np.ndarray, frames: int, time_info, status: sd.CallbackFlags
) -> None:
    # Stop takes this same lock, so all accepted blocks precede its terminal item.
    with capture_lock:
        _record_callback(indata, frames, time_info, status)


def _record_callback(
    indata: np.ndarray, frames: int, time_info, status: sd.CallbackFlags
) -> None:
    global _last_callback_warning
    if not Cosmic.on or Cosmic.loop is None:
        return
    now = time.time()
    if status and now - _last_callback_warning >= 5.0:
        _last_callback_warning = now
        Cosmic.loop.call_soon_threadsafe(
            _LOGGER.warning, "音频采集状态异常：%s", str(status)
        )
    first_audio = frames > 0 and not Cosmic.first_audio_seen
    owner = recording_id()
    # Keep the queue format stable when devices have different channel counts.
    data = indata.mean(axis=1, keepdims=True, dtype=np.float32)
    update_latest_level(data)
    try:
        Cosmic.loop.call_soon_threadsafe(
            _enqueue_audio,
            {
                "type": "data",
                "time": now,
                "data": data,
                "recording_id": owner,
            },
        )
        if first_audio:
            Cosmic.first_audio_seen = True
            Cosmic.loop.call_soon_threadsafe(
                _report_first_audio, owner, now, float(Cosmic.on)
            )
    except RuntimeError:
        pass


def _warn_builtin_microphone() -> None:
    name = _device_name.casefold()
    if not Cosmic.builtin_microphone_warning_shown and all(
        part in name
        for part in ("intel", "smart sound technology", "digital microphones")
    ):
        _LOGGER.warning("当前正在使用本机内置麦克风：%s", _device_name)
        Cosmic.builtin_microphone_warning_shown = True


def stream_close(signum=None, frame=None) -> None:
    global _stream_token, _running
    with _lock:
        _stream_token = None
        _running = False
        stream = Cosmic.stream
        Cosmic.stream = None
        if stream is not None:
            stream.close()


def stream_stop() -> None:
    global _running
    _wake.set()
    if not _lock.acquire(blocking=False):
        return  # The worker rechecks Cosmic.on after opening the device.
    try:
        if Cosmic.stream is not None and _running:
            _running = False
            Cosmic.stream.stop()
    finally:
        _lock.release()


def _reload_portaudio() -> None:
    """All streams are closed before refreshing the cached device catalog."""
    if sd._initialized:
        sd._terminate()
    sd._initialize()


def stream_open(device: dict[str, Any] | None = None):
    global _stream_token
    device = device or cast(dict[str, Any], sd.query_devices(kind="input"))
    channels = min(2, int(device["max_input_channels"]))
    if channels < 1:
        raise sd.PortAudioError("默认输入设备没有可用输入声道")
    token = object()

    def callback(indata, frames, time_info, status):
        if _stream_token is token:
            record_callback(indata, frames, time_info, status)

    def finished():
        if _stream_token is token and _running and not _shutdown.is_set():
            _wake.set()

    stream = sd.InputStream(
        samplerate=48000,
        blocksize=800,
        device=device["index"],
        dtype="float32",
        channels=channels,
        callback=callback,
        finished_callback=finished,
    )
    _stream_token = token
    return stream


def _preferred_input() -> str:
    global _preferred_endpoint_id
    if _preferred_endpoint_id is None:
        _preferred_endpoint_id = get_app_state(INPUT_DEVICE_STATE_KEY)
    return _preferred_endpoint_id


def get_input_device_snapshot() -> list[dict[str, object]]:
    with _lock:
        selected = _preferred_input()
        devices: list[dict[str, object]] = [
            {"id": "", "name": "跟随默认", "selected": not selected}
        ]
        for endpoint_id, name in _input_devices:
            devices.append(
                {
                    "id": endpoint_id,
                    "name": name,
                    "selected": endpoint_id == selected,
                }
            )
        return devices


def get_active_input_device_name() -> str:
    with _lock:
        return _device_name


def set_input_device(endpoint_id: str) -> list[dict[str, object]]:
    global _preferred_endpoint_id
    endpoint_id = endpoint_id.strip()
    with _lock:
        if endpoint_id and endpoint_id not in {item[0] for item in _input_devices}:
            raise ValueError("所选输入设备当前不可用")
        set_app_state(INPUT_DEVICE_STATE_KEY, endpoint_id)
        _preferred_endpoint_id = endpoint_id
        _wake.set()
        return get_input_device_snapshot()


def _resolve_input(enumerator) -> tuple[str, str, bool]:
    global _input_devices, _preferred_endpoint_id
    _input_devices = list_input_devices(enumerator)
    preferred = _preferred_input()
    if not preferred:
        endpoint_id, name = get_default_input(enumerator)
        return endpoint_id, name, True
    for endpoint_id, name in _input_devices:
        if endpoint_id == preferred:
            return endpoint_id, name, False
    set_app_state(INPUT_DEVICE_STATE_KEY, "")
    _preferred_endpoint_id = ""
    _LOGGER.warning("所选输入设备已丢失，已回落到系统默认")
    endpoint_id, name = get_default_input(enumerator)
    return endpoint_id, name, True


def _find_wasapi_input(name: str) -> dict[str, Any]:
    hostapis = cast(list[dict[str, Any]], sd.query_hostapis())
    wasapi = next(
        (
            index
            for index, hostapi in enumerate(hostapis)
            if hostapi["name"] == "Windows WASAPI"
        ),
        None,
    )
    devices = cast(list[dict[str, Any]], sd.query_devices())
    for device in devices:
        if (
            device["hostapi"] == wasapi
            and device["name"] == name
            and int(device["max_input_channels"]) > 0
        ):
            return device
    raise sd.PortAudioError(f"找不到所选输入设备的 WASAPI 端点：{name}")


def _apply_capture_state() -> None:
    global _running
    stream = Cosmic.stream
    if stream is None or _shutdown.is_set():
        return
    wanted = (
        bool(Cosmic.on)
        or not Config.only_enable_microphones_when_pressed_record_shortcut
    )
    if wanted and not _running:
        _running = True
        try:
            stream.start()
        except Exception:
            _running = False
            raise
        _warn_builtin_microphone()
    elif not wanted and _running:
        _running = False
        stream.stop()


def stream_start() -> bool:
    """Start a healthy prepared stream; delegate recovery without blocking keys."""
    _wake.set()
    if _shutdown.is_set() or not _lock.acquire(blocking=False):
        return False
    try:
        if Cosmic.stream is None:
            return False
        try:
            if _running and not Cosmic.stream.active:
                return False
            _apply_capture_state()
            return True
        except Exception:
            _LOGGER.debug("预备音频流启动失败，等待后台恢复", exc_info=True)
            stream_close()
            _wake.set()
            return False
    finally:
        _lock.release()


def _reconcile_input(enumerator) -> None:
    global _endpoint_id, _device_name, _volume_device_ids, _volume_endpoint_id
    with _lock:
        if _shutdown.is_set():
            return
        device_ids = frozenset(item[0] for item in list_input_devices(enumerator))
        catalog_changed = device_ids != _volume_device_ids
        if catalog_changed:
            maximize_input_volumes(enumerator)
            _volume_device_ids = device_ids
        endpoint_id, device_name, _follows_default = _resolve_input(enumerator)
        if endpoint_id != _volume_endpoint_id:
            if not catalog_changed:
                maximize_input_volumes(enumerator)
            _volume_endpoint_id = endpoint_id
        stream = Cosmic.stream
        healthy = stream is not None and (not _running or stream.active)
        if endpoint_id == _endpoint_id and healthy:
            _apply_capture_state()
            return
        previous_id = _endpoint_id
        stream_close()
        _reload_portaudio()
        device = _find_wasapi_input(device_name)
        Cosmic.stream = stream_open(device)
        # Windows may have changed the target during the slow catalog scan.
        if _resolve_input(enumerator)[0] != endpoint_id:
            stream_close()
            raise RuntimeError("音频设备刷新期间所选输入再次改变")
        _endpoint_id, _device_name = endpoint_id, device_name
        _apply_capture_state()
        if previous_id != endpoint_id:
            _LOGGER.info("已切换输入设备：%s", device_name)


def _watch_default_input() -> None:
    global _endpoint_id, _volume_device_ids, _volume_endpoint_id
    _volume_device_ids = None
    _volume_endpoint_id = None
    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    enumerator = None
    notifications = None
    registered = False
    failed = False
    retry_delay = 0.5
    try:
        enumerator = AudioUtilities.GetDeviceEnumerator()
        notifications = DefaultInputNotifications(_wake.set)
        try:
            getattr(enumerator, "RegisterEndpointNotificationCallback")(notifications)
            registered = True
        except Exception:
            _LOGGER.warning("默认输入设备通知不可用，已切换定期校验", exc_info=True)
        while not _shutdown.is_set():
            _wake.clear()
            try:
                _reconcile_input(enumerator)
                if failed:
                    _LOGGER.info("输入设备已恢复：%s", _device_name)
                failed = False
                retry_delay = 0.5
                # Keep the stream watchdog during a recording and poll if
                # endpoint notifications could not be registered.
                delay = 5.0 if Cosmic.on or not registered else None
            except Exception:
                try:
                    stream_close()
                except Exception:
                    _LOGGER.debug("关闭失效输入流失败", exc_info=True)
                if not failed:
                    _LOGGER.warning(
                        "输入设备暂不可用，保留录音并等待恢复", exc_info=True
                    )
                else:
                    _LOGGER.debug("重试输入设备", exc_info=True)
                failed = True
                delay = retry_delay
                retry_delay = min(5.0, retry_delay * 2)
            if _shutdown.is_set():
                break
            if _wake.wait(delay):
                # Bound the debounce so repeated notifications cannot starve capture.
                _shutdown.wait(0.15)
    finally:
        try:
            if registered and enumerator is not None:
                getattr(enumerator, "UnregisterEndpointNotificationCallback")(
                    notifications
                )
        finally:
            try:
                stream_close()
            finally:
                _endpoint_id = None
                notifications = None
                enumerator = None
                comtypes.CoUninitialize()


async def watch_default_input() -> None:
    """Own the COM worker for the supervised service's complete lifetime."""
    _shutdown.clear()
    worker = asyncio.create_task(asyncio.to_thread(_watch_default_input))
    try:
        await asyncio.shield(worker)
    finally:
        _shutdown.set()
        _wake.set()
        await asyncio.shield(worker)
