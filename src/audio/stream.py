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
from src.audio.input_volume import maximize_input_volumes
from src.audio.level_publisher import notify_level_available, update_latest_level
from src.audio.recording import AudioCapture
from src.infra.async_submission import wait_for_completion
from src.infra.config import config as Config
from src.infra.state_db import get_app_state, set_app_state

_LOGGER = logging.getLogger("capswriter.audio.stream")
INPUT_DEVICE_STATE_KEY = "audio.input_device_id"


def _reload_portaudio() -> None:
    """All streams are closed before refreshing the cached device catalog."""
    if sd._initialized:
        sd._terminate()
    sd._initialize()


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


class _NoInputEndpoint(RuntimeError):
    """The active Windows capture catalog is empty, e.g. a headset is unplugged."""


class InputDevice:
    """Own the prepared PortAudio stream across many foreground recordings.

    Stream operations are serialized with the device monitor. Callbacks must
    never acquire the device lock: PortAudio may wait for them during close.
    """

    def __init__(self, capture: AudioCapture) -> None:
        self.capture = capture
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._shutdown = threading.Event()
        self._endpoint_id: str | None = None
        self._device_name = ""
        self._input_devices: list[tuple[str, str]] = []
        self._volume_device_ids: frozenset[str] | None = None
        self._volume_endpoint_id: str | None = None
        self._preferred_endpoint_id: str | None = None
        self._stream_token: object | None = None
        self.stream: sd.InputStream | None = None
        self._running = False
        self._warned_builtin = False
        self._last_callback_warning = 0.0

    def accept_block(
        self,
        indata: np.ndarray,
        status: sd.CallbackFlags,
        token: object | None,
    ) -> None:
        capture = self.capture
        owner = capture.recording_id
        if owner is None or token is not self._stream_token:
            return
        # Stop takes the same lock, so accepted blocks precede the terminal event.
        with capture.lock:
            loop = capture.loop
            if (
                loop is None
                or owner != capture.recording_id
                or token is not self._stream_token
            ):
                return
            now = time.time()
            # Own a mono buffer even when PortAudio supplies only one channel.
            data = indata.mean(axis=1, keepdims=True, dtype=np.float32)
            # Device retirement can run while numpy releases the GIL.
            if token is not self._stream_token:
                return
            try:
                if status and now - self._last_callback_warning >= 5.0:
                    self._last_callback_warning = now
                    loop.call_soon_threadsafe(
                        _LOGGER.warning, "音频采集状态异常：%s", str(status)
                    )
                update_latest_level(data, owner)
                capture.push(data, now, on_queued=notify_level_available)
            except RuntimeError:
                if not loop.is_closed():
                    raise

    def _warn_builtin_microphone(self) -> None:
        name = self._device_name.casefold()
        if not self._warned_builtin and all(
            part in name
            for part in ("intel", "smart sound technology", "digital microphones")
        ):
            _LOGGER.warning("当前正在使用本机内置麦克风：%s", self._device_name)
            self._warned_builtin = True

    def close(self) -> None:
        with self._lock:
            self._stream_token = None
            self._running = False
            stream = self.stream
            self.stream = None
            if stream is not None:
                stream.close()

    def stop(self) -> None:
        self._wake.set()
        if not self._lock.acquire(blocking=False):
            return  # The worker rechecks self.capture.active after opening the device.
        try:
            if self.stream is not None and self._running:
                self._running = False
                self.stream.stop()
        finally:
            self._lock.release()

    def open_stream(self, device: dict[str, Any] | None = None) -> sd.InputStream:
        device = device or cast(dict[str, Any], sd.query_devices(kind="input"))
        channels = min(2, int(device["max_input_channels"]))
        if channels < 1:
            raise sd.PortAudioError("默认输入设备没有可用输入声道")
        token = object()

        def callback(indata, frames, time_info, status):
            self.accept_block(indata, status, token)

        def finished():
            if (
                self._stream_token is token
                and self._running
                and not self._shutdown.is_set()
            ):
                self._wake.set()

        stream = sd.InputStream(
            samplerate=48000,
            blocksize=800,
            device=device["index"],
            dtype="float32",
            channels=channels,
            callback=callback,
            finished_callback=finished,
        )
        self._stream_token = token
        return stream

    def _preferred_input(self) -> str:
        if self._preferred_endpoint_id is None:
            self._preferred_endpoint_id = get_app_state(INPUT_DEVICE_STATE_KEY)
        return self._preferred_endpoint_id

    def snapshot(self) -> list[dict[str, object]]:
        with self._lock:
            selected = self._preferred_input()
            devices: list[dict[str, object]] = [
                {"id": "", "name": "跟随默认", "selected": not selected}
            ]
            for endpoint_id, name in self._input_devices:
                devices.append(
                    {
                        "id": endpoint_id,
                        "name": name,
                        "selected": endpoint_id == selected,
                    }
                )
            return devices

    def active_name(self) -> str:
        with self._lock:
            return self._device_name

    def select(self, endpoint_id: str) -> list[dict[str, object]]:
        endpoint_id = endpoint_id.strip()
        with self._lock:
            if endpoint_id and endpoint_id not in {
                item[0] for item in self._input_devices
            }:
                raise ValueError("所选输入设备当前不可用")
            set_app_state(INPUT_DEVICE_STATE_KEY, endpoint_id)
            self._preferred_endpoint_id = endpoint_id
            self._wake.set()
            return self.snapshot()

    def _resolve_input(self, enumerator) -> tuple[str, str]:
        if not self._input_devices:
            # Do not erase the selected microphone during temporary removal
            # when there is no other active endpoint to fall back to.
            raise _NoInputEndpoint("系统当前没有可用录音设备")
        preferred = self._preferred_input()
        if not preferred:
            return get_default_input(enumerator)
        for endpoint_id, name in self._input_devices:
            if endpoint_id == preferred:
                return endpoint_id, name
        fallback = get_default_input(enumerator)
        set_app_state(INPUT_DEVICE_STATE_KEY, "")
        self._preferred_endpoint_id = ""
        _LOGGER.warning("所选输入设备已丢失，已回落到系统默认")
        return fallback

    def _apply_capture_state(self) -> None:
        stream = self.stream
        if stream is None or self._shutdown.is_set():
            return
        wanted = (
            self.capture.active
            or not Config.only_enable_microphones_when_pressed_record_shortcut
        )
        if wanted and not self._running:
            self._running = True
            try:
                stream.start()
            except Exception:
                self._running = False
                raise
            self._warn_builtin_microphone()
        elif not wanted and self._running:
            self._running = False
            stream.stop()

    def start(self) -> bool:
        """Start a healthy prepared stream; delegate recovery without blocking keys."""
        self._wake.set()
        if self._shutdown.is_set() or not self._lock.acquire(blocking=False):
            return False
        try:
            if self.stream is None:
                return False
            try:
                if self._running and not self.stream.active:
                    return False
                self._apply_capture_state()
                return True
            except Exception:
                _LOGGER.debug("预备音频流启动失败，等待后台恢复", exc_info=True)
                self.close()
                self._wake.set()
                return False
        finally:
            self._lock.release()

    def reconcile(self, enumerator) -> None:
        with self._lock:
            if self._shutdown.is_set():
                return
            self._input_devices = list_input_devices(enumerator)
            device_ids = frozenset(item[0] for item in self._input_devices)
            catalog_changed = device_ids != self._volume_device_ids
            if catalog_changed:
                maximize_input_volumes(enumerator)
                self._volume_device_ids = device_ids
            endpoint_id, device_name = self._resolve_input(enumerator)
            if endpoint_id != self._volume_endpoint_id:
                if not catalog_changed:
                    maximize_input_volumes(enumerator)
                self._volume_endpoint_id = endpoint_id
            stream = self.stream
            healthy = stream is not None and (not self._running or stream.active)
            if endpoint_id == self._endpoint_id and healthy:
                self._apply_capture_state()
                return
            previous_id = self._endpoint_id
            self.close()
            _reload_portaudio()
            device = _find_wasapi_input(device_name)
            self.stream = self.open_stream(device)
            # Windows may have changed the target during the slow catalog scan.
            self._input_devices = list_input_devices(enumerator)
            if self._resolve_input(enumerator)[0] != endpoint_id:
                self.close()
                raise RuntimeError("音频设备刷新期间所选输入再次改变")
            self._endpoint_id, self._device_name = endpoint_id, device_name
            self._apply_capture_state()
            if previous_id != endpoint_id:
                _LOGGER.info("已切换输入设备：%s", device_name)

    def _watch(self) -> None:
        self._volume_device_ids = None
        self._volume_endpoint_id = None
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        enumerator = None
        notifications = None
        registered = False
        last_failure = None
        attempts = 0
        retry_delay = 0.5
        try:
            enumerator = AudioUtilities.GetDeviceEnumerator()
            notifications = DefaultInputNotifications(self._wake.set)
            try:
                getattr(enumerator, "RegisterEndpointNotificationCallback")(
                    notifications
                )
                registered = True
            except Exception:
                _LOGGER.warning("默认输入设备通知不可用，已切换定期校验", exc_info=True)
            while not self._shutdown.is_set():
                self._wake.clear()
                try:
                    self.reconcile(enumerator)
                    if last_failure:
                        _LOGGER.info(
                            "输入设备已恢复：%s，重试 %d 次",
                            self._device_name,
                            attempts,
                        )
                    last_failure = None
                    attempts = 0
                    retry_delay = 0.5
                    # Keep the stream watchdog during a recording and poll if
                    # endpoint notifications could not be registered.
                    delay = 5.0 if self.capture.active or not registered else None
                except Exception as exc:
                    try:
                        self.close()
                    except Exception:
                        _LOGGER.debug("关闭失效输入流失败", exc_info=True)
                    missing = isinstance(exc, _NoInputEndpoint)
                    signature = (type(exc), str(exc))
                    attempts += 1
                    if signature != last_failure:
                        _LOGGER.warning(
                            "输入设备暂不可用，保留录音并等待恢复：%s",
                            exc,
                            exc_info=not missing,
                        )
                        retry_delay = 0.5
                    elif attempts % 12 == 0:
                        _LOGGER.debug("输入设备已重试 %d 次：%s", attempts, exc)
                    last_failure = signature
                    # Device notifications and recording hotkeys wake us
                    # immediately. Keep fast polling when they cannot do so.
                    idle = missing and registered and not self.capture.active
                    delay = min(retry_delay, 30.0 if idle else 5.0)
                    retry_delay = delay * 2
                if self._shutdown.is_set():
                    break
                if self._wake.wait(delay):
                    # Bound the debounce so repeated notifications cannot starve capture.
                    self._shutdown.wait(0.15)
        finally:
            try:
                if registered and enumerator is not None:
                    getattr(enumerator, "UnregisterEndpointNotificationCallback")(
                        notifications
                    )
            finally:
                try:
                    self.close()
                finally:
                    self._endpoint_id = None
                    notifications = None
                    enumerator = None
                    comtypes.CoUninitialize()

    async def watch(self) -> None:
        """Own the COM worker for the supervised service's complete lifetime."""
        self._shutdown.clear()
        worker = asyncio.create_task(asyncio.to_thread(self._watch))
        try:
            await asyncio.shield(worker)
        finally:
            self._shutdown.set()
            self._wake.set()
            await wait_for_completion(worker)


_device: InputDevice


def configure_input_device(capture: AudioCapture) -> None:
    """Bind the process audio adapter before starting hooks or device monitoring."""
    global _device
    _device = InputDevice(capture)


def record_callback(
    indata: np.ndarray, frames: int, time_info, status: sd.CallbackFlags
) -> None:
    device = _device
    device.accept_block(indata, status, device._stream_token)


def stream_close(signum=None, frame=None) -> None:
    _device.close()


def stream_stop() -> None:
    _device.stop()


def stream_start() -> bool:
    return _device.start()


def get_input_device_snapshot() -> list[dict[str, object]]:
    return _device.snapshot()


def get_active_input_device_name() -> str:
    return _device.active_name()


def set_input_device(endpoint_id: str) -> list[dict[str, object]]:
    return _device.select(endpoint_id)


async def watch_default_input() -> None:
    await _device.watch()
