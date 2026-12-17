from __future__ import annotations

import asyncio
from concurrent.futures import Future
from typing import Any, cast
from unittest.mock import Mock

import pytest

import src.audio.send_audio as send_audio_module
from src.audio import recording
from src.infra.cosmic import Cosmic
from src.keyboard import shortcut_handler
from src.transcribe.events import RecordingMode, TranscriptionCancelledEvent


def test_launch_reports_listening_as_user_visible_info(monkeypatch) -> None:
    previous_loop = Cosmic.loop
    previous_on = Cosmic.on
    had_queue_in = hasattr(Cosmic, "queue_in")
    previous_queue_in = getattr(Cosmic, "queue_in", None)
    events: list[tuple[str, str, str]] = []

    def submit(coroutine, _loop, **_kwargs):
        coroutine.close()
        return Future()

    monkeypatch.setattr(shortcut_handler, "submit_coroutine_threadsafe", submit)
    monkeypatch.setattr(shortcut_handler.status, "start", lambda: None)
    monkeypatch.setattr(shortcut_handler, "stream_start", lambda: True)
    monkeypatch.setattr(recording, "_recording_id", None)
    monkeypatch.setattr(recording, "_input_ready", None)
    monkeypatch.setattr(shortcut_handler, "_emit_status_overlay", lambda *_args: None)
    monkeypatch.setattr(shortcut_handler.Config, "play_start_music", False)
    monkeypatch.setattr(
        shortcut_handler.Config,
        "only_enable_microphones_when_pressed_record_shortcut",
        False,
    )
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", False)
    monkeypatch.setattr(shortcut_handler.Config, "pause_other_audio", False)
    monkeypatch.setattr(
        shortcut_handler,
        "log_event",
        lambda _logger, level, event, message, **_fields: events.append(
            (level, event, message)
        ),
    )
    loop = asyncio.new_event_loop()
    Cosmic.loop = loop
    Cosmic.on = False
    Cosmic.queue_in = asyncio.Queue()

    try:
        shortcut_handler.launch_task()
        assert not [event for event in events if event[0] == "INFO"]
        with recording.capture_lock:
            expected_id = recording.recording_id()
        assert expected_id is not None
        recording.publish_input_ready(expected_id, 1.0)
    finally:
        loop.close()
        Cosmic.loop = previous_loop
        Cosmic.on = previous_on
        if had_queue_in:
            Cosmic.queue_in = cast(Any, previous_queue_in)
        else:
            del Cosmic.queue_in

    assert [event for event in events if event[0] == "INFO"] == [
        ("INFO", "recording.listening_started", "正在聆听……")
    ]


def test_starting_feedback_precedes_slow_playback_detection(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(shortcut_handler.Config, "play_start_music", False)
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", False)
    monkeypatch.setattr(shortcut_handler.Config, "pause_other_audio", True)
    monkeypatch.setattr(shortcut_handler, "unpause_needed", False)
    monkeypatch.setattr(Cosmic, "loop", object())
    monkeypatch.setattr(
        "src.audio.recording.begin_recording", lambda _time, **_kwargs: None
    )
    monkeypatch.setattr(shortcut_handler, "stream_start", lambda: True)
    monkeypatch.setattr(shortcut_handler.status, "start", lambda: None)
    monkeypatch.setattr(
        shortcut_handler, "_emit_status_overlay", lambda *args: calls.append(args)
    )
    monkeypatch.setattr(
        shortcut_handler,
        "audio_playering_app_name",
        lambda excluded: calls.append(("scan", excluded)) or "music.exe",
    )
    monkeypatch.setattr(
        shortcut_handler.keyboard, "send", lambda _key: calls.append("pause")
    )

    def submit(coroutine, _loop, **_kwargs):
        coroutine.close()
        return Future()

    monkeypatch.setattr(shortcut_handler, "submit_coroutine_threadsafe", submit)
    shortcut_handler.launch_task()

    assert calls == [
        ("show", "starting"),
        ("scan", shortcut_handler._FEEDBACK_AUDIO_PROCESS_NAMES),
        "pause",
    ]
    assert shortcut_handler.unpause_needed


def test_launch_does_not_overlap_unfinished_audio_consumer(monkeypatch) -> None:
    overlay = Mock()
    launch_sound = Mock()

    monkeypatch.setattr(Cosmic, "on", False)
    job = Cosmic.dictation.claim(RecordingMode.POLISH)
    assert job is not None
    monkeypatch.setattr(shortcut_handler, "_emit_status_overlay", overlay)
    monkeypatch.setattr(shortcut_handler.Config, "play_start_music", True)
    monkeypatch.setattr("src.keyboard.play_music.play_feedback_sound", launch_sound)

    shortcut_handler.launch_task()
    assert Cosmic.dictation.current is job
    overlay.assert_called_once_with("show", "transcribing")
    launch_sound.assert_not_called()


def test_abandon_current_task_plays_cancel_feedback(monkeypatch) -> None:
    cancel_sound = Mock()
    monkeypatch.setattr(
        "src.keyboard.play_music.play_feedback_sound",
        cancel_sound,
    )
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", False)
    monkeypatch.setattr(shortcut_handler.Config, "pause_other_audio", False)
    monkeypatch.setattr(shortcut_handler, "_emit_status_overlay", lambda *_args: None)
    monkeypatch.setattr(shortcut_handler.status, "stop", lambda: None)
    monkeypatch.setattr(Cosmic, "on", False)
    job = Cosmic.dictation.claim(RecordingMode.POLISH)
    assert job is not None
    queued = []
    monkeypatch.setattr(shortcut_handler, "queue_recording_action", queued.append)
    shortcut_handler.request_abandon_current_task()
    assert job.cancelled
    cancel_sound.assert_not_called()
    assert len(queued) == 1
    queued[0]()

    cancel_sound.assert_called_once_with(
        "cancel",
        shortcut_handler.Path("assets/SpeechDisambiguation.wav"),
        "100",
    )


def test_escape_hook_suppresses_only_the_press_that_cancels(monkeypatch) -> None:
    hooks = {}

    def hook_key(key, callback, *, suppress):
        hooks[key] = (callback, suppress)

    def abandon() -> None:
        Cosmic.on = False

    monkeypatch.setattr(shortcut_handler.keyboard, "hook_key", hook_key)
    monkeypatch.setattr(shortcut_handler.Config, "toggle_textbox_context_shortcut", "")
    monkeypatch.setattr(shortcut_handler, "request_abandon_current_task", abandon)
    monkeypatch.setattr(shortcut_handler, "gui_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(shortcut_handler, "escape_abort_pressed", False)
    monkeypatch.setattr(Cosmic, "on", True)

    shortcut_handler.bond_shortcut()
    handler, suppress = hooks["esc"]
    key_down = shortcut_handler.keyboard.KeyboardEvent("down", 1, "esc")
    key_up = shortcut_handler.keyboard.KeyboardEvent("up", 1, "esc")

    assert suppress is True
    assert handler(key_down) is False
    assert handler(key_down) is False
    assert handler(key_up) is False
    assert handler(key_down) is True
    assert handler(key_up) is True


@pytest.mark.parametrize("stage", ["transcribing", "polishing"])
def test_escape_cancels_after_recording_stops(monkeypatch, stage: str) -> None:
    queued = Mock()
    monkeypatch.setattr(shortcut_handler, "queue_recording_action", queued)
    monkeypatch.setattr(shortcut_handler, "gui_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(shortcut_handler, "escape_abort_pressed", False)
    monkeypatch.setattr(Cosmic, "on", False)
    job = Cosmic.dictation.claim(RecordingMode.POLISH)
    assert job is not None
    if stage == "polishing":
        Cosmic.dictation.finish_sender(job)
    key_down = shortcut_handler.keyboard.KeyboardEvent("down", 1, "esc")
    key_up = shortcut_handler.keyboard.KeyboardEvent("up", 1, "esc")

    async def wait_for_reply() -> str:
        await asyncio.Event().wait()
        return "unexpected result"

    async def scenario():
        worker = asyncio.create_task(wait_for_reply())
        if stage == "polishing":
            job.processor = worker
        else:
            job.sender = worker
        await asyncio.sleep(0)
        assert shortcut_handler.escape_abort_handler(key_down) is False
        assert shortcut_handler.escape_abort_handler(key_up) is False
        assert job.cancelled
        async with asyncio.timeout(1):
            with pytest.raises(asyncio.CancelledError):
                await worker
        assert worker.cancelled()

    asyncio.run(scenario())
    queued.assert_called_once()


def test_escape_passes_through_when_idle(monkeypatch) -> None:
    abandon = Mock()
    monkeypatch.setattr(shortcut_handler, "request_abandon_current_task", abandon)
    monkeypatch.setattr(shortcut_handler, "escape_abort_pressed", False)
    monkeypatch.setattr(Cosmic, "on", False)

    assert (
        shortcut_handler.escape_abort_handler(
            shortcut_handler.keyboard.KeyboardEvent("down", 1, "esc")
        )
        is True
    )
    abandon.assert_not_called()


def test_aborted_transcription_emits_terminal_cancel(monkeypatch) -> None:
    async def scenario() -> None:
        entered = asyncio.Event()

        async def wait_for_audio(*_args):
            entered.set()
            await asyncio.Event().wait()

        output = asyncio.Queue()
        monkeypatch.setattr(Cosmic, "queue_out", output, raising=False)
        monkeypatch.setattr(send_audio_module, "_gather_audio_once", wait_for_audio)
        monkeypatch.setattr(
            send_audio_module, "get_tsf_speech_tip_bridge", lambda: Mock()
        )

        admitted = Cosmic.dictation.claim(RecordingMode.POLISH)
        assert admitted is not None
        task = asyncio.create_task(send_audio_module.send_audio(job=admitted))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        event = output.get_nowait()
        assert isinstance(event, TranscriptionCancelledEvent)
        job = Cosmic.dictation.current
        assert job is not None and job.task_id == event.task_id
        assert job.sender is None

    asyncio.run(scenario())


def test_recording_shortcut_is_suppressed(monkeypatch) -> None:
    hooks = {}

    def hook_key(key, callback, *, suppress):
        hooks[key] = (callback, suppress)

    monkeypatch.setattr(shortcut_handler.keyboard, "hook_key", hook_key)
    monkeypatch.setattr(shortcut_handler.Config, "toggle_textbox_context_shortcut", "")

    shortcut_handler.bond_shortcut()

    handler, suppress = hooks[shortcut_handler.Config.speech_recognition_shortcut]
    events = Mock()
    monkeypatch.setattr(shortcut_handler, "_record_shortcut_events", events)
    key_down = shortcut_handler.keyboard.KeyboardEvent("down", 102, "f15")
    key_up = shortcut_handler.keyboard.KeyboardEvent("up", 102, "f15")

    assert suppress is True
    assert handler(key_down) is False
    assert handler(key_up) is False
    assert [call.args[0] for call in events.put.call_args_list] == [
        (RecordingMode.POLISH, key_down),
        (RecordingMode.POLISH, key_up),
    ]


def test_native_recording_shortcut_only_replaces_matching_config(monkeypatch) -> None:
    monkeypatch.setenv("CAPSWRITER_NATIVE_HOTKEY", "f15,f16")
    monkeypatch.setattr(shortcut_handler.Config, "speech_recognition_shortcut", "f15")

    assert shortcut_handler.native_record_shortcut_matches("F15") is True
    assert shortcut_handler.native_record_shortcut_matches("f13") is False
    assert shortcut_handler.native_record_shortcut_matches("f16") is True

    monkeypatch.setattr(shortcut_handler.Config, "speech_recognition_shortcut", "f13")

    assert shortcut_handler.native_record_shortcut_matches("f15") is False


@pytest.mark.parametrize("enabled", [True, False])
def test_f16_recording_mode_and_textbox_shortcut_conflict(monkeypatch, enabled) -> None:
    hooks = {}
    monkeypatch.setattr(
        shortcut_handler.keyboard,
        "hook_key",
        lambda key, callback, *, suppress: hooks.setdefault(key, (callback, suppress)),
    )
    monkeypatch.setattr(
        shortcut_handler.Config, "toggle_textbox_context_shortcut", "f16"
    )
    monkeypatch.setattr(
        shortcut_handler.Config, "translation_shortcut_enabled", enabled
    )
    monkeypatch.setattr(
        shortcut_handler, "native_record_shortcut_matches", lambda _key=None: False
    )
    shortcut_handler.bond_shortcut()

    if not enabled:
        assert "f16" not in hooks
        return

    handler, suppress = hooks["f16"]
    assert suppress is True
    events = Mock()
    monkeypatch.setattr(shortcut_handler, "_record_shortcut_events", events)
    key_down = shortcut_handler.keyboard.KeyboardEvent("down", 103, "f16")
    assert handler(key_down) is False
    events.put.assert_called_once_with((RecordingMode.TRANSLATE, key_down))


def test_other_hotkey_finishes_original_recording_mode(monkeypatch) -> None:
    started = []
    finished = []
    monkeypatch.setattr(
        shortcut_handler, "launch_task", lambda mode: started.append(mode)
    )
    monkeypatch.setattr(shortcut_handler, "finish_task", lambda: finished.append(True))
    monkeypatch.setattr(shortcut_handler, "translation_shortcut_pressed", False)
    monkeypatch.setattr(shortcut_handler, "record_shortcut_pressed", False)
    monkeypatch.setattr(Cosmic, "on", False)

    shortcut_handler.record_shortcut_handler(
        shortcut_handler.keyboard.KeyboardEvent("down", 103, "f16"),
        RecordingMode.TRANSLATE,
    )
    assert started == [RecordingMode.TRANSLATE]
    Cosmic.on = True
    shortcut_handler.record_shortcut_handler(
        shortcut_handler.keyboard.KeyboardEvent("down", 102, "f15"),
        RecordingMode.POLISH,
    )
    assert finished == [True]


def test_recording_shortcut_worker_preserves_event_order(monkeypatch) -> None:
    monkeypatch.setattr(
        shortcut_handler.comtypes, "CoInitializeEx", lambda _flags: None
    )
    monkeypatch.setattr(shortcut_handler.comtypes, "CoUninitialize", lambda: None)
    events = [
        (
            RecordingMode.POLISH,
            shortcut_handler.keyboard.KeyboardEvent("down", 102, "f15"),
        ),
        (
            RecordingMode.POLISH,
            shortcut_handler.keyboard.KeyboardEvent("up", 102, "f15"),
        ),
    ]
    received = []

    def get():
        if events:
            return events.pop(0)
        raise StopIteration

    event_queue = Mock()
    event_queue.get.side_effect = get
    monkeypatch.setattr(shortcut_handler, "_record_shortcut_events", event_queue)
    monkeypatch.setattr(
        shortcut_handler,
        "record_shortcut_handler",
        lambda event, mode: received.append((event, mode)),
    )

    with pytest.raises(StopIteration):
        shortcut_handler._process_record_shortcut_events()

    assert [event.event_type for event, _mode in received] == ["down", "up"]
    assert [mode for _event, mode in received] == [
        RecordingMode.POLISH,
        RecordingMode.POLISH,
    ]
