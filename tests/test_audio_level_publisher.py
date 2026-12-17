import asyncio

import numpy as np
import pytest

from src.audio import level_publisher
from src.audio.recording import AudioCapture
from src.pipeline.dictation import DictationTask
from src.transcribe.events import RecordingMode


@pytest.fixture
def levels(monkeypatch):
    events = []
    monkeypatch.setattr(level_publisher.Config, "show_listening_overlay", True)
    monkeypatch.setattr(
        level_publisher, "gui_event", lambda *a, **kw: events.append(kw)
    )
    monkeypatch.setattr(level_publisher, "_latest_level", None)
    return events


def push_level(value: float, owner: str) -> None:
    level_publisher.update_latest_level(np.array([[value]], dtype=np.float32), owner)
    level_publisher.notify_level_available()


def test_audio_level_publishes_latest_rms_with_highest_pending_peak(levels) -> None:
    async def run() -> None:
        capture = AudioCapture()
        capture.begin(
            DictationTask("mic", RecordingMode.POLISH),
            1.0,
            loop=asyncio.get_running_loop(),
        )
        publisher = asyncio.create_task(level_publisher.publish_overlay_levels(capture))
        await asyncio.sleep(0)
        push_level(0.9, "mic")
        push_level(0.2, "mic")
        await asyncio.sleep(0)
        push_level(0.95, "mic")
        capture.finish("mic", 2.0)
        await asyncio.sleep(0)
        publisher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publisher

    asyncio.run(run())

    assert levels == [
        {
            "action": "level",
            "level": pytest.approx(41.021 / 55, abs=0.001),
            "peak_db": pytest.approx(-0.915, abs=0.001),
        }
    ]
    assert level_publisher._take_latest_level() is None


@pytest.mark.parametrize("new_data", [True, False])
def test_unpublished_peak_cannot_bleed_into_next_recording(levels, new_data):
    async def run():
        loop = asyncio.get_running_loop()
        capture = AudioCapture()
        capture.begin(DictationTask("old", RecordingMode.POLISH), 1.0, loop=loop)
        push_level(1.0, "old")
        capture.finish("old", 2.0)
        capture.begin(DictationTask("new", RecordingMode.POLISH), 3.0, loop=loop)
        if new_data:
            push_level(0.1, "new")
        publisher = asyncio.create_task(level_publisher.publish_overlay_levels(capture))
        await asyncio.sleep(0)
        publisher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publisher

    asyncio.run(run())
    expected = [pytest.approx(-20.0)] if new_data else []
    assert [event["peak_db"] for event in levels] == expected
