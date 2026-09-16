import asyncio
import contextlib

import numpy as np
import pytest

from src.audio import level_publisher
from src.infra.cosmic import Cosmic


def test_audio_level_wakes_publisher_with_latest_peak(monkeypatch) -> None:
    events = []
    monkeypatch.setattr(
        level_publisher, "gui_event", lambda *a, **kw: events.append(kw)
    )
    monkeypatch.setattr(Cosmic, "on", 1.0)

    async def run() -> None:
        publisher = asyncio.create_task(level_publisher.publish_overlay_levels())
        await asyncio.sleep(0)
        level_publisher.update_latest_level(np.array([[0.7]], dtype=np.float32))
        level_publisher.notify_level_available()
        level_publisher.update_latest_level(np.array([[0.8]], dtype=np.float32))
        level_publisher.notify_level_available()
        await asyncio.sleep(0.01)
        publisher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await publisher

    asyncio.run(run())

    latest = level_publisher._take_latest_level()
    assert latest is not None
    assert latest[1] == pytest.approx(-1.938, abs=0.001)
    assert events == [{"action": "level", "level": latest[0], "peak_db": latest[1]}]
