from __future__ import annotations

import asyncio
import threading
from typing import Any, cast
from unittest.mock import Mock

import numpy as np
import pytest

from src.audio import stream as audio
from src.audio.default_input import (
    DEVICE_FRIENDLY_NAME_FMTID,
    DefaultInputNotifications,
)
from src.infra.cosmic import Cosmic

_REAL_STREAM_OPEN = audio.stream_open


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
def isolated_audio(monkeypatch):
    monkeypatch.setattr(Cosmic, "stream", None)
    monkeypatch.setattr(Cosmic, "on", False)
    monkeypatch.setattr(Cosmic, "builtin_microphone_warning_shown", False)
    monkeypatch.setattr(audio, "_running", False)
    monkeypatch.setattr(audio, "_endpoint_id", None)
    monkeypatch.setattr(audio, "_volume_device_ids", None)
    monkeypatch.setattr(audio, "_volume_endpoint_id", None)
    monkeypatch.setattr(audio, "maximize_input_volumes", Mock())
    monkeypatch.setattr(audio, "_device_name", "")
    monkeypatch.setattr(audio, "_input_devices", [("new", "Wireless Mic Rx")])
    monkeypatch.setattr(audio, "_preferred_endpoint_id", "")
    monkeypatch.setattr(audio, "_stream_token", None)
    monkeypatch.setattr(audio, "_last_callback_warning", 0.0)
    monkeypatch.setattr(audio, "_wake", threading.Event())
    monkeypatch.setattr(audio, "_shutdown", threading.Event())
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
    monkeypatch.setattr(audio, "stream_open", Mock(side_effect=lambda *_: FakeStream()))


def test_default_change_replaces_healthy_stream_but_duplicate_does_not() -> None:
    old = FakeStream()
    old.active = True
    Cosmic.stream = cast(Any, old)
    Cosmic.on = 123.0
    audio._running = True
    audio._endpoint_id = "old"
    audio._reconcile_input(None)
    new = cast(FakeStream, Cosmic.stream)
    assert old.close_calls == 1 and new.start_calls == 1
    assert Cosmic.on == 123.0
    audio._reconcile_input(None)
    assert new.close_calls == 0 and new.start_calls == 1
    cast(Mock, audio._reload_portaudio).assert_called_once()
    cast(Mock, audio.stream_open).assert_called_once_with(
        cast(Mock, audio._find_wasapi_input).return_value
    )
    cast(Mock, audio.maximize_input_volumes).assert_called_once()


def test_volume_applies_on_start_catalog_and_selected_input_changes(monkeypatch):
    audio._reconcile_input(None)
    audio._reconcile_input(None)
    maximize = cast(Mock, audio.maximize_input_volumes)
    maximize.assert_called_once_with(None)
    monkeypatch.setattr(
        audio, "list_input_devices", lambda _: [("new", "Mic"), ("other", "Other")]
    )
    audio._reconcile_input(None)
    assert maximize.call_count == 2
    monkeypatch.setattr(audio, "get_default_input", lambda _: ("other", "Other"))
    audio._reconcile_input(None)
    assert maximize.call_count == 3


def test_custom_input_uses_wasapi_and_persists_selection(monkeypatch) -> None:
    persisted = []
    selected = {"index": 17, "name": "Wireless Mic Rx", "max_input_channels": 2}
    monkeypatch.setattr(
        audio, "set_app_state", lambda key, value: persisted.append((key, value))
    )
    monkeypatch.setattr(audio, "_find_wasapi_input", Mock(return_value=selected))

    snapshot = audio.set_input_device("new")
    audio._reconcile_input(None)

    assert persisted == [(audio.INPUT_DEVICE_STATE_KEY, "new")]
    assert snapshot[1]["selected"] is True
    assert audio.get_active_input_device_name() == "Wireless Mic Rx"
    cast(Mock, audio.stream_open).assert_called_once_with(selected)


def test_missing_custom_input_falls_back_to_default(monkeypatch) -> None:
    persisted = []
    audio._preferred_endpoint_id = "missing"
    monkeypatch.setattr(
        audio, "set_app_state", lambda key, value: persisted.append((key, value))
    )

    audio._reconcile_input(None)

    assert persisted == [(audio.INPUT_DEVICE_STATE_KEY, "")]
    assert audio._preferred_endpoint_id == ""
    assert audio.get_input_device_snapshot()[0]["selected"] is True
    assert Cosmic.stream is not None


@pytest.mark.parametrize("pressed_only", [True, False])
def test_capture_state_and_prepared_stream_reuse(pressed_only) -> None:
    audio.Config.only_enable_microphones_when_pressed_record_shortcut = pressed_only
    audio._reconcile_input(None)
    prepared = cast(Any, Cosmic.stream)
    assert prepared.active is (not pressed_only)
    Cosmic.on = True
    assert audio.stream_start()
    assert prepared.start_calls == 1
    Cosmic.on = False
    if pressed_only:
        audio.stream_stop()
        assert not prepared.active and prepared.close_calls == 0
    audio._reconcile_input(None)
    cast(Mock, audio._reload_portaudio).assert_called_once()


def test_failed_start_is_recovered_without_aborting_recording(monkeypatch) -> None:
    broken = FakeStream(start_error=RuntimeError("unplugged"))
    Cosmic.stream = cast(Any, broken)
    Cosmic.on = True
    assert audio.stream_start() is False
    assert Cosmic.on is True and Cosmic.stream is None
    audio._reconcile_input(None)
    assert Cosmic.stream is not None and Cosmic.stream.active


@pytest.mark.parametrize("ended", [False, True])
def test_ending_or_shutdown_during_device_open_does_not_restart_capture(
    monkeypatch, ended
) -> None:
    Cosmic.on = True
    prepared = FakeStream()

    def open_stream(_device=None):
        if ended:
            Cosmic.on = False
            audio.stream_stop()
        else:
            audio._shutdown.set()
        return prepared

    monkeypatch.setattr(audio, "stream_open", open_stream)
    audio._reconcile_input(None)
    assert prepared.start_calls == 0


def test_change_during_refresh_discards_stale_stream(monkeypatch) -> None:
    monkeypatch.setattr(
        audio, "get_default_input", Mock(side_effect=[("a", "A"), ("b", "B")])
    )
    with pytest.raises(RuntimeError, match="再次改变"):
        audio._reconcile_input(None)
    assert Cosmic.stream is None
    assert audio._endpoint_id is None


def test_stopped_unexpectedly_rebuilds_stream() -> None:
    Cosmic.on = True
    audio._reconcile_input(None)
    old = cast(Any, Cosmic.stream)
    old.active = False
    assert audio.stream_start() is False
    audio._reconcile_input(None)
    assert old.close_calls == 1
    assert Cosmic.stream is not None and Cosmic.stream.active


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
    monkeypatch, caplog, name, warns
) -> None:
    monkeypatch.setattr(audio, "get_default_input", lambda _: ("new", name))
    audio._reconcile_input(None)
    assert not Cosmic.builtin_microphone_warning_shown
    Cosmic.on = True
    audio.stream_start()
    audio.stream_stop()
    audio.stream_start()
    assert Cosmic.builtin_microphone_warning_shown is warns
    assert len([r for r in caplog.records if "本机内置麦克风" in r.message]) == int(
        warns
    )


def test_notification_filters_default_role_and_never_opens_stream() -> None:
    wake = Mock()
    notifications = DefaultInputNotifications(wake)
    notifications.OnDefaultDeviceChanged(0, 0, "speaker")
    notifications.OnDefaultDeviceChanged(1, 2, "communications")
    wake.assert_not_called()
    notifications.OnDefaultDeviceChanged(1, 0, "mic")
    wake.assert_called_once()
    cast(Mock, audio.stream_open).assert_not_called()


def test_notification_refreshes_catalog_when_device_is_renamed() -> None:
    wake = Mock()
    notifications = DefaultInputNotifications(wake)
    notifications.on_property_value_changed("mic", None, DEVICE_FRIENDLY_NAME_FMTID, 13)
    wake.assert_not_called()
    notifications.on_property_value_changed(
        "mic", None, DEVICE_FRIENDLY_NAME_FMTID.upper(), 14
    )
    wake.assert_called_once()


def test_channel_changes_keep_one_queue_format(monkeypatch) -> None:
    queue = asyncio.Queue()
    monkeypatch.setattr(Cosmic, "queue_in", queue, raising=False)
    loop = Mock()
    loop.call_soon_threadsafe.side_effect = lambda callback, *args: callback(*args)
    monkeypatch.setattr(Cosmic, "loop", loop)
    monkeypatch.setattr(Cosmic, "first_audio_seen", True)
    Cosmic.on = True
    audio.record_callback(
        np.array([[1], [0]], dtype=np.float32), 2, None, cast(Any, None)
    )
    audio.record_callback(
        np.array([[1, 0], [0, 1]], dtype=np.float32), 2, None, cast(Any, None)
    )
    data = np.concatenate([queue.get_nowait()["data"], queue.get_nowait()["data"]])
    assert data.shape == (4, 1) and data.dtype == np.float32
    np.testing.assert_array_equal(data[:, 0], [1, 0, 0.5, 0.5])


def test_callback_status_warning_is_deferred_and_throttled(monkeypatch) -> None:
    loop = Mock()
    monkeypatch.setattr(Cosmic, "loop", loop)
    monkeypatch.setattr(Cosmic, "queue_in", asyncio.Queue(), raising=False)
    monkeypatch.setattr(Cosmic, "first_audio_seen", True)
    monkeypatch.setattr(audio.time, "time", Mock(side_effect=[10.0, 12.0, 16.0]))
    Cosmic.on = True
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
    monkeypatch,
) -> None:
    ctor = Mock(return_value=FakeStream())
    monkeypatch.setattr(audio.sd, "InputStream", ctor)
    monkeypatch.setattr(
        audio.sd, "query_devices", lambda **kw: {"index": 17, "max_input_channels": 2}
    )
    callback = Mock()
    monkeypatch.setattr(audio, "record_callback", callback)
    Cosmic.stream = _REAL_STREAM_OPEN()
    assert ctor.call_args.kwargs["device"] == 17
    assert ctor.call_args.kwargs["blocksize"] == 800
    old_callback = ctor.call_args.kwargs["callback"]
    old_finished = ctor.call_args.kwargs["finished_callback"]
    audio._running = True
    old_finished()
    assert audio._wake.is_set()
    audio._wake.clear()
    audio.stream_close()
    old_callback(None, None, None, None)
    old_finished()
    callback.assert_not_called()
    assert not audio._wake.is_set()


def test_no_device_retries_preserve_recording_and_unregister_on_exit(
    monkeypatch, caplog
) -> None:
    enumerator = Mock()
    monkeypatch.setattr(audio.AudioUtilities, "GetDeviceEnumerator", lambda: enumerator)
    monkeypatch.setattr(audio.comtypes, "CoInitializeEx", lambda _: None)
    uninitialize = Mock()
    monkeypatch.setattr(audio.comtypes, "CoUninitialize", uninitialize)
    Cosmic.on = 123.0
    captured = np.array([[0.3]], dtype=np.float32)
    queue = asyncio.Queue()
    queue.put_nowait({"type": "data", "data": captured})
    monkeypatch.setattr(Cosmic, "queue_in", queue, raising=False)
    outcomes = iter([RuntimeError("no device")] * 4 + [None])
    real_reconcile = audio._reconcile_input

    def reconcile(e):
        error = next(outcomes)
        if error:
            raise error
        real_reconcile(e)
        assert Cosmic.stream is not None and Cosmic.stream.active
        audio._shutdown.set()

    monkeypatch.setattr(audio, "_reconcile_input", reconcile)
    waits = []
    monkeypatch.setattr(audio._wake, "wait", lambda delay: waits.append(delay) or False)
    audio._watch_default_input()
    assert waits == [0.5, 1.0, 2.0, 4.0]
    assert Cosmic.on == 123.0 and queue.get_nowait()["data"] is captured
    assert len([r for r in caplog.records if "暂不可用" in r.message]) == 1
    assert Cosmic.stream is None
    enumerator.UnregisterEndpointNotificationCallback.assert_called_once_with(
        enumerator.RegisterEndpointNotificationCallback.call_args.args[0]
    )
    uninitialize.assert_called_once()


@pytest.mark.parametrize("registered", [True, False])
def test_healthy_input_waits_for_notifications_or_fallback(monkeypatch, registered):
    enumerator = Mock()
    if not registered:
        enumerator.RegisterEndpointNotificationCallback.side_effect = OSError
    monkeypatch.setattr(audio.AudioUtilities, "GetDeviceEnumerator", lambda: enumerator)
    monkeypatch.setattr(audio.comtypes, "CoInitializeEx", lambda _: None)
    monkeypatch.setattr(audio.comtypes, "CoUninitialize", lambda: None)

    def wait(delay):
        assert delay == (None if registered else 5.0)
        audio._shutdown.set()
        return False

    monkeypatch.setattr(audio._wake, "wait", wait)
    audio._watch_default_input()
    assert enumerator.UnregisterEndpointNotificationCallback.called is registered


def test_service_cancellation_joins_worker_before_return(monkeypatch) -> None:
    started = threading.Event()
    exited = threading.Event()

    def worker():
        started.set()
        audio._shutdown.wait(2)
        exited.set()

    monkeypatch.setattr(audio, "_watch_default_input", worker)

    async def run():
        service = asyncio.create_task(audio.watch_default_input())
        assert await asyncio.to_thread(started.wait, 2)
        service.cancel()
        with pytest.raises(asyncio.CancelledError):
            await service
        assert audio._shutdown.is_set() and exited.is_set()

    asyncio.run(run())
