import asyncio
import json
import queue
import threading
from collections.abc import Iterator
from concurrent.futures import Future
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from sounddevice import CallbackFlags

from src.audio.events import (
    AudioChunk,
    RecordingCancelled,
    RecordingFinished,
    RecordingStarted,
)
from src.audio.stream import record_callback
from src.gui_api import service
from src.keyboard import recording_controller, recording_media, shortcut_handler
from src.keyboard.play_music import play_feedback_sound
from src.transcribe.events import RecordingMode


@pytest.fixture
def recording_worker(monkeypatch) -> Iterator[None]:
    monkeypatch.setattr(
        shortcut_handler, "keys", shortcut_handler.ShortcutInteraction()
    )
    monkeypatch.setattr(
        shortcut_handler,
        "controller",
        recording_controller.RecordingController(
            lambda callback: shortcut_handler.queue_recording_action(callback)
        ),
    )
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

    capture = SimpleNamespace(active=False)

    def launch(_mode) -> None:
        calls.append(("start", threading.get_ident()))
        capture.active = True
        entered.set()
        assert release.wait(timeout=5), "audio loop could not run during media scan"

    def finish() -> None:
        calls.append(("stop", threading.get_ident()))
        capture.active = False

    monkeypatch.setattr(
        shortcut_handler, "native_record_shortcut_matches", lambda _: True
    )
    monkeypatch.setattr(shortcut_handler, "launch_task", launch)
    monkeypatch.setattr(shortcut_handler, "finish_task", finish)
    monkeypatch.setattr(shortcut_handler.Config, "translation_shortcut_enabled", True)
    monkeypatch.setattr(service.Cosmic, "capture", capture)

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
    monkeypatch.setattr(service.Cosmic, "capture", SimpleNamespace(active=True))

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
def media(monkeypatch):
    playback = recording_media.RecordingMedia()
    monkeypatch.setattr(recording_controller, "RecordingMedia", lambda: playback)
    return playback


@pytest.fixture
def isolated_recording(monkeypatch, recording_worker, media):
    for setting in (
        "play_start_music",
        "play_stop_music",
        "mute_other_audio",
        "pause_other_audio",
        "only_enable_microphones_when_pressed_record_shortcut",
    ):
        monkeypatch.setattr(shortcut_handler.Config, setting, False)
    submissions = []
    submit = recording_controller.submit_coroutine_threadsafe

    def track_submission(*args, **kwargs):
        future = submit(*args, **kwargs)
        submissions.append(future)
        return future

    monkeypatch.setattr(
        recording_controller, "submit_coroutine_threadsafe", track_submission
    )
    monkeypatch.setattr(shortcut_handler.controller.status, "start", lambda: None)
    monkeypatch.setattr(shortcut_handler.controller.status, "stop", lambda: None)
    monkeypatch.setattr(recording_controller, "stream_start", lambda: True)
    monkeypatch.setattr(shortcut_handler, "gui_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        recording_controller, "gui_event", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "src.keyboard.play_music.play_feedback_sound", lambda *_args: None
    )
    return submissions


@pytest.mark.parametrize("prepared_stream_ready", [True, False])
def test_native_feedback_waits_for_first_audio_even_after_stream_start(
    monkeypatch, isolated_recording, prepared_stream_ready
):
    frames = []
    logs = []

    def capture_frame(kind, **payload):
        frames.append((kind, payload))

    async def consume(*, job):
        while not isinstance(await job.audio_events.get(), AudioChunk):
            pass
        service.Cosmic.capture.finish(job.task_id, 2.0)

    monkeypatch.setenv("CAPSWRITER_GUI_PROTOCOL", "2")
    monkeypatch.setenv("CAPSWRITER_NATIVE_HOTKEY", "f15,f16")
    monkeypatch.setattr(shortcut_handler.Config, "speech_recognition_shortcut", "f15")
    monkeypatch.setattr(shortcut_handler.Config, "show_listening_overlay", True)
    monkeypatch.setattr(shortcut_handler.Config, "play_start_music", True)
    monkeypatch.setattr(recording_controller, "gui_event", capture_frame)
    monkeypatch.setattr("src.infra.gui_output.gui_event", capture_frame)
    monkeypatch.setattr(
        "src.keyboard.play_music.play_feedback_sound", play_feedback_sound
    )
    monkeypatch.setattr(
        recording_controller, "stream_start", lambda: prepared_stream_ready
    )
    monkeypatch.setattr(recording_controller, "send_audio", consume)
    monkeypatch.setattr(
        recording_controller,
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
        assert len(isolated_recording) == 1
        await asyncio.wrap_future(isolated_recording[0])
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
        recording_controller,
        "emit_status_overlay",
        lambda action, state=None: events.append((action, state)),
    )

    async def fail_immediately(*, job):
        await job.audio_events.get()
        terminal.set()

    # Allow an already-submitted consumer to complete before stream_start
    # returns. The consumer must instead be submitted after starting is sent.
    monkeypatch.setattr(
        recording_controller, "stream_start", lambda: terminal.wait(0.05)
    )
    monkeypatch.setattr(recording_controller, "send_audio", fail_immediately)

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        assert len(isolated_recording) == 1
        await asyncio.wrap_future(isolated_recording[0])
        await shortcut_handler.run_recording_action(lambda: None)

    asyncio.run(scenario())
    assert events == [("show", "starting"), ("hide", None)]


def test_deferred_start_cannot_reshow_completed_task(monkeypatch, isolated_recording):
    session = service.Cosmic.dictation
    job = session.claim(RecordingMode.POLISH)
    assert job is not None
    session.finish_sender(job)
    monkeypatch.setattr(
        recording_controller,
        "emit_status_overlay",
        lambda *_args: pytest.fail("terminal overlay must stay hidden"),
    )

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        shortcut_handler.launch_task()
        session.finish_result(job)
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_archive_still_pending_must_not_reshow_completed_overlay(
    monkeypatch, isolated_recording
):
    session = service.Cosmic.dictation
    job = session.claim(RecordingMode.POLISH)
    assert job is not None
    session.finish_result(job)
    assert session.busy
    monkeypatch.setattr(recording_controller, "emit_status_overlay", pytest.fail)
    shortcut_handler.launch_task()
    assert session.current is job
    assert not isolated_recording


def test_start_feedback_exception_releases_reservation(monkeypatch, isolated_recording):
    def fail(*args, **kwargs):
        raise RuntimeError("failed to play")

    monkeypatch.setattr(shortcut_handler.Config, "play_start_music", True)
    monkeypatch.setattr("src.keyboard.play_music.play_feedback_sound", fail)

    async def scenario():
        service.Cosmic.loop = asyncio.get_running_loop()
        with pytest.raises(RuntimeError, match="failed to play"):
            shortcut_handler.launch_task()
        assert not service.Cosmic.dictation.busy
        assert not service.Cosmic.capture.active
        assert not isolated_recording

    asyncio.run(scenario())


def test_fast_finish_terminal_stays_after_transcribing(monkeypatch, isolated_recording):
    events = []
    terminal = threading.Event()
    monkeypatch.setattr(
        recording_controller,
        "emit_status_overlay",
        lambda action, state=None: events.append((action, state)),
    )

    async def short_recording(*, job):
        while True:
            item = await job.audio_events.get()
            if isinstance(item, RecordingFinished):
                events.append(("hide", None))
                terminal.set()
                return

    monkeypatch.setattr(recording_controller, "send_audio", short_recording)
    monkeypatch.setattr(
        shortcut_handler.controller.status, "stop", lambda: terminal.wait(2)
    )

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        await shortcut_handler.run_recording_action(shortcut_handler.finish_task)
        assert len(isolated_recording) == 1
        await asyncio.wrap_future(isolated_recording[0])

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
        recording_controller,
        "emit_status_overlay",
        lambda action, state=None: events.append((action, state)),
    )

    async def consume(*, job):
        while not isinstance(
            await job.audio_events.get(),
            (RecordingFinished, RecordingCancelled),
        ):
            pass

    monkeypatch.setattr(recording_controller, "send_audio", consume)

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        shortcut_handler.launch_task()
        audio = np.zeros((800, 1), dtype=np.float32)
        record_callback(audio, len(audio), None, CallbackFlags())
        getattr(shortcut_handler, stop_action)()
        assert len(isolated_recording) == 1
        await asyncio.wrap_future(isolated_recording[0])

    asyncio.run(scenario())
    assert events == [("show", "starting"), terminal_overlay]


def test_stream_start_failure_still_drains_cancel_boundary(
    monkeypatch, isolated_recording
):
    received = []
    events = []

    def fail_stream():
        raise OSError("input disconnected")

    async def consume_cancel(*, job):
        assert job.cancelled
        for _ in range(2):
            received.append(type(await job.audio_events.get()))

    monkeypatch.setattr(recording_controller, "stream_start", fail_stream)
    monkeypatch.setattr(recording_controller, "send_audio", consume_cancel)
    monkeypatch.setattr(
        recording_controller,
        "emit_status_overlay",
        lambda action, state=None: events.append((action, state)),
    )

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        assert len(isolated_recording) == 1
        await asyncio.wrap_future(isolated_recording[0])

    asyncio.run(scenario())
    assert received == [RecordingStarted, RecordingCancelled]
    assert events == [("show", "starting"), ("hide", None)]
    assert not shortcut_handler.Cosmic.capture.active


def test_escape_during_media_scan_restores_audio_on_same_worker(
    monkeypatch, isolated_recording, media
):
    entered = threading.Event()
    release = threading.Event()
    media_calls = []
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)
    monkeypatch.setattr(shortcut_handler.Config, "pause_other_audio", True)
    monkeypatch.setattr(
        recording_controller, "emit_status_overlay", lambda *_args: None
    )
    monkeypatch.setattr(
        media,
        "mute",
        lambda: media_calls.append(("mute", threading.get_ident())),
    )
    monkeypatch.setattr(
        media,
        "unmute",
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

    async def consume_cancel(*, job):
        while not isinstance(await job.audio_events.get(), RecordingCancelled):
            pass

    monkeypatch.setattr(recording_media, "audio_playering_app_name", scan)
    monkeypatch.setattr(recording_controller, "send_audio", consume_cancel)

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
        assert len(isolated_recording) == 1
        await asyncio.wrap_future(isolated_recording[0])

    asyncio.run(scenario())
    assert [name for name, _thread in media_calls] == [
        "mute",
        "play/pause",
        "unmute",
        "play/pause",
    ]
    assert len({thread for _name, thread in media_calls}) == 1
    assert media_calls[0][1] != threading.get_ident()
    assert not shortcut_handler.Cosmic.capture.active
    assert not media.paused


def test_capture_claim_precedes_stream_start_and_survives_fast_finish(
    monkeypatch, isolated_recording
):

    captured = []
    pending = []

    def start():
        job = service.Cosmic.dictation.current
        assert job is not None
        assert job.task_id == service.Cosmic.capture.recording_id
        assert job.mode is RecordingMode.TRANSLATE
        captured.append(job)
        return True

    def submit(coroutine, _loop, **_kwargs):
        pending.append(coroutine)
        return Future()

    async def consume(*, job):
        assert job is captured[0] and job.mode is RecordingMode.TRANSLATE
        assert service.Cosmic.capture.recording_id is None
        for kind in (RecordingStarted, RecordingFinished):
            item = await job.audio_events.get()
            assert isinstance(item, kind)
            assert item.recording_id == job.task_id

    monkeypatch.setattr(recording_controller, "stream_start", start)
    monkeypatch.setattr(recording_controller, "send_audio", consume)
    monkeypatch.setattr(recording_controller, "submit_coroutine_threadsafe", submit)

    async def scenario():
        service.Cosmic.loop = asyncio.get_running_loop()
        shortcut_handler.launch_task(RecordingMode.TRANSLATE)
        shortcut_handler.finish_task()
        await asyncio.wait_for(pending[0], timeout=1)

    asyncio.run(scenario())


def test_submission_rejected_releases_capture(monkeypatch, isolated_recording, media):

    def reject(coroutine, _loop, **_kwargs):
        coroutine.close()
        return None

    monkeypatch.setattr(recording_controller, "submit_coroutine_threadsafe", reject)
    monkeypatch.setattr(media, "mute", pytest.fail)
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)

    async def scenario():
        service.Cosmic.loop = asyncio.get_running_loop()
        shortcut_handler.launch_task()
        assert not service.Cosmic.capture.active
        assert service.Cosmic.capture.recording_id is None
        assert not service.Cosmic.dictation.busy

    asyncio.run(scenario())


def test_pending_consumer_prevents_second_start(monkeypatch, isolated_recording):
    submitted = []

    def submit(coroutine, _loop, **_kwargs):
        coroutine.close()
        pending: Future[None] = Future()
        submitted.append(pending)
        return pending

    monkeypatch.setattr(recording_controller, "submit_coroutine_threadsafe", submit)
    monkeypatch.setattr(
        recording_controller, "emit_status_overlay", lambda *_args: None
    )

    def rapid_keys():
        shortcut_handler.launch_task()
        shortcut_handler.finish_task()
        shortcut_handler.launch_task()

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(rapid_keys)
        assert len(submitted) == 1
        assert not shortcut_handler.Cosmic.capture.active
        submitted[0].cancel()
        await shortcut_handler.run_recording_action(lambda: None)
        assert not service.Cosmic.dictation.busy

    asyncio.run(scenario())


def test_cancelled_submission_before_first_turn_releases_device_and_admission(
    monkeypatch, isolated_recording, media
):
    pending = []
    submitted = Future()
    actions = []

    def submit(coroutine, *_args, **_kwargs):
        pending.append(coroutine)
        return submitted

    monkeypatch.setattr(recording_controller, "submit_coroutine_threadsafe", submit)
    monkeypatch.setattr(recording_controller, "send_audio", pytest.fail)
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)
    monkeypatch.setattr(
        media, "mute", lambda: actions.append(("mute", threading.get_ident()))
    )
    monkeypatch.setattr(
        media, "unmute", lambda: actions.append(("restore", threading.get_ident()))
    )

    async def run():
        service.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        assert service.Cosmic.capture.active and service.Cosmic.dictation.busy
        assert submitted.cancel()
        await shortcut_handler.run_recording_action(lambda: None)
        assert not service.Cosmic.capture.active
        assert not service.Cosmic.dictation.busy
        # A cancellation of the concurrent future can race the loop's first turn.
        # Even if that turn still happens, it must not consume the next capture.
        replacement = service.Cosmic.dictation.claim(RecordingMode.TRANSLATE)
        assert replacement is not None
        await pending.pop()
        assert service.Cosmic.dictation.current is replacement

    try:
        asyncio.run(run())
    finally:
        for coroutine in pending:
            coroutine.close()
    assert [action for action, _ in actions] == ["mute", "restore"]
    assert len({tid for _, tid in actions}) == 1


def test_cancelled_submission_after_first_turn_keeps_slot_for_terminal_event(
    monkeypatch, isolated_recording
):
    entered = asyncio.Event()
    exited = asyncio.Event()

    async def sender(*, job):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            service.Cosmic.dictation.finish_sender(job)
            exited.set()

    monkeypatch.setattr(recording_controller, "send_audio", sender)

    async def run():
        service.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        await asyncio.wait_for(entered.wait(), timeout=2)
        job = service.Cosmic.dictation.current
        assert job is not None
        assert isolated_recording[0].cancel()
        await asyncio.wait_for(exited.wait(), timeout=2)
        await shortcut_handler.run_recording_action(lambda: None)
        assert not service.Cosmic.capture.active
        assert service.Cosmic.dictation.current is job
        service.Cosmic.dictation.finish_result(job)
        assert not service.Cosmic.dictation.busy

    asyncio.run(run())


def test_skipped_sender_after_fast_stop_hides_pending_overlay(
    monkeypatch, isolated_recording
):
    submitted = Future()
    overlays = []

    def submit(coroutine, *_args, **_kwargs):
        coroutine.close()
        return submitted

    monkeypatch.setattr(recording_controller, "submit_coroutine_threadsafe", submit)
    monkeypatch.setattr(
        recording_controller,
        "emit_status_overlay",
        lambda *args: overlays.append(args),
    )

    async def run():
        service.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        await shortcut_handler.run_recording_action(shortcut_handler.finish_task)
        assert submitted.cancel()
        await shortcut_handler.run_recording_action(lambda: None)
        assert not service.Cosmic.dictation.busy

    asyncio.run(run())
    assert overlays == [("show", "starting"), ("show", "transcribing"), ("hide",)]


def test_already_cancelled_submission_does_not_suspend_playback(
    monkeypatch, isolated_recording, media
):
    calls = []

    def submit(coroutine, *_args, **_kwargs):
        coroutine.close()
        submitted = Future()
        submitted.cancel()
        return submitted

    monkeypatch.setattr(recording_controller, "submit_coroutine_threadsafe", submit)
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)
    monkeypatch.setattr(media, "mute", lambda: calls.append("muted"))

    async def run():
        service.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        await shortcut_handler.run_recording_action(lambda: None)
        assert not service.Cosmic.dictation.busy
        assert not service.Cosmic.capture.active
        assert not calls

    asyncio.run(run())


def test_escape_signals_cancellation_while_finish_audio_cleanup_is_blocked(
    monkeypatch, isolated_recording, media
):
    entered = threading.Event()
    release = threading.Event()
    delivered = []
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)
    monkeypatch.setattr(media, "mute", lambda: None)
    monkeypatch.setattr(
        recording_controller, "emit_status_overlay", lambda *_args: None
    )

    def restore():
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(media, "unmute", restore)

    async def scenario():
        deliver = asyncio.Event()
        waiting_for_result = asyncio.Event()

        async def consumer(*, job):
            job.sender = asyncio.current_task()
            while not isinstance(await job.audio_events.get(), RecordingFinished):
                pass
            waiting_for_result.set()
            await deliver.wait()
            if not job.cancelled:
                delivered.append("should not reach foreground")

        monkeypatch.setattr(recording_controller, "send_audio", consumer)
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        finish = asyncio.create_task(
            shortcut_handler.run_recording_action(shortcut_handler.finish_task)
        )
        try:
            async with asyncio.timeout(2):
                await waiting_for_result.wait()
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            key = shortcut_handler.keyboard.KeyboardEvent("down", 1, "esc")
            assert shortcut_handler.escape_abort_handler(key) is False
            job = shortcut_handler.Cosmic.dictation.current
            assert job is not None and job.cancelled
            deliver.set()
            await asyncio.sleep(0)
            assert delivered == []
            assert not finish.done()
        finally:
            release.set()
        await finish
        await shortcut_handler.run_recording_action(lambda: None)
        assert len(isolated_recording) == 1
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wrap_future(isolated_recording[0])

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
        shortcut_handler.controller,
        "restore_abandoned",
        lambda _owner: cancelled.append(True),
    )

    async def scenario():
        session = shortcut_handler.Cosmic.dictation
        original = session.claim(RecordingMode.POLISH)
        assert original is not None
        blocked = asyncio.create_task(shortcut_handler.run_recording_action(block))
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            cleanup = shortcut_handler.request_abandon_current_task()
            assert original.cancelled
            session.abort_start(original)
            replacement = session.claim(RecordingMode.TRANSLATE)
            assert replacement is not None and not replacement.cancelled
        finally:
            release.set()
        await blocked
        await asyncio.wrap_future(cleanup)

    asyncio.run(scenario())
    assert cancelled == []


def test_sender_error_during_capture_restores_audio_without_escape(
    monkeypatch, isolated_recording, media
):
    from src.audio import collection
    from src.transcribe.events import TranscriptionFailureEvent

    effects = []
    overlays = []

    def record(action):
        return lambda: effects.append((action, threading.get_ident()))

    async def fail_open(*_args, **_kwargs):
        raise OSError("session unavailable")

    monkeypatch.setattr(collection, "open_recording_session", fail_open)
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)
    monkeypatch.setattr(
        shortcut_handler.Config,
        "only_enable_microphones_when_pressed_record_shortcut",
        True,
    )
    monkeypatch.setattr(media, "mute", record("mute"))
    monkeypatch.setattr(media, "unmute", record("restore"))
    monkeypatch.setattr(recording_controller, "stream_stop", record("stop"))
    monkeypatch.setattr(shortcut_handler.controller.status, "stop", record("idle"))
    monkeypatch.setattr(
        recording_controller,
        "emit_status_overlay",
        lambda action, state=None: overlays.append((action, state)),
    )
    monkeypatch.setattr(service.Cosmic, "queue_out", asyncio.Queue(), raising=False)

    async def scenario():
        service.Cosmic.loop = asyncio.get_running_loop()
        await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        await asyncio.wait_for(asyncio.wrap_future(isolated_recording[0]), timeout=2)
        event = service.Cosmic.queue_out.get_nowait()
        assert isinstance(event, TranscriptionFailureEvent)
        assert event.failure and event.failure.provider_code == "OSError"
        assert service.Cosmic.queue_out.empty()
        await shortcut_handler.run_recording_action(lambda: None)
        assert not service.Cosmic.capture.active
        assert service.Cosmic.capture.recording_id is None

    asyncio.run(scenario())
    assert overlays == [("show", "starting"), ("hide", None)]
    assert [action for action, _ in effects] == ["mute", "idle", "restore", "stop"]
    assert len({tid for _, tid in effects}) == 1
    assert effects[0][1] != threading.get_ident()


def test_early_sender_cleanup_does_not_stop_new_capture(
    monkeypatch, isolated_recording
):

    session = service.Cosmic.dictation
    deferred = []
    events = []
    monkeypatch.setattr(
        recording_controller,
        "emit_status_overlay",
        lambda action, state=None: events.append((action, state)),
    )

    async def fail_early(*, job):
        session.finish_sender(job)
        session.finish_result(job)

    monkeypatch.setattr(recording_controller, "send_audio", fail_early)
    monkeypatch.setattr(shortcut_handler, "queue_recording_action", deferred.append)
    monkeypatch.setattr(shortcut_handler, "cancel_task", pytest.fail)

    async def scenario():
        service.Cosmic.loop = asyncio.get_running_loop()
        shortcut_handler.launch_task()
        await asyncio.wrap_future(isolated_recording[0])
        assert len(deferred) == 1
        shortcut_handler.finish_task()
        assert events[-1] == ("hide", None)
        assert ("show", "transcribing") not in events
        replacement = session.claim(RecordingMode.TRANSLATE)
        assert replacement is not None
        service.Cosmic.capture.begin(replacement, 2.0, loop=asyncio.get_running_loop())
        deferred[0]()
        assert service.Cosmic.capture.recording_id == replacement.task_id
        assert service.Cosmic.capture.started_at == 2.0
        service.Cosmic.capture.cancel(replacement.task_id, 3.0)

    asyncio.run(scenario())


def test_sender_error_during_capture_still_allows_escape_cleanup(
    monkeypatch, isolated_recording, media
):

    session = service.Cosmic.dictation
    job = session.claim(RecordingMode.POLISH)
    assert job is not None
    restored = []
    monkeypatch.setattr(media, "unmute", lambda: restored.append(True))

    async def scenario():
        service.Cosmic.loop = asyncio.get_running_loop()
        service.Cosmic.capture.begin(job, 1.0, loop=asyncio.get_running_loop())
        shortcut_handler.controller.media = media
        session.finish_sender(job)
        session.finish_result(job)
        assert service.Cosmic.capture.active and not session.busy
        await asyncio.wrap_future(shortcut_handler.request_abandon_current_task())
        assert not service.Cosmic.capture.active
        assert service.Cosmic.capture.recording_id is None
        assert restored == [True]

    asyncio.run(scenario())


def test_escape_before_consumer_submit_cancels_same_recording(
    monkeypatch, isolated_recording, media
):
    entered = threading.Event()
    release = threading.Event()
    received = []
    media_calls = []
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)
    monkeypatch.setattr(shortcut_handler.Config, "pause_other_audio", True)
    monkeypatch.setattr(media, "mute", lambda: media_calls.append("mute"))
    monkeypatch.setattr(media, "pause", lambda: media_calls.append("pause"))
    monkeypatch.setattr(
        recording_controller, "emit_status_overlay", lambda *_args: None
    )

    def open_stream():
        entered.set()
        assert release.wait(5)
        return True

    async def consumer(*, job):
        while True:
            event = await job.audio_events.get()
            received.append(type(event))
            if isinstance(event, RecordingCancelled):
                return

    monkeypatch.setattr(recording_controller, "stream_start", open_stream)
    monkeypatch.setattr(recording_controller, "send_audio", consumer)

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        launch = asyncio.create_task(
            shortcut_handler.run_recording_action(shortcut_handler.launch_task)
        )
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            assert not isolated_recording
            key = shortcut_handler.keyboard.KeyboardEvent("down", 1, "esc")
            assert shortcut_handler.escape_abort_handler(key) is False
        finally:
            release.set()
        await launch
        await shortcut_handler.run_recording_action(lambda: None)
        assert len(isolated_recording) == 1
        await asyncio.wrap_future(isolated_recording[0])

    asyncio.run(scenario())
    assert received == [RecordingStarted, RecordingCancelled]
    assert not shortcut_handler.Cosmic.capture.active
    assert not media_calls


def test_stdin_abandon_is_read_during_slow_finish_cleanup(
    monkeypatch, isolated_recording, media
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
    monkeypatch.setattr(
        recording_controller, "emit_status_overlay", lambda *_args: None
    )
    job = shortcut_handler.Cosmic.dictation.claim(RecordingMode.POLISH)
    assert job is not None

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
    monkeypatch.setattr(media, "unmute", restore)

    async def scenario():
        shortcut_handler.Cosmic.loop = asyncio.get_running_loop()
        service.Cosmic.capture.begin(job, 1.0, loop=asyncio.get_running_loop())
        shortcut_handler.controller.media = media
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
            assert job.cancelled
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


def test_shutdown_restores_media_on_original_worker_during_capture(
    monkeypatch, isolated_recording, media
):
    from src.pipeline.shutdown import shutdown_dictation
    from tests.support.dictation import DictationHarness

    effects = []
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)
    monkeypatch.setattr(
        shortcut_handler.Config,
        "only_enable_microphones_when_pressed_record_shortcut",
        True,
    )

    def record(effect):
        return lambda: effects.append((effect, threading.get_ident()))

    monkeypatch.setattr(media, "mute", record("mute"))
    monkeypatch.setattr(media, "unmute", record("restore"))
    monkeypatch.setattr(recording_controller, "stream_stop", record("stop"))

    async def run():
        async with DictationHarness(monkeypatch) as h:
            service.Cosmic.loop = asyncio.get_running_loop()
            await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
            job = h.session.current
            assert job is not None and service.Cosmic.capture.active
            await asyncio.wait_for(shutdown_dictation(h.consumer), 2)
            assert not service.Cosmic.capture.active and not h.session.busy
            assert job.result_done and job.cancelled
            await shortcut_handler.run_recording_action(shortcut_handler.launch_task)
            assert not service.Cosmic.capture.active
            assert len(isolated_recording) == 1
            assert [name for name, _ in effects] == ["mute", "restore", "stop"]
            assert len({worker for _, worker in effects}) == 1
            assert effects[0][1] != threading.get_ident()

    asyncio.run(run())


def test_shutdown_timeout_leaves_worker_running_and_observes_late_error(monkeypatch):
    import gc

    pending = [Future()]
    entered = asyncio.Event()

    def enqueue(_action):
        entered.set()
        return pending[0]

    monkeypatch.setattr(
        shortcut_handler,
        "_record_shortcut_worker",
        SimpleNamespace(is_alive=lambda: True),
    )
    monkeypatch.setattr(shortcut_handler, "queue_recording_action", enqueue)

    async def run():
        errors = []
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _, context: errors.append(context))
        closing = asyncio.create_task(shortcut_handler.stop_recording())
        await asyncio.wait_for(entered.wait(), 1)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert not pending[0].cancelled()
        pending.pop().set_exception(OSError("late device failure"))
        del closing
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        gc.collect()
        assert not errors

    asyncio.run(run())


@pytest.mark.parametrize(
    ("start", "stop", "mode", "expected"),
    [
        ("f15", "f16", RecordingMode.POLISH, "polished"),
        ("f16", "f15", RecordingMode.TRANSLATE, "translated"),
    ],
)
def test_native_toggle_through_capture_to_delivery_preserves_original_mode(
    monkeypatch, isolated_recording, start, stop, mode, expected
):
    from src.pipeline.dictation import Phase
    from tests.support.dictation import DictationHarness

    monkeypatch.setenv("CAPSWRITER_GUI_PROTOCOL", "2")
    monkeypatch.setenv("CAPSWRITER_NATIVE_HOTKEY", "f15,f16")
    monkeypatch.setattr(shortcut_handler.Config, "speech_recognition_shortcut", "f15")
    monkeypatch.setattr(shortcut_handler.Config, "translation_shortcut_enabled", True)

    async def toggle(key):
        response = await service._dispatch_command(
            "toggle_recording", {"shortcut": key}
        )
        assert response == {"accepted": True, "queued": True}
        await shortcut_handler.run_recording_action(lambda: None)

    async def run():
        async with DictationHarness(monkeypatch) as h, asyncio.timeout(3):
            service.Cosmic.loop = asyncio.get_running_loop()
            monkeypatch.setattr(shortcut_handler.Config, "threshold", 0.0)
            await toggle(start)
            job = h.session.current
            assert job is not None and job.mode is mode
            audio = np.tile(np.array([0.125, 0.375], dtype=np.float32), (800, 1))
            await asyncio.to_thread(
                record_callback, audio, len(audio), None, CallbackFlags()
            )
            audio.fill(0)  # PortAudio can reuse its buffer immediately.
            await toggle(stop)
            assert len(isolated_recording) == 1
            await asyncio.wrap_future(isolated_recording[0])
            await h.queue.join()
            assert job.phase is Phase.DELIVERED and job.audio_events.empty()
            assert h.delivery.commits == [(job.task_id, expected)]
            assert h.stats == [expected] and h.archived == [job.task_id]
            h.stream.send_audio.assert_awaited_once()
            np.testing.assert_array_equal(
                h.stream.send_audio.await_args.args[0],
                np.full((800, 1), 0.25, dtype=np.float32),
            )

    asyncio.run(run())
