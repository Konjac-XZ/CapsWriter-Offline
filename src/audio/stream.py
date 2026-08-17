import sys
import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, cast

import numpy as np
import sounddevice as sd

from src.audio.level_publisher import update_latest_level
from src.infra.async_submission import submit_coroutine_threadsafe
from src.infra.cosmic import Cosmic
from src.infra.config import config as Config

_DEBUG_SLOW_MS = 250.0
_debug_stream_ops = 0
_LOGGER = logging.getLogger("capswriter.audio.stream")


def _debug_enabled(force: bool = False) -> bool:
    return force


def _debug_log(message: str, *, force: bool = False) -> None:
    if not _debug_enabled(force):
        return
    _LOGGER.debug("[timing][stream] %s", message)


@contextmanager
def _timed_step(name: str):
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        _debug_log(
            f"{name} {elapsed_ms:.1f}ms",
            force=elapsed_ms >= _DEBUG_SLOW_MS,
        )


def record_callback(
    indata: np.ndarray, frames: int, time_info, status: sd.CallbackFlags
) -> None:
    if not Cosmic.on:
        return
    if Cosmic.loop is None:
        return
    now = time.time()
    if not Cosmic.first_audio_seen:
        Cosmic.first_audio_seen = True
        started_at = float(Cosmic.on)
        _LOGGER.debug(
            "Recording received first audio block key_to_first_audio_ms=%.1f",
            max(0.0, (now - started_at) * 1000.0),
        )
    update_latest_level(indata)
    submit_coroutine_threadsafe(
        Cosmic.queue_in.put(
            {
                "type": "data",
                "time": now,
                "data": indata.copy(),
            },
        ),
        Cosmic.loop,
        operation="audio.queue_data",
    )


def stream_close(signum=None, frame=None):
    stream = Cosmic.stream
    Cosmic.stream = None
    if stream is not None:
        stream.close()


def stream_stop() -> None:
    """Stop capture while retaining the prepared PortAudio stream."""
    stream = Cosmic.stream
    if stream is not None:
        stream.stop()


def _replace_stream(*, start: bool) -> None:
    """Replace the input stream without rebuilding PortAudio's device catalog."""
    stream_close()
    Cosmic.stream = stream_open()
    if start:
        Cosmic.stream.start()


def _reload_portaudio() -> None:
    """Refresh PortAudio after the normal stream-only reopen path has failed."""
    with _timed_step("reopen:fallback_portaudio_terminate"):
        sd._terminate()
    with _timed_step("reopen:fallback_portaudio_dlclose"):
        sd._ffi.dlclose(sd._lib)
    libname = sd._libname
    if libname is not None:
        with _timed_step("reopen:fallback_portaudio_dlopen"):
            sd._lib = sd._ffi.dlopen(libname)
    with _timed_step("reopen:fallback_portaudio_initialize"):
        sd._initialize()


def stream_reopen(*, start: bool = False) -> None:
    global _debug_stream_ops
    _debug_stream_ops += 1
    total_start = time.perf_counter()
    if not threading.main_thread().is_alive():
        return

    try:
        with _timed_step("reopen:fast_stream_replace"):
            _replace_stream(start=start)
    except Exception as exc:
        # Most recordings only need a fresh InputStream. Rebuilding PortAudio
        # scans every Windows audio host API and can stall on a slow endpoint,
        # so reserve that expensive operation for actual open/start failures.
        _debug_log(
            f"reopen:fast_path_failed {type(exc).__name__}: {exc}",
            force=True,
        )
        _LOGGER.warning("音频流重开失败，正在刷新音频设备")
        with _timed_step("reopen:fallback_stream_close"):
            stream_close()
        _reload_portaudio()
        # Give Windows a short settling period only on the recovery path.
        with _timed_step("reopen:fallback_sleep_before_open"):
            time.sleep(0.1)
        with _timed_step("reopen:fallback_stream_replace"):
            _replace_stream(start=start)
    total_ms = (time.perf_counter() - total_start) * 1000.0
    _debug_log(
        f"reopen#{_debug_stream_ops} end total={total_ms:.1f}ms",
        force=total_ms >= _DEBUG_SLOW_MS,
    )


def stream_start() -> bool:
    """Start the prepared stream, rebuilding it only after a start failure.

    Returns whether the already-prepared stream was reused.  The recovery path
    deliberately delegates to ``stream_reopen`` so device refresh remains
    exceptional instead of being paid on every push-to-talk press.
    """
    stream = Cosmic.stream
    if stream is None:
        stream_reopen(start=True)
        return False
    try:
        with _timed_step("start:prepared_stream"):
            stream.start()
        return True
    except Exception as exc:
        _debug_log(
            f"start:prepared_stream_failed {type(exc).__name__}: {exc}",
            force=True,
        )
        _LOGGER.warning("预备音频流启动失败，正在重建音频流")
        stream_reopen(start=True)
        return False


def stream_open():
    total_start = time.perf_counter()
    # 显示录音所用的音频设备
    channels = 1
    try:
        with _timed_step("open:query_devices"):
            device = cast(dict[str, Any], sd.query_devices(kind="input"))
        device_name = device["name"]
        channels = min(2, device["max_input_channels"])
        # If device name doesn't include 'USB', warn the user once per run.
        try:
            if (
                not Cosmic.usb_warning_shown
                and isinstance(device_name, str)
                and "usb" not in device_name.lower()
            ):
                _LOGGER.warning("检测到的麦克风设备名称不包含 'USB'")
                Cosmic.usb_warning_shown = True
        except Exception:
            # Be conservative: don't crash on unexpected device name types
            pass
    except UnicodeDecodeError:
        _LOGGER.error("由于编码问题，暂时无法获得麦克风设备名字")
    except sd.PortAudioError:
        _LOGGER.error("没有找到麦克风设备")
        input("按回车键退出")
        sys.exit()

    if Config.only_enable_microphones_when_pressed_record_shortcut:
        with _timed_step("open:InputStream_ctor"):
            stream = sd.InputStream(
                samplerate=48000,
                blocksize=int(0.05 * 48000),  # 0.05 seconds
                device=None,
                dtype="float32",
                channels=channels,
                callback=record_callback,
                # finished_callback=stream_reopen,
            )  # stream.start()
    else:
        with _timed_step("open:InputStream_ctor"):
            stream = sd.InputStream(
                samplerate=48000,
                blocksize=int(0.05 * 48000),  # 0.05 seconds
                device=None,
                dtype="float32",
                channels=channels,
                callback=record_callback,
                finished_callback=stream_reopen,
            )
        with _timed_step("open:stream_start"):
            stream.start()

    total_ms = (time.perf_counter() - total_start) * 1000.0
    _debug_log(f"open end total={total_ms:.1f}ms", force=total_ms >= _DEBUG_SLOW_MS)
    return stream
