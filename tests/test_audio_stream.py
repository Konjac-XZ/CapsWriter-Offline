from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast
from unittest.mock import Mock

import numpy as np
import pytest

from src.audio import stream as audio
from src.audio.default_input import (
    DEVICE_FRIENDLY_NAME_FMTID,
    DefaultInputNotifications,
)
from src.audio.events import AudioChunk, RecordingFinished, RecordingStarted
from src.audio.recording import AudioCapture
from src.pipeline.dictation import DictationTask
from src.transcribe.events import RecordingMode


def begin_capture(started_at: float = 1.0, *, loop=None):
    if loop is None:
        loop = Mock()
        loop.is_closed.return_value = False
        loop.call_soon_threadsafe.side_effect = lambda callback, *args: callback(*args)
    capture = audio._device.capture
    job = DictationTask("capture", RecordingMode.POLISH)
    capture.begin(job, started_at, loop=loop)
    if not job.audio_events.empty():
        assert isinstance(job.audio_events.get_nowait(), RecordingStarted)
    return job.audio_events


def test_device_keeps_its_own_capture_after_new_binding():
    first, second = AudioCapture(), AudioCapture()
    audio.configure_input_device(first)
    device = audio._device
    first_queue = begin_capture()
    audio.configure_input_device(second)
    second_queue = begin_capture()
    block = np.ones((1, 1), dtype=np.float32)
    device.accept_block(block, audio.sd.CallbackFlags(), device._stream_token)
    assert isinstance(first_queue.get_nowait(), AudioChunk)
    assert second_queue.empty()
    audio.record_callback(block, 1, None, audio.sd.CallbackFlags())
    assert isinstance(second_queue.get_nowait(), AudioChunk)
    assert first_queue.empty()


class FakeStream:
    def __init__(self, *, start_error: Exception | None = None) -> None:
        self.close_calls = 0
        self.start_calls = 0
        self.stop_calls = 0
        self.active = False
        self.start_error = start_error

    def close(self) -> None:
        self.close_calls += 1
        self.active = False

    def start(self) -> None:
        self.start_calls += 1
        if self.start_error:
            raise self.start_error
        self.active = True

    def stop(self) -> None:
        self.stop_calls += 1
        self.active = False


@pytest.fixture(autouse=True)
def input_device(monkeypatch) -> audio.InputDevice:
    device = audio.InputDevice(AudioCapture())
    monkeypatch.setattr(audio, "_device", device, raising=False)
    monkeypatch.setattr(audio, "maximize_input_volumes", Mock())
    device._input_devices = [("new", "Wireless Mic Rx")]
    device._preferred_endpoint_id = ""
    monkeypatch.setattr(
        audio.Config, "only_enable_microphones_when_pressed_record_shortcut", True
    )
    monkeypatch.setattr(
        audio, "get_default_input", lambda _: ("new", "Wireless Mic Rx")
    )
    monkeypatch.setattr(
        audio, "list_input_devices", lambda _: [("new", "Wireless Mic Rx")]
    )
    monkeypatch.setattr(audio, "_reload_portaudio", Mock())
    monkeypatch.setattr(
        audio,
        "_find_wasapi_input",
        Mock(
            return_value={
                "index": 17,
                "name": "Wireless Mic Rx",
                "max_input_channels": 2,
            }
        ),
    )
    monkeypatch.setattr(
        device, "open_stream", Mock(side_effect=lambda *_: FakeStream())
    )
    return device


def test_default_change_replaces_healthy_stream_but_duplicate_does_not(
    input_device: audio.InputDevice,
) -> None:
    old = FakeStream()
    old.active = True
    input_device.stream = cast(Any, old)
    begin_capture(123.0)
    input_device._running = True
    input_device._endpoint_id = "old"
    input_device.reconcile(None)
    new = cast(FakeStream, input_device.stream)
    assert old.close_calls == 1 and new.start_calls == 1
    assert audio._device.capture.started_at == 123.0
    input_device.reconcile(None)
    assert new.close_calls == 0 and new.start_calls == 1
    cast(Mock, audio._reload_portaudio).assert_called_once()
    cast(Mock, input_device.open_stream).assert_called_once_with(
        cast(Mock, audio._find_wasapi_input).return_value
    )
    cast(Mock, audio.maximize_input_volumes).assert_called_once()


def test_healthy_watchdog_reuses_one_device_catalog_per_pass(
    monkeypatch, input_device: audio.InputDevice
):
    catalog = Mock(return_value=[("new", "Wireless Mic Rx")])
    monkeypatch.setattr(audio, "list_input_devices", catalog)
    input_device.reconcile(None)
    catalog.reset_mock()
    input_device.reconcile(None)
    catalog.assert_called_once_with(None)


def test_catalog_volume_is_applied_even_before_default_becomes_available(
    monkeypatch, input_device: audio.InputDevice
):
    monkeypatch.setattr(
        audio, "get_default_input", Mock(side_effect=OSError("no default"))
    )
    with pytest.raises(OSError, match="no default"):
        input_device.reconcile(None)
    cast(Mock, audio.maximize_input_volumes).assert_called_once_with(None)


def test_volume_applies_on_start_catalog_and_selected_input_changes(
    monkeypatch, input_device: audio.InputDevice
):
    input_device.reconcile(None)
    input_device.reconcile(None)
    maximize = cast(Mock, audio.maximize_input_volumes)
    maximize.assert_called_once_with(None)
    monkeypatch.setattr(
        audio, "list_input_devices", lambda _: [("new", "Mic"), ("other", "Other")]
    )
    input_device.reconcile(None)
    assert maximize.call_count == 2
    monkeypatch.setattr(audio, "get_default_input", lambda _: ("other", "Other"))
    input_device.reconcile(None)
    assert maximize.call_count == 3


def test_custom_input_uses_wasapi_and_persists_selection(
    monkeypatch, input_device: audio.InputDevice
) -> None:
    persisted = []
    selected = {"index": 17, "name": "Wireless Mic Rx", "max_input_channels": 2}
    monkeypatch.setattr(
        audio, "set_app_state", lambda key, value: persisted.append((key, value))
    )
    monkeypatch.setattr(audio, "_find_wasapi_input", Mock(return_value=selected))

    snapshot = audio.set_input_device("new")
    input_device.reconcile(None)

    assert persisted == [(audio.INPUT_DEVICE_STATE_KEY, "new")]
    assert snapshot[1]["selected"] is True
    assert audio.get_active_input_device_name() == "Wireless Mic Rx"
    cast(Mock, input_device.open_stream).assert_called_once_with(selected)


def test_missing_custom_input_falls_back_to_default(
    monkeypatch, input_device: audio.InputDevice
) -> None:
    persisted = []
    input_device._preferred_endpoint_id = "missing"
    monkeypatch.setattr(
        audio, "set_app_state", lambda key, value: persisted.append((key, value))
    )

    input_device.reconcile(None)

    assert persisted == [(audio.INPUT_DEVICE_STATE_KEY, "")]
    assert input_device._preferred_endpoint_id == ""
    assert audio.get_input_device_snapshot()[0]["selected"] is True
    assert input_device.stream is not None


@pytest.mark.parametrize("pressed_only", [True, False])
def test_capture_state_and_prepared_stream_reuse(
    pressed_only, input_device: audio.InputDevice
) -> None:
    audio.Config.only_enable_microphones_when_pressed_record_shortcut = pressed_only
    input_device.reconcile(None)
    prepared = cast(Any, input_device.stream)
    assert prepared.active is (not pressed_only)
    audio.record_callback(np.ones((1, 1), dtype=np.float32), 1, None, Mock())
    assert (
        not audio._device.capture.active and not audio._device.capture.first_audio_seen
    )
    begin_capture()
    assert audio.stream_start()
    assert prepared.start_calls == 1
    audio._device.capture.finish("capture", 2.0)
    if pressed_only:
        audio.stream_stop()
        assert not prepared.active and prepared.close_calls == 0
    input_device.reconcile(None)
    cast(Mock, audio._reload_portaudio).assert_called_once()


def test_start_and_stop_defer_while_device_monitor_is_busy(
    input_device: audio.InputDevice,
):
    with ThreadPoolExecutor(max_workers=1) as worker:
        with input_device._lock:
            assert worker.submit(audio.stream_start).result(timeout=2) is False
            assert input_device._wake.is_set()
            input_device._wake.clear()
            worker.submit(audio.stream_stop).result(timeout=2)
            assert input_device._wake.is_set()


def test_failed_start_is_recovered_without_aborting_recording(
    input_device: audio.InputDevice,
) -> None:
    broken = FakeStream(start_error=RuntimeError("unplugged"))
    input_device.stream = cast(Any, broken)
    begin_capture()
    assert audio.stream_start() is False
    assert audio._device.capture.active and input_device.stream is None
    input_device.reconcile(None)
    assert input_device.stream is not None and input_device.stream.active


@pytest.mark.parametrize("ended", [False, True])
def test_ending_or_shutdown_during_device_open_does_not_restart_capture(
    monkeypatch, ended, input_device: audio.InputDevice
) -> None:
    begin_capture()
    prepared = FakeStream()

    def open_stream(_device=None):
        if ended:
            audio._device.capture.finish("capture", 2.0)
            audio.stream_stop()
        else:
            input_device._shutdown.set()
        return prepared

    monkeypatch.setattr(input_device, "open_stream", open_stream)
    input_device.reconcile(None)
    assert prepared.start_calls == 0


def test_change_during_refresh_discards_stale_stream(
    monkeypatch, input_device: audio.InputDevice
) -> None:
    monkeypatch.setattr(
        audio, "get_default_input", Mock(side_effect=[("a", "A"), ("b", "B")])
    )
    with pytest.raises(RuntimeError, match="再次改变"):
        input_device.reconcile(None)
    assert input_device.stream is None
    assert input_device._endpoint_id is None


def test_stopped_unexpectedly_rebuilds_stream(input_device: audio.InputDevice) -> None:
    begin_capture()
    input_device.reconcile(None)
    old = cast(Any, input_device.stream)
    old.active = False
    assert audio.stream_start() is False
    input_device.reconcile(None)
    assert old.close_calls == 1
    assert input_device.stream is not None and input_device.stream.active


@pytest.mark.parametrize(
    "name, warns",
    [
        (
            "Microphone Array (Intel® Smart Sound Technology for Digital Microphones)",
            True,
        ),
        ("INTEL SMART SOUND TECHNOLOGY FOR DIGITAL MICROPHONES", True),
        ("External Microphone (Realtek(R) Audio)", False),
        ("Headset (WH-1000XM5)", False),
        ("Wireless Mic Rx", False),
        ("Microphone (USB Condenser Microphone)", False),
        ("Intel Smart Sound Technology for USB Audio", False),
    ],
)
def test_warning_only_on_successful_builtin_capture(
    monkeypatch, caplog, name, warns, input_device: audio.InputDevice
) -> None:
    monkeypatch.setattr(audio, "get_default_input", lambda _: ("new", name))
    input_device.reconcile(None)
    assert not input_device._warned_builtin
    begin_capture()
    audio.stream_start()
    audio.stream_stop()
    audio.stream_start()
    assert input_device._warned_builtin is warns
    assert len([r for r in caplog.records if "本机内置麦克风" in r.message]) == int(
        warns
    )


def test_notification_filters_default_role_and_never_opens_stream(
    input_device: audio.InputDevice,
) -> None:
    wake = Mock()
    notifications = DefaultInputNotifications(wake)
    notifications.OnDefaultDeviceChanged(0, 0, "speaker")
    notifications.OnDefaultDeviceChanged(1, 2, "communications")
    wake.assert_not_called()
    notifications.OnDefaultDeviceChanged(1, 0, "mic")
    wake.assert_called_once()
    cast(Mock, input_device.open_stream).assert_not_called()


def test_notification_refreshes_catalog_when_device_is_renamed() -> None:
    wake = Mock()
    notifications = DefaultInputNotifications(wake)
    notifications.on_property_value_changed("mic", None, DEVICE_FRIENDLY_NAME_FMTID, 13)
    wake.assert_not_called()
    notifications.on_property_value_changed(
        "mic", None, DEVICE_FRIENDLY_NAME_FMTID.upper(), 14
    )
    wake.assert_called_once()


def test_channel_changes_keep_one_queue_format() -> None:
    queue = begin_capture()
    audio.record_callback(
        np.array([[1], [0]], dtype=np.float32), 2, None, cast(Any, None)
    )
    audio.record_callback(
        np.array([[1, 0], [0, 1]], dtype=np.float32), 2, None, cast(Any, None)
    )
    first, second = queue.get_nowait(), queue.get_nowait()
    assert isinstance(first, AudioChunk) and isinstance(second, AudioChunk)
    data = np.concatenate([first.data, second.data])
    assert data.shape == (4, 1) and data.dtype == np.float32
    np.testing.assert_array_equal(data[:, 0], [1, 0, 0.5, 0.5])


def test_callback_status_warning_is_deferred_and_throttled(monkeypatch) -> None:
    loop = Mock()
    begin_capture(loop=loop)
    monkeypatch.setattr(audio.time, "time", Mock(side_effect=[10.0, 12.0, 16.0]))
    status = Mock()
    status.__str__ = Mock(return_value="input overflow")
    data = np.zeros((1, 1), dtype=np.float32)

    audio.record_callback(data, 1, None, status)
    audio.record_callback(data, 1, None, status)
    audio.record_callback(data, 1, None, status)

    warnings = [
        call
        for call in loop.call_soon_threadsafe.call_args_list
        if call.args[0] == audio._LOGGER.warning
    ]
    assert len(warnings) == 2
    assert warnings[-1].args[2] == "input overflow"


def test_old_callbacks_and_intentional_close_do_not_trigger_recovery(
    monkeypatch, input_device: audio.InputDevice
) -> None:
    ctor = Mock(return_value=FakeStream())
    monkeypatch.setattr(audio.sd, "InputStream", ctor)
    monkeypatch.setattr(
        audio.sd, "query_devices", lambda **kw: {"index": 17, "max_input_channels": 2}
    )
    queue = begin_capture()
    input_device.stream = audio.InputDevice.open_stream(input_device)
    assert ctor.call_args.kwargs["device"] == 17
    assert ctor.call_args.kwargs["blocksize"] == 800
    old_callback = ctor.call_args.kwargs["callback"]
    old_finished = ctor.call_args.kwargs["finished_callback"]
    input_device._running = True
    old_finished()
    assert input_device._wake.is_set()
    input_device._wake.clear()
    audio.stream_close()
    old_callback(None, None, None, None)
    old_finished()
    assert queue.empty()
    assert not input_device._wake.is_set()


def test_replaced_stream_drops_block_still_being_converted(
    monkeypatch, input_device: audio.InputDevice
):
    """Replacing an endpoint while converting its last block must retire it."""
    entered = threading.Event()
    resume = threading.Event()

    class PausedBlock(np.ndarray):
        def mean(self, *args, **kwargs):
            entered.set()
            assert resume.wait(2)
            return super().mean(*args, **kwargs)

    ctor = Mock(side_effect=lambda **_: FakeStream())
    monkeypatch.setattr(audio.sd, "InputStream", ctor)
    device = {"index": 17, "max_input_channels": 2}
    queue = begin_capture()
    input_device.stream = audio.InputDevice.open_stream(input_device, device)
    callback = ctor.call_args.kwargs["callback"]
    data = np.full((800, 2), 0.25, dtype=np.float32).view(PausedBlock)
    worker = threading.Thread(target=callback, args=(data, 800, None, None))
    worker.start()
    try:
        assert entered.wait(2)
        audio.stream_close()
        input_device.stream = audio.InputDevice.open_stream(input_device, device)
    finally:
        resume.set()
        worker.join(2)
    assert not worker.is_alive()
    assert queue.empty()
    assert not audio._device.capture.first_audio_seen
    ctor.call_args.kwargs["callback"](np.ones((1, 2), dtype=np.float32), 1, None, None)
    assert audio._device.capture.first_audio_seen
    assert isinstance(queue.get_nowait(), AudioChunk)


def test_inflight_callback_waiting_for_capture_lock_cannot_cross_recordings(
    monkeypatch,
):
    entering = threading.Event()

    class ObservedCapture(AudioCapture):
        @property
        def recording_id(self):
            current = super().recording_id
            entering.set()
            return current

    capture = ObservedCapture()
    audio.configure_input_device(capture)
    queue = begin_capture()
    loop = capture.loop
    assert loop is not None
    with capture.lock:
        worker = threading.Thread(
            target=audio.record_callback,
            args=(np.ones((1, 1), dtype=np.float32), 1, None, None),
        )
        worker.start()
        assert entering.wait(2)
        assert capture.finish("capture", 2.0)
        replacement = DictationTask("new", RecordingMode.POLISH)
        capture.begin(replacement, 3.0, loop=loop)

    worker.join(2)
    assert not worker.is_alive()
    assert isinstance(queue.get_nowait(), RecordingFinished)
    assert isinstance(replacement.audio_events.get_nowait(), RecordingStarted)
    assert queue.empty() and replacement.audio_events.empty()
    assert not capture.first_audio_seen


def test_closed_event_loop_cannot_take_down_stream_on_status_warning():
    loop = asyncio.new_event_loop()
    begin_capture(loop=loop)
    loop.close()
    audio.record_callback(np.ones((1, 1), dtype=np.float32), 1, None, Mock())
    assert not audio._device.capture.first_audio_seen


@pytest.mark.parametrize("registered", [True, False])
def test_empty_capture_catalog_backs_off_without_losing_selected_device(
    monkeypatch, caplog, input_device, registered
):
    enumerator = Mock()
    if not registered:
        enumerator.RegisterEndpointNotificationCallback.side_effect = OSError
    monkeypatch.setattr(audio.AudioUtilities, "GetDeviceEnumerator", lambda: enumerator)
    monkeypatch.setattr(audio.comtypes, "CoInitializeEx", lambda _: None)
    monkeypatch.setattr(audio.comtypes, "CoUninitialize", lambda: None)
    input_device._preferred_endpoint_id = "new"
    get_default = Mock(side_effect=AssertionError)
    monkeypatch.setattr(audio, "get_default_input", get_default)
    persisted = Mock()
    monkeypatch.setattr(audio, "set_app_state", persisted)
    devices = []
    monkeypatch.setattr(audio, "list_input_devices", lambda _: list(devices))
    waits = []

    def wait(delay):
        if devices:
            assert input_device.stream is not None
            input_device._shutdown.set()
        else:
            waits.append(delay)
            if len(waits) == 8:
                devices.append(("new", "Wireless Mic Rx"))
        return False

    monkeypatch.setattr(input_device._wake, "wait", wait)
    input_device._watch()
    assert waits == [0.5, 1.0, 2.0, 4.0] + ([8, 16, 30, 30] if registered else [5] * 4)
    assert input_device._preferred_endpoint_id == "new"
    persisted.assert_not_called()
    get_default.assert_not_called()
    warnings = [r for r in caplog.records if "暂不可用" in r.message]
    assert len(warnings) == 1 and not warnings[0].exc_info


def test_no_device_retries_preserve_recording_and_unregister_on_exit(
    monkeypatch, caplog, input_device: audio.InputDevice
) -> None:
    enumerator = Mock()
    monkeypatch.setattr(audio.AudioUtilities, "GetDeviceEnumerator", lambda: enumerator)
    monkeypatch.setattr(audio.comtypes, "CoInitializeEx", lambda _: None)
    uninitialize = Mock()
    monkeypatch.setattr(audio.comtypes, "CoUninitialize", uninitialize)
    queue = begin_capture(123.0)
    captured = np.array([[0.3]], dtype=np.float32)
    audio._device.capture.push(captured, 124.0)
    outcomes = iter([RuntimeError("no device")] * 4 + [None])
    real_reconcile = input_device.reconcile

    def reconcile(e):
        error = next(outcomes)
        if error:
            raise error
        real_reconcile(e)
        assert input_device.stream is not None and input_device.stream.active
        input_device._shutdown.set()

    monkeypatch.setattr(input_device, "reconcile", reconcile)
    waits = []
    monkeypatch.setattr(
        input_device._wake, "wait", lambda delay: waits.append(delay) or False
    )
    input_device._watch()
    assert waits == [0.5, 1.0, 2.0, 4.0]
    assert audio._device.capture.started_at == 123.0
    block = queue.get_nowait()
    assert isinstance(block, AudioChunk) and block.data is captured
    assert len([r for r in caplog.records if "暂不可用" in r.message]) == 1
    assert input_device.stream is None
    enumerator.UnregisterEndpointNotificationCallback.assert_called_once_with(
        enumerator.RegisterEndpointNotificationCallback.call_args.args[0]
    )
    uninitialize.assert_called_once()


@pytest.mark.parametrize("registered", [True, False])
def test_healthy_input_waits_for_notifications_or_fallback(
    monkeypatch, registered, input_device: audio.InputDevice
):
    enumerator = Mock()
    if not registered:
        enumerator.RegisterEndpointNotificationCallback.side_effect = OSError
    monkeypatch.setattr(audio.AudioUtilities, "GetDeviceEnumerator", lambda: enumerator)
    monkeypatch.setattr(audio.comtypes, "CoInitializeEx", lambda _: None)
    monkeypatch.setattr(audio.comtypes, "CoUninitialize", lambda: None)

    def wait(delay):
        assert delay == (None if registered else 5.0)
        input_device._shutdown.set()
        return False

    monkeypatch.setattr(input_device._wake, "wait", wait)
    input_device._watch()
    assert enumerator.UnregisterEndpointNotificationCallback.called is registered


def test_service_cancellation_joins_worker_before_return(
    monkeypatch, input_device: audio.InputDevice
) -> None:
    started = threading.Event()
    exited = threading.Event()

    def worker():
        started.set()
        input_device._shutdown.wait(2)
        exited.set()

    monkeypatch.setattr(input_device, "_watch", worker)

    async def run():
        service = asyncio.create_task(audio.watch_default_input())
        assert await asyncio.to_thread(started.wait, 2)
        service.cancel()
        with pytest.raises(asyncio.CancelledError):
            await service
        assert input_device._shutdown.is_set() and exited.is_set()

    asyncio.run(run())


def test_repeated_cancellation_waits_for_device_close(
    monkeypatch, input_device: audio.InputDevice
):
    started = threading.Event()
    closing = threading.Event()
    release = threading.Event()
    exited = threading.Event()

    def worker():
        started.set()
        assert input_device._shutdown.wait(2)
        closing.set()
        assert release.wait(2)
        exited.set()

    monkeypatch.setattr(input_device, "_watch", worker)

    async def run():
        service = asyncio.create_task(audio.watch_default_input())
        try:
            assert await asyncio.to_thread(started.wait, 2)
            service.cancel()
            assert await asyncio.to_thread(closing.wait, 2)
            service.cancel()
            await asyncio.sleep(0)
            assert not service.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await service
        assert exited.is_set()

    asyncio.run(run())
