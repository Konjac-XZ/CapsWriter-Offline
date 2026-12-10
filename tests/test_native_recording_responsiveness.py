import asyncio
import json
import queue
import threading
from collections.abc import Iterator
from concurrent.futures import Future
from typing import Any

import numpy as np
import pytest
from sounddevice import CallbackFlags

from src.audio.stream import record_callback
from src.gui_api import service
from src.keyboard import shortcut_handler
from src.keyboard.play_music import play_feedback_sound


@pytest.fixture
def recording_worker(monkeypatch) -> Iterator[None]:
    stop = object()

    class StoppableQueue(queue.Queue):
        def get(self, *args, **kwargs) -> Any:
            item = super().get(*args, **kwargs)
            if item is stop:
                raise StopIteration
            return item

    actions = StoppableQueue()
    monkeypatch.setattr(shortcut_handler, "_record_shortcut_events", actions)
    monkeypatch.setattr(
        shortcut_handler, "_ensure_record_shortcut_worker", lambda: None
    )

    def run() -> None:
        try:
            shortcut_handler._process_record_shortcut_events()
        except StopIteration:
            pass

    worker = threading.Thread(target=run)
    worker.start()
    try:
        yield
    finally:
        actions.put(stop)
        worker.join(timeout=5)
        assert not worker.is_alive()


def test_native_toggle_does_not_block_audio_loop_and_preserves_order(
    monkeypatch, recording_worker
):
    entered = threading.Event()
    release = threading.Event()
    calls = []
    loop_thread = threading.get_ident()

    def launch(_mode) -> None:
        calls.append(("start", threading.get_ident()))
        service.Cosmic.on = True
        entered.set()
        assert release.wait(timeout=5), "audio loop could not run during media scan"

    def finish() -> None:
        calls.append(("stop", threading.get_ident()))
        service.Cosmic.on = False

    monkeypatch.setattr(
        shortcut_handler, "native_record_shortcut_matches", lambda _: True
    )
    monkeypatch.setattr(shortcut_handler, "launch_task", launch)
    monkeypatch.setattr(shortcut_handler, "finish_task", finish)
    monkeypatch.setattr(shortcut_handler.Config, "translation_shortcut_enabled", True)
    monkeypatch.setattr(service.Cosmic, "on", False)

    async def scenario() -> None:
        first = asyncio.create_task(
            service._dispatch_command("toggle_recording", {"shortcut": "f15"})
        )
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            assert first.done()
            assert await first == {"accepted": True, "queued": True}
            # A second toggle must be evaluated on the worker after the first.
            second = asyncio.create_task(
                service._dispatch_command("toggle_recording", {"shortcut": "f16"})
            )
            await asyncio.sleep(0)
        finally:
            release.set()
        await asyncio.gather(first, second)
        await shortcut_handler.run_recording_action(lambda: None)

    asyncio.run(scenario())

    assert [name for name, _thread in calls] == ["start", "stop"]
    assert calls[0][1] == calls[1][1] != loop_thread


def test_disabled_translation_shortcut_rejects_native_recording(monkeypatch):
    actions = []
    monkeypatch.setattr(shortcut_handler.Config, "translation_shortcut_enabled", False)
    monkeypatch.setenv("CAPSWRITER_NATIVE_HOTKEY", "f15,f16")
    monkeypatch.setattr(shortcut_handler, "queue_recording_action", actions.append)
    monkeypatch.setattr(service.Cosmic, "on", True)

    result = asyncio.run(
        service._dispatch_command("toggle_recording", {"shortcut": "F16"})
    )

    assert result == {"accepted": False, "recording": True}
    assert not actions


def test_failed_native_action_does_not_kill_worker(recording_worker):
    def fail() -> None:
        raise OSError("Core Audio unavailable")

    async def scenario() -> None:
        with pytest.raises(OSError, match="Core Audio unavailable"):
            await shortcut_handler.run_recording_action(fail)
        called = []
        await shortcut_handler.run_recording_action(lambda: called.append(True))
        assert called == [True]

    asyncio.run(scenario())


@pytest.fixture
def isolated_recording(monkeypatch, recording_worker):
    for setting in (
        "play_start_music",
        "play_stop_music",
        "mute_other_audio",
        "pause_other_audio",
        "only_enable_microphones_when_pressed_record_shortcut",
    ):
        monkeypatch.setattr(shortcut_handler.Config, setting, False)
    monkeypatch.setattr(shortcut_handler, "task", None)
    monkeypatch.setattr(shortcut_handler, "unpause_needed", False)
    monkeypatch.setattr(shortcut_handler, "escape_abort_pressed", False)
    monkeypatch.setattr(shortcut_handler, "record_shortcut_pressed", False)
    monkeypatch.setattr(shortcut_handler, "translation_shortcut_pressed", False)
    monkeypatch.setattr(shortcut_handler.status, "start", lambda: None)
    monkeypatch.setattr(shortcut_handler.status, "stop", lambda: None)
    monkeypatch.setattr(shortcut_handler, "stream_start", lambda: True)
    monkeypatch.setattr(shortcut_handler, "gui_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "src.keyboard.play_music.play_feedback_sound", lambda *_args: None
    )
    monkeypatch.setattr("src.audio.recording._recording_id", None)
    monkeypatch.setattr("src.audio.recording._input_ready", None)
    for name, value in (
        ("on", False),
        ("transcribe_busy", False),
        ("loop", None),
        ("active_task_id", None),
        ("active_send_task", None),
        ("active_polish_task", None),
        ("abandon_requested", False),
        ("abandoned_task_ids", set()),
        ("first_audio_seen", False),
        ("recording_owner", None),
        ("queue_in", asyncio.Queue()),
    ):
        monkeypatch.setattr(shortcut_handler.Cosmic, name, value, raising=False)


@pytest.mark.parametrize("prepared_stream_ready", [True, False])
def test_native_feedback_waits_for_first_audio_even_after_stream_start(
    monkeypatch, isolated_recording, prepared_stream_ready
):
    frames = []
    logs = []

    def capture_frame(kind, **payload):
        frames.append((kind, payload))

    async def consume(_mode):
        pass

    monkeypatch.setenv("CAPSWRITER_GUI_PROTOCOL", "2")
    monkeypatch.setenv("CAPSWRITER_NATIVE_HOTKEY", "f15,f16")
    monkeypatch.setattr(shortcut_handler.Config, "speech_recognition_shortcut", "f15")
    monkeypatch.setattr(shortcut_handler.Config, "show_listening_overlay", True)
    monkeypatch.setattr(shortcut_handler.Config, "play_start_music", True)
    monkeypatch.setattr(shortcut_handler, "gui_event", capture_frame)
    monkeypatch.setattr("src.infra.gui_output.gui_event", capture_frame)
    monkeypatch.setattr(
        "src.keyboard.play_music.play_feedback_sound", play_feedback_sound
    )
    monkeypatch.setattr(shortcut_handler, "stream_start", lambda: prepared_stream_ready)
    monkeypatch.setattr(shortcut_handler, "send_audio", consume)
    monkeypatch.setattr(
        shortcut_handler,
        "log_event",
        lambda _logger, _level, event, _message, **fields: logs.append((event, fields)),
    )

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        result = await service._dispatch_command(
            "toggle_recording", {"shortcut": "f15", "feedback_id": "recording-1"}
        )
        assert result == {"accepted": True, "queued": True}
        await shortcut_handler.run_recording_action(lambda: None)
        assert [payload.get("state") for _, payload in frames] == [None, "starting"]
        audio = np.zeros((800, 1), dtype=np.float32)
        record_callback(audio, len(audio), None, CallbackFlags())
        record_callback(audio, len(audio), None, CallbackFlags())
        assert shortcut_handler.task is not None
        await asyncio.wrap_future(shortcut_handler.task)
        await asyncio.sleep(0)

    asyncio.run(scenario())

    assert [kind for kind, _ in frames] == [
        "audio_cue",
        "status_overlay",
        "status_overlay",
    ]
    cue, starting, listening = [payload for _, payload in frames]
    assert cue["cue"] == "start"
    assert (starting["action"], starting["state"]) == ("show", "starting")
    assert (listening["action"], listening["state"]) == ("show", "listening")
    assert cue["feedback_id"] == starting["feedback_id"] == listening["feedback_id"]
    assert listening["feedback_id"] == "recording-1"
    first_audio = dict(logs)["recording.listening_started"]
    assert first_audio["feedback_id"] == "recording-1"
    assert (
        0
        < cue["emitted_at"]
        <= starting["emitted_at"]
        <= first_audio["input_ready_at"]
        <= listening["emitted_at"]
    )


def test_immediate_start_failure_cannot_reshow_listening(
    monkeypatch, isolated_recording
):
    events = []
    terminal = threading.Event()
    monkeypatch.setattr(
        shortcut_handler,
        "_emit_status_overlay",
        lambda action, state=None: events.append((action, state)),
    )

    async def fail_immediately(_mode):
        await shortcut_handler.Cosmic.queue_in.get()
        events.append(("hide", None))
        terminal.set()

    # Allow an already-submitted consumer to complete before stream_start
    # returns. The consumer must instead be submitted after starting is sent.
    monkeypatch.setattr(shortcut_handler, "stream_start", lambda: terminal.wait(0.05))
    monkeypatch.setattr(shortcut_handler, "send_audio", fail_immediately)

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        assert shortcut_handler.task is not None
        await asyncio.wrap_future(shortcut_handler.task)

    asyncio.run(scenario())
    assert events == [("show", "starting"), ("hide", None)]


def test_deferred_start_cannot_reshow_completed_task(monkeypatch, isolated_recording):
    checks = iter([True, False])
    monkeypatch.setattr(
        shortcut_handler,
        "_has_unfinished_nonrecording_task",
        lambda: next(checks),
    )
    monkeypatch.setattr(
        shortcut_handler,
        "_emit_status_overlay",
        lambda *_args: pytest.fail("terminal overlay must stay hidden"),
    )

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_fast_finish_terminal_stays_after_transcribing(monkeypatch, isolated_recording):
    events = []
    terminal = threading.Event()
    monkeypatch.setattr(
        shortcut_handler,
        "_emit_status_overlay",
        lambda action, state=None: events.append((action, state)),
    )

    async def short_recording(_mode):
        while True:
            item = await shortcut_handler.Cosmic.queue_in.get()
            if item["type"] == "finish":
                events.append(("hide", None))
                terminal.set()
                return

    monkeypatch.setattr(shortcut_handler, "send_audio", short_recording)
    monkeypatch.setattr(shortcut_handler.status, "stop", lambda: terminal.wait(2))

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        await shortcut_handler.run_recording_action(shortcut_handler.finish_task)
        assert shortcut_handler.task is not None
        await asyncio.wrap_future(shortcut_handler.task)

    asyncio.run(scenario())
    assert events == [("show", "starting"), ("show", "transcribing"), ("hide", None)]


@pytest.mark.parametrize(
    ("stop_action", "terminal_overlay"),
    [
        ("finish_task", ("show", "transcribing")),
        ("cancel_task", ("hide", None)),
    ],
)
def test_pending_first_audio_cannot_reshow_overlay_after_rapid_stop(
    monkeypatch, isolated_recording, stop_action, terminal_overlay
):
    events = []
    monkeypatch.setattr(
        shortcut_handler,
        "_emit_status_overlay",
        lambda action, state=None: events.append((action, state)),
    )

    async def consume(_mode):
        while (await shortcut_handler.Cosmic.queue_in.get())["type"] not in {
            "finish",
            "cancel",
        }:
            pass

    monkeypatch.setattr(shortcut_handler, "send_audio", consume)

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        shortcut_handler.launch_task()
        audio = np.zeros((800, 1), dtype=np.float32)
        record_callback(audio, len(audio), None, CallbackFlags())
        getattr(shortcut_handler, stop_action)()
        assert shortcut_handler.task is not None
        await asyncio.wrap_future(shortcut_handler.task)

    asyncio.run(scenario())
    assert events == [("show", "starting"), terminal_overlay]


def test_stream_start_failure_still_drains_cancel_boundary(
    monkeypatch, isolated_recording
):
    received = []
    events = []

    def fail_stream():
        raise OSError("input disconnected")

    async def consume_cancel(_mode):
        for _ in range(2):
            received.append((await shortcut_handler.Cosmic.queue_in.get())["type"])

    monkeypatch.setattr(shortcut_handler, "stream_start", fail_stream)
    monkeypatch.setattr(shortcut_handler, "send_audio", consume_cancel)
    monkeypatch.setattr(
        shortcut_handler,
        "_emit_status_overlay",
        lambda action, state=None: events.append((action, state)),
    )

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        assert shortcut_handler.task is not None
        await asyncio.wrap_future(shortcut_handler.task)

    asyncio.run(scenario())
    assert received == ["begin", "cancel"]
    assert events == [("show", "starting"), ("hide", None)]
    assert not shortcut_handler.Cosmic.on


def test_escape_during_media_scan_restores_audio_on_same_worker(
    monkeypatch, isolated_recording
):
    entered = threading.Event()
    release = threading.Event()
    media_calls = []
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)
    monkeypatch.setattr(shortcut_handler.Config, "pause_other_audio", True)
    monkeypatch.setattr(shortcut_handler, "_emit_status_overlay", lambda *_args: None)
    monkeypatch.setattr(
        shortcut_handler,
        "mute_all_sessions",
        lambda: media_calls.append(("mute", threading.get_ident())),
    )
    monkeypatch.setattr(
        shortcut_handler,
        "unmute_all_sessions",
        lambda: media_calls.append(("unmute", threading.get_ident())),
    )
    monkeypatch.setattr(
        shortcut_handler.keyboard,
        "send",
        lambda _key: media_calls.append(("play/pause", threading.get_ident())),
    )

    def scan(_excluded):
        entered.set()
        assert release.wait(5)
        return "music.exe"

    async def consume_cancel(_mode):
        while (await shortcut_handler.Cosmic.queue_in.get())["type"] != "cancel":
            pass

    monkeypatch.setattr(shortcut_handler, "audio_playering_app_name", scan)
    monkeypatch.setattr(shortcut_handler, "send_audio", consume_cancel)

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        launch = asyncio.create_task(
            shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        )
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            key = shortcut_handler.keyboard.KeyboardEvent("down", 1, "esc")
            assert shortcut_handler.escape_abort_handler(key) is False
        finally:
            release.set()
        await launch
        await shortcut_handler.run_recording_action(lambda: None)
        assert shortcut_handler.task is not None
        await asyncio.wrap_future(shortcut_handler.task)

    asyncio.run(scenario())
    assert [name for name, _thread in media_calls] == [
        "mute",
        "play/pause",
        "unmute",
        "play/pause",
    ]
    assert len({thread for _name, thread in media_calls}) == 1
    assert media_calls[0][1] != threading.get_ident()
    assert not shortcut_handler.Cosmic.on
    assert not shortcut_handler.unpause_needed


def test_pending_consumer_prevents_second_start(monkeypatch, isolated_recording):
    submitted = []

    def submit(coroutine, _loop, **_kwargs):
        coroutine.close()
        pending: Future[None] = Future()
        submitted.append(pending)
        return pending

    monkeypatch.setattr(shortcut_handler, "submit_coroutine_threadsafe", submit)
    monkeypatch.setattr(shortcut_handler, "_emit_status_overlay", lambda *_args: None)

    def rapid_keys():
        shortcut_handler.launch_task()
        shortcut_handler.finish_task()
        shortcut_handler.launch_task()

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(rapid_keys)
        assert len(submitted) == 1
        assert not shortcut_handler.Cosmic.on
        submitted[0].cancel()

    asyncio.run(scenario())


def test_escape_signals_cancellation_while_finish_audio_cleanup_is_blocked(
    monkeypatch, isolated_recording
):
    entered = threading.Event()
    release = threading.Event()
    delivered = []
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)
    monkeypatch.setattr(shortcut_handler, "mute_all_sessions", lambda: None)
    monkeypatch.setattr(shortcut_handler, "_emit_status_overlay", lambda *_args: None)

    def restore():
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(shortcut_handler, "unmute_all_sessions", restore)

    async def scenario():
        deliver = asyncio.Event()

        async def consumer(_mode):
            shortcut_handler.Cosmic.active_task_id = "blocked-finish"
            shortcut_handler.Cosmic.active_send_task = asyncio.current_task()
            while (await shortcut_handler.Cosmic.queue_in.get())["type"] != "finish":
                pass
            await deliver.wait()
            if "blocked-finish" not in shortcut_handler.Cosmic.abandoned_task_ids:
                delivered.append("should not reach foreground")

        monkeypatch.setattr(shortcut_handler, "send_audio", consumer)
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        finish = asyncio.create_task(
            shortcut_handler.run_recording_action(shortcut_handler.finish_task)
        )
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            key = shortcut_handler.keyboard.KeyboardEvent("down", 1, "esc")
            assert shortcut_handler.escape_abort_handler(key) is False
            assert "blocked-finish" in shortcut_handler.Cosmic.abandoned_task_ids
            deliver.set()
            await asyncio.sleep(0)
            assert delivered == []
            assert not finish.done()
        finally:
            release.set()
        await finish
        await shortcut_handler.run_recording_action(lambda: None)
        assert shortcut_handler.task is not None
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wrap_future(shortcut_handler.task)

    asyncio.run(scenario())
    assert delivered == []


def test_queued_abandon_cleanup_does_not_cancel_replacement(
    monkeypatch, isolated_recording
):
    entered = threading.Event()
    release = threading.Event()
    cancelled = []

    def block():
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(
        shortcut_handler, "_restore_abandoned_recording", lambda: cancelled.append(True)
    )

    async def scenario():
        original: Future[None] = Future()
        replacement: Future[None] = Future()
        monkeypatch.setattr(shortcut_handler, "task", original)
        shortcut_handler.Cosmic.recording_owner = "original"
        blocked = asyncio.create_task(shortcut_handler.run_recording_action(block))
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            cleanup = shortcut_handler.request_abandon_current_task()
            shortcut_handler.task = replacement
            shortcut_handler.Cosmic.recording_owner = "replacement"
        finally:
            release.set()
        await blocked
        await asyncio.wrap_future(cleanup)

    asyncio.run(scenario())
    assert cancelled == []


def test_escape_before_consumer_submit_cancels_same_recording(
    monkeypatch, isolated_recording
):
    entered = threading.Event()
    release = threading.Event()
    received = []
    monkeypatch.setattr(shortcut_handler, "_emit_status_overlay", lambda *_args: None)

    def open_stream():
        entered.set()
        assert release.wait(5)
        return True

    async def consumer(_mode):
        while True:
            kind = (await shortcut_handler.Cosmic.queue_in.get())["type"]
            received.append(kind)
            if kind == "cancel":
                return

    monkeypatch.setattr(shortcut_handler, "stream_start", open_stream)
    monkeypatch.setattr(shortcut_handler, "send_audio", consumer)

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        launch = asyncio.create_task(
            shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        )
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            assert shortcut_handler.task is None
            key = shortcut_handler.keyboard.KeyboardEvent("down", 1, "esc")
            assert shortcut_handler.escape_abort_handler(key) is False
        finally:
            release.set()
        await launch
        await shortcut_handler.run_recording_action(lambda: None)
        assert shortcut_handler.task is not None
        await asyncio.wrap_future(shortcut_handler.task)

    asyncio.run(scenario())
    assert received == ["begin", "cancel"]
    assert not shortcut_handler.Cosmic.on


def test_stdin_abandon_is_read_during_slow_finish_cleanup(
    monkeypatch, isolated_recording
):
    entered = threading.Event()
    release = threading.Event()
    reader_closed = threading.Event()
    commands = queue.Queue()
    acknowledged = threading.Event()
    monkeypatch.setattr(service, "gui_protocol_enabled", lambda: True)
    monkeypatch.setattr(
        shortcut_handler, "native_record_shortcut_matches", lambda _: True
    )
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)
    monkeypatch.setattr(shortcut_handler, "_emit_status_overlay", lambda *_args: None)
    monkeypatch.setattr(shortcut_handler.Cosmic, "on", True)
    monkeypatch.setattr(shortcut_handler.Cosmic, "active_task_id", "stdin-cancel")
    monkeypatch.setattr(shortcut_handler.Cosmic, "recording_owner", "stdin-cancel")

    class InputLines:
        def __iter__(self):
            return self

        def __next__(self):
            line = commands.get()
            if line is None:
                reader_closed.set()
                raise StopIteration
            return line

    def restore():
        entered.set()
        assert release.wait(5)

    def capture_event(event, **payload):
        if event == "command_result" and payload.get("command") == "abandon_current":
            acknowledged.set()

    def send(command, **payload):
        commands.put(
            service.COMMAND_MARKER
            + json.dumps({"protocol_version": 2, "command": command, **payload})
            + "\n"
        )

    monkeypatch.setattr(service.sys, "stdin", InputLines())
    monkeypatch.setattr(service, "gui_event", capture_event)
    monkeypatch.setattr(shortcut_handler, "unmute_all_sessions", restore)

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        owner = asyncio.create_task(service.run_gui_command_loop())
        try:
            send("toggle_recording", shortcut="f15")
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            send("abandon_current")
            async with asyncio.timeout(2):
                while not acknowledged.is_set():
                    await asyncio.sleep(0.001)
            # The real stdin loop has signalled cancellation before the worker
            # is released, so a final result arriving now cannot be delivered.
            assert not release.is_set()
            assert "stdin-cancel" in shortcut_handler.Cosmic.abandoned_task_ids
            assert shortcut_handler.Cosmic.abandon_requested
        finally:
            release.set()
            send("shutdown")
            commands.put(None)
            async with asyncio.timeout(2):
                await owner
                while not reader_closed.is_set():
                    await asyncio.sleep(0.001)
        await shortcut_handler.run_recording_action(lambda: None)

    asyncio.run(scenario())
