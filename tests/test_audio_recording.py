import asyncio
import threading
import time

import numpy as np
import pytest
import sounddevice as sd

from src.audio import stream
from src.audio.events import (
    AudioChunk,
    RecordingCancelled,
    RecordingFinished,
    RecordingStarted,
)
from src.audio.recording import AudioCapture
from src.infra.cosmic import Cosmic
from src.pipeline.dictation import DictationTask
from src.transcribe.events import RecordingMode


def test_stop_waits_for_accepted_callback_and_preserves_queue_order(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    stopping = threading.Event()

    class PausedAudio(np.ndarray):
        def mean(self, *args, **kwargs):
            entered.set()
            assert release.wait(2)
            return super().mean(*args, **kwargs)

    async def scenario():
        capture = Cosmic.capture
        job = DictationTask("capture", RecordingMode.POLISH)
        queue = job.audio_events
        monkeypatch.setattr(stream, "update_latest_level", lambda *_: None)
        capture.begin(job, time.time(), loop=asyncio.get_running_loop())
        audio = np.full((800, 2), 0.25, dtype=np.float32).view(PausedAudio)
        callback = asyncio.create_task(
            asyncio.to_thread(
                stream.record_callback, audio, 800, None, sd.CallbackFlags()
            )
        )
        assert await asyncio.to_thread(entered.wait, 2)

        def stop():
            stopping.set()
            capture.finish("capture", time.time())

        stopped = asyncio.create_task(asyncio.to_thread(stop))
        assert await asyncio.to_thread(stopping.wait, 2)
        assert not stopped.done()
        release.set()
        await asyncio.wait_for(asyncio.gather(callback, stopped), timeout=3)
        await asyncio.sleep(0)
        items = [queue.get_nowait() for _ in range(3)]
        assert list(map(type, items)) == [
            RecordingStarted,
            AudioChunk,
            RecordingFinished,
        ]
        assert {item.recording_id for item in items} == {"capture"}
        assert isinstance(items[1], AudioChunk)
        np.testing.assert_array_equal(items[1].data, np.full((800, 1), 0.25))
        stream.record_callback(audio, 800, None, sd.CallbackFlags())
        assert queue.empty()
        assert not capture.active

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_capture_owns_boundaries_and_first_frame_even_at_time_zero():
    async def run():
        capture = AudioCapture()
        loop = asyncio.get_running_loop()
        old = DictationTask("old", RecordingMode.POLISH)
        new = DictationTask("new", RecordingMode.TRANSLATE)
        ready = []
        data = np.zeros((800, 1), dtype=np.float32)
        capture.begin(
            old, 0.0, loop=loop, on_input_ready=lambda *args: ready.append(args)
        )
        assert capture.active and capture.started_at == 0
        with pytest.raises(RuntimeError):
            capture.begin(new, 0.1, loop=loop)
        capture.push(data[:0], 0.15)
        assert not capture.first_audio_seen
        capture.push(data, 0.2)
        assert capture.first_audio_seen
        assert capture.cancel("old", 0.3)
        assert not capture.active and capture.loop is None
        capture.begin(
            new, 0.4, loop=loop, on_input_ready=lambda *args: ready.append(args)
        )
        assert not capture.first_audio_seen
        assert not capture.finish("old", 0.5)
        assert not capture.cancel("old", 0.5)
        assert capture.recording_id == "new"
        capture.push(data, 0.6)
        capture.push(data, 0.7)
        await asyncio.sleep(0)
        assert ready == [("new", 0.6)]
        assert capture.finish("new", 0.8)
        assert not capture.finish("new", 0.9)
        assert not capture.active and capture.started_at is None
        capture.push(data, 1.0)
        await asyncio.sleep(0)
        items = [old.audio_events.get_nowait() for _ in range(3)]
        items.extend(new.audio_events.get_nowait() for _ in range(4))
        assert list(map(type, items)) == [
            RecordingStarted,
            AudioChunk,
            RecordingCancelled,
            RecordingStarted,
            AudioChunk,
            AudioChunk,
            RecordingFinished,
        ]
        assert [event.recording_id for event in items] == ["old"] * 3 + ["new"] * 4
        assert isinstance(items[1], AudioChunk) and items[1].data is data
        assert old.audio_events.empty() and new.audio_events.empty()

    asyncio.run(run())


def test_closed_loop_never_leaves_capture_active():
    capture = AudioCapture()
    loop = asyncio.new_event_loop()
    loop.close()
    job = DictationTask("id", RecordingMode.POLISH)
    with pytest.raises(RuntimeError):
        capture.begin(job, 0.0, loop=loop)
    assert not capture.active and job.audio_events.empty()


def test_queued_callbacks_cannot_reach_new_reader_after_sender_dies():
    async def run():
        loop = asyncio.get_running_loop()
        capture = AudioCapture()
        old = DictationTask("old", RecordingMode.POLISH)
        new = DictationTask("new", RecordingMode.TRANSLATE)
        data = np.ones((800, 1), dtype=np.float32)
        capture.begin(old, 1, loop=loop)
        capture.push(data, 1.5)
        # No reader drains these callbacks. A different job starts before the
        # event loop next gets a turn, with its own recording boundaries.
        old.request_cancel()
        capture.cancel(old.task_id, 2)
        capture.begin(new, 3, loop=loop)
        capture.finish(new.task_id, 4)
        await asyncio.sleep(0)
        assert not old.audio_events.empty()
        assert isinstance(new.audio_events.get_nowait(), RecordingStarted)
        assert isinstance(new.audio_events.get_nowait(), RecordingFinished)
        assert new.audio_events.empty()

    asyncio.run(run())
