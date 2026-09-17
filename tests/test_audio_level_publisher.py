import asyncio
import contextlib

import numpy as np
import pytest

from src.audio import level_publisher
from src.infra.cosmic import Cosmic


def test_audio_level_publishes_latest_rms_with_highest_pending_peak(
    monkeypatch,
) -> None:
    events = []
    monkeypatch.setattr(
        level_publisher, "gui_event", lambda *a, **kw: events.append(kw)
    )
    monkeypatch.setattr(Cosmic, "on", 1.0)
    level_publisher._take_latest_level()

    async def run() -> None:
        publisher = asyncio.create_task(level_publisher.publish_overlay_levels())
        await asyncio.sleep(0)
        level_publisher.update_latest_level(np.array([[0.9]], dtype=np.float32))
        level_publisher.notify_level_available()
        level_publisher.update_latest_level(np.array([[0.2]], dtype=np.float32))
        level_publisher.notify_level_available()
        await asyncio.sleep(0.01)
        level_publisher.update_latest_level(np.array([[0.95]], dtype=np.float32))
        level_publisher.notify_level_available()
        Cosmic.on = False
        await asyncio.sleep(0.01)
        publisher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await publisher

    asyncio.run(run())

    assert events == [
        {
            "action": "level",
            "level": pytest.approx(41.021 / 55, abs=0.001),
            "peak_db": pytest.approx(-0.915, abs=0.001),
        }
    ]
    assert level_publisher._take_latest_level() is None
