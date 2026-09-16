import asyncio
from unittest.mock import Mock

import numpy as np

from src.audio import send_audio
from src.infra.config import config as Config
from src.infra.cosmic import Cosmic


def test_gather_audio_returns_contiguous_buffer_without_final_copy(monkeypatch) -> None:
    first = np.full((800, 1), 0.25, dtype=np.float32)
    second = np.full((800, 1), 0.5, dtype=np.float32)
    queue = asyncio.Queue()
    queue.put_nowait({"type": "data", "time": 1.0, "data": first})
    queue.put_nowait({"type": "data", "time": 2.0, "data": second})
    queue.put_nowait({"type": "finish", "time": 3.0, "data": None})
    monkeypatch.setattr(Cosmic, "queue_in", queue, raising=False)
    monkeypatch.setattr(Config, "save_audio", False)

    result = asyncio.run(send_audio._gather_audio_once("task", Mock()))
    audio = result[0]

    np.testing.assert_array_equal(audio[:800], first)
    np.testing.assert_array_equal(audio[800:], second)
    assert audio.shape == (1600, 1)
    assert audio.flags["C_CONTIGUOUS"]
    assert audio.base is not None
