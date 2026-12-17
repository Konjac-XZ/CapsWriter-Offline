import asyncio
import threading
import time

import numpy as np
import sounddevice as sd

from src.audio import recording, stream
from src.infra.cosmic import Cosmic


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
        queue = asyncio.Queue()
        monkeypatch.setattr(Cosmic, "queue_in", queue, raising=False)
        monkeypatch.setattr(Cosmic, "loop", asyncio.get_running_loop())
        monkeypatch.setattr(Cosmic, "on", False)
        monkeypatch.setattr(Cosmic, "first_audio_seen", True)
        monkeypatch.setattr(recording, "_recording_id", None)
        monkeypatch.setattr(stream, "update_latest_level", lambda *_: None)
        recording.begin_recording(time.time(), task_id="capture")
        audio = np.full((800, 2), 0.25, dtype=np.float32).view(PausedAudio)
        callback = asyncio.create_task(
            asyncio.to_thread(
                stream.record_callback, audio, 800, None, sd.CallbackFlags()
            )
        )
        assert await asyncio.to_thread(entered.wait, 2)

        def stop():
            stopping.set()
            recording.end_recording("finish", time.time())

        stopped = asyncio.create_task(asyncio.to_thread(stop))
        assert await asyncio.to_thread(stopping.wait, 2)
        assert not stopped.done()
        release.set()
        await asyncio.wait_for(asyncio.gather(callback, stopped), timeout=3)
        await asyncio.sleep(0)
        items = [queue.get_nowait() for _ in range(3)]
        assert [item["type"] for item in items] == ["begin", "data", "finish"]
        assert {item["recording_id"] for item in items} == {"capture"}
        np.testing.assert_array_equal(items[1]["data"], np.full((800, 1), 0.25))
        stream.record_callback(audio, 800, None, sd.CallbackFlags())
        assert queue.empty()
        assert Cosmic.on is False

    try:
        asyncio.run(scenario())
    finally:
        release.set()
