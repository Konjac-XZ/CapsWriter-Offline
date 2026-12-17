import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.transcribe.events import RecordingMode
from src.pipeline.dictation import DictationTask
from src.audio import send_audio
from src.audio.events import (
    AudioChunk,
    RecordingStarted,
    RecordingFinished,
    RecordingCancelled,
    RecordingOptions,
)
from src.infra.config import config as Config
from src.infra.cosmic import Cosmic


@pytest.fixture(autouse=True)
def isolated_session(monkeypatch):
    monkeypatch.setattr(
        send_audio, "_open_recording_session", AsyncMock(return_value=(None, None))
    )


def machine(task_id="task"):
    return send_audio.TranscriptionTaskMachine(
        DictationTask(task_id, RecordingMode.POLISH), asyncio.Queue()
    )


def recording_queue() -> asyncio.Queue:
    queue = Cosmic.capture.events
    queue.put_nowait(
        RecordingStarted("task", 0.0, RecordingOptions(trim_long_pauses=False))
    )
    return queue


def test_gather_audio_returns_contiguous_buffer_without_final_copy(monkeypatch) -> None:
    first = np.full((800, 1), 0.25, dtype=np.float32)
    second = np.full((800, 1), 0.5, dtype=np.float32)
    queue = recording_queue()
    queue.put_nowait(AudioChunk("task", 1.0, first))
    queue.put_nowait(AudioChunk("task", 2.0, second))
    queue.put_nowait(RecordingFinished("task", 3.0))
    monkeypatch.setattr(Config, "save_audio", False)

    result = asyncio.run(send_audio._gather_audio_once(machine()))
    audio = result.audio

    np.testing.assert_array_equal(audio[:800], first)
    np.testing.assert_array_equal(audio[800:], second)
    assert audio.shape == (1600, 1)
    assert audio.flags["C_CONTIGUOUS"]
    assert audio.base is not None


@pytest.mark.parametrize("save_audio", [False, True])
@pytest.mark.parametrize("flush_time", [0.3, 0.31])
def test_initial_buffer_flush_preserves_current_block(
    monkeypatch, save_audio: bool, flush_time: float
) -> None:
    expected = (np.arange(3200, dtype=np.float32) / 4000).reshape(-1, 1)
    queue = recording_queue()
    for index, timestamp in enumerate([0.1, 0.2, flush_time, 0.4]):
        queue.put_nowait(
            AudioChunk("task", timestamp, expected[index * 800 : (index + 1) * 800])
        )
    queue.put_nowait(RecordingFinished("task", 0.5))
    monkeypatch.setattr(Config, "threshold", 0.3)
    monkeypatch.setattr(Config, "save_audio", save_audio)
    saved_file = Mock()
    create_file = Mock(return_value=("recording.wav", saved_file))
    write_file = Mock()
    finish_file = Mock()
    monkeypatch.setattr(send_audio, "create_file", create_file)
    monkeypatch.setattr(send_audio, "write_file", write_file)
    monkeypatch.setattr(send_audio, "finish_file", finish_file)

    owner = machine()
    result = asyncio.run(send_audio._gather_audio_once(owner))

    assert owner.job.saved_audio_path == (Path("recording.wav") if save_audio else None)
    assert result.started_at == 0.0
    assert result.stopped_at == 0.5
    np.testing.assert_array_equal(result.audio, expected)
    assert result.duration == pytest.approx(len(expected) / 48000)
    if save_audio:
        saved_audio = np.concatenate(
            [call.args[1] for call in write_file.call_args_list]
        )
        np.testing.assert_array_equal(saved_audio, expected)
        create_file.assert_called_once_with(1, 0.0)
        finish_file.assert_called_once_with(saved_file)
    else:
        create_file.assert_not_called()
        write_file.assert_not_called()
        finish_file.assert_not_called()


@pytest.mark.parametrize(
    "finish_time,accepted", [(0.299, False), (0.3, True), (0.31, True)]
)
def test_finish_resolves_threshold_without_a_flushing_callback(
    monkeypatch, finish_time, accepted
):
    queue = recording_queue()
    expected = np.arange(2400, dtype=np.float32).reshape(-1, 1) / 2400
    for index, timestamp in enumerate([0.1, 0.2, 0.299]):
        queue.put_nowait(
            AudioChunk("task", timestamp, expected[index * 800 : (index + 1) * 800])
        )
    queue.put_nowait(RecordingFinished("task", finish_time))
    monkeypatch.setattr(Config, "threshold", 0.3)
    monkeypatch.setattr(Config, "save_audio", False)
    result = asyncio.run(send_audio._gather_audio_once(machine()))
    if accepted:
        np.testing.assert_array_equal(result.audio, expected)
        assert result.duration == pytest.approx(2400 / 48000)
        assert not result.cancelled
    else:
        assert result.audio.size == 0
        assert result.cancelled


def test_stale_audio_is_rejected_before_begin_and_during_next_recording(monkeypatch):
    expected = np.full((800, 1), 0.25, dtype=np.float32)
    stale = np.full((800, 1), 0.75, dtype=np.float32)
    queue = Cosmic.capture.events
    queue.put_nowait(AudioChunk("old", 0.5, stale))
    queue.put_nowait(
        RecordingStarted("old", 0.6, RecordingOptions(trim_long_pauses=False))
    )
    queue.put_nowait(RecordingCancelled("old", 0.7))
    queue.put_nowait(
        RecordingStarted("new", 1.0, RecordingOptions(trim_long_pauses=False))
    )
    queue.put_nowait(AudioChunk("old", 1.4, stale))
    queue.put_nowait(RecordingStarted("old", 1.45, RecordingOptions(False)))
    queue.put_nowait(RecordingFinished("old", 1.5))
    queue.put_nowait(AudioChunk("new", 1.4, expected))
    queue.put_nowait(RecordingFinished("new", 1.5))
    monkeypatch.setattr(Config, "save_audio", False)
    result = asyncio.run(send_audio._gather_audio_once(machine("new")))
    np.testing.assert_array_equal(result.audio, expected)


@pytest.mark.parametrize("terminal", ["cancel", "exception"])
def test_optional_writer_is_finalized_and_removed_on_abort(
    monkeypatch, tmp_path, terminal
):
    path = tmp_path / "partial.wav"
    path.write_bytes(b"partial")
    queue = recording_queue()
    queue.put_nowait(AudioChunk("task", 0.4, np.ones((800, 1), dtype=np.float32)))
    queue.put_nowait(RecordingCancelled("task", 0.5))
    monkeypatch.setattr(Config, "save_audio", True)
    saved_file = Mock()
    monkeypatch.setattr(
        send_audio, "create_file", Mock(return_value=(path, saved_file))
    )
    monkeypatch.setattr(
        send_audio,
        "write_file",
        Mock(side_effect=OSError("write failed") if terminal == "exception" else None),
    )
    finish = Mock()
    monkeypatch.setattr(send_audio, "finish_file", finish)
    owner = machine()
    if terminal == "exception":
        with pytest.raises(OSError, match="write failed"):
            asyncio.run(send_audio._gather_audio_once(owner))
    else:
        result = asyncio.run(send_audio._gather_audio_once(owner))
        assert result.cancelled
    finish.assert_called_once_with(saved_file)
    assert owner.job.saved_audio_path is None
    assert not path.exists()
