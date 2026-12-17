import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.audio import collection, recording_copy
from src.audio.events import (
    AudioChunk,
    RecordingCancelled,
    RecordingFinished,
    RecordingOptions,
    RecordingStarted,
)
from src.infra.config import config as Config
from src.pipeline.dictation import DictationTask
from src.pipeline.transcription_state import TranscriptionTaskMachine
from src.transcribe.events import RecordingMode


@pytest.fixture(autouse=True)
def isolated_session(monkeypatch):
    monkeypatch.setattr(
        collection, "open_recording_session", AsyncMock(return_value=(None, None))
    )


def machine(task_id="task"):
    return TranscriptionTaskMachine(
        DictationTask(task_id, RecordingMode.POLISH), asyncio.Queue()
    )


def recording_queue():
    owner = machine()
    queue = owner.job.audio_events
    queue.put_nowait(
        RecordingStarted("task", 0.0, RecordingOptions(trim_long_pauses=False))
    )
    return owner, queue


def test_gather_audio_returns_contiguous_buffer_without_final_copy(monkeypatch) -> None:
    first = np.full((800, 1), 0.25, dtype=np.float32)
    second = np.full((800, 1), 0.5, dtype=np.float32)
    owner, queue = recording_queue()
    queue.put_nowait(AudioChunk("task", 1.0, first))
    queue.put_nowait(AudioChunk("task", 2.0, second))
    queue.put_nowait(RecordingFinished("task", 3.0))
    monkeypatch.setattr(Config, "save_audio", False)

    result = asyncio.run(collection.gather_audio_once(owner))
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
    owner, queue = recording_queue()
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
    monkeypatch.setattr(recording_copy, "create_file", create_file)
    monkeypatch.setattr(recording_copy, "write_file", write_file)
    monkeypatch.setattr(recording_copy, "finish_file", finish_file)

    result = asyncio.run(collection.gather_audio_once(owner))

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
    owner, queue = recording_queue()
    expected = np.arange(2400, dtype=np.float32).reshape(-1, 1) / 2400
    for index, timestamp in enumerate([0.1, 0.2, 0.299]):
        queue.put_nowait(
            AudioChunk("task", timestamp, expected[index * 800 : (index + 1) * 800])
        )
    queue.put_nowait(RecordingFinished("task", finish_time))
    monkeypatch.setattr(Config, "threshold", 0.3)
    monkeypatch.setattr(Config, "save_audio", False)
    result = asyncio.run(collection.gather_audio_once(owner))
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
    owner = machine("new")
    queue = owner.job.audio_events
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
    result = asyncio.run(collection.gather_audio_once(owner))
    np.testing.assert_array_equal(result.audio, expected)


@pytest.mark.parametrize("terminal", ["cancel", "exception"])
def test_optional_writer_is_finalized_and_removed_on_abort(
    monkeypatch, tmp_path, terminal
):
    path = tmp_path / "partial.wav"
    path.write_bytes(b"partial")
    owner, queue = recording_queue()
    queue.put_nowait(AudioChunk("task", 0.4, np.ones((800, 1), dtype=np.float32)))
    queue.put_nowait(RecordingCancelled("task", 0.5))
    monkeypatch.setattr(Config, "save_audio", True)
    saved_file = Mock()
    monkeypatch.setattr(
        recording_copy, "create_file", Mock(return_value=(path, saved_file))
    )
    monkeypatch.setattr(
        recording_copy,
        "write_file",
        Mock(side_effect=OSError("write failed") if terminal == "exception" else None),
    )
    finish = Mock()
    monkeypatch.setattr(recording_copy, "finish_file", finish)
    result = asyncio.run(collection.gather_audio_once(owner))
    assert result.cancelled
    finish.assert_called_once_with(saved_file)
    assert owner.job.saved_audio_path is None
    assert not path.exists()


def test_cancelled_before_begin_discards_backlog_without_starting_provider(monkeypatch):
    owner, queue = recording_queue()
    queue.put_nowait(AudioChunk("task", 0.8, np.zeros((800, 1), dtype=np.float32)))
    queue.put_nowait(RecordingCancelled("task", 0.9))
    session = AsyncMock()
    opened = AsyncMock(return_value=(None, session))
    monkeypatch.setattr(collection, "open_recording_session", opened)
    monkeypatch.setattr(Config, "save_audio", False)
    owner.job.request_cancel()
    capture = asyncio.run(collection.gather_audio_once(owner))
    assert capture.cancelled
    assert queue.empty()
    opened.assert_not_awaited()
    session.send_audio.assert_not_awaited()


def test_cancel_in_provider_send_skips_pending_audio(monkeypatch):
    owner, queue = recording_queue()
    for index in range(3):
        queue.put_nowait(
            AudioChunk("task", 1 + index, np.ones((8, 1), dtype=np.float32))
        )
    queue.put_nowait(RecordingFinished("task", 4))
    session = AsyncMock()
    session.send_audio.side_effect = lambda _: owner.job.request_cancel()
    monkeypatch.setattr(
        collection, "open_recording_session", AsyncMock(return_value=(None, session))
    )
    monkeypatch.setattr(Config, "save_audio", False)
    result = asyncio.run(collection.gather_audio_once(owner))
    assert result.cancelled and result.streaming_session is None
    session.send_audio.assert_awaited_once()
    session.cancel.assert_awaited_once()
    assert queue.empty()


def test_short_input_remains_cancelled_if_stream_cleanup_fails(monkeypatch):
    owner, queue = recording_queue()
    queue.put_nowait(RecordingFinished("task", 0.02))
    session = AsyncMock()
    session.cancel.side_effect = OSError("already disconnected")
    monkeypatch.setattr(Config, "threshold", 0.5)
    monkeypatch.setattr(
        collection, "open_recording_session", AsyncMock(return_value=(None, session))
    )
    result = asyncio.run(collection.gather_audio_once(owner))
    assert result.cancelled and result.audio.size == 0
    session.cancel.assert_awaited_once()


@pytest.mark.parametrize("fail_close", [True, False])
def test_stream_not_handed_off_until_optional_file_closed(
    monkeypatch, tmp_path, fail_close
):
    import threading

    owner, queue = recording_queue()
    queue.put_nowait(AudioChunk("task", 0.8, np.ones((8, 1), dtype=np.float32)))
    queue.put_nowait(RecordingFinished("task", 1.0))
    path = tmp_path / "optional.wav"
    path.write_bytes(b"partial")
    entered, release = threading.Event(), threading.Event()
    session = AsyncMock()
    monkeypatch.setattr(Config, "save_audio", True)
    monkeypatch.setattr(
        collection, "open_recording_session", AsyncMock(return_value=(None, session))
    )
    monkeypatch.setattr(
        recording_copy, "create_file", Mock(return_value=(path, Mock()))
    )
    monkeypatch.setattr(recording_copy, "write_file", Mock())

    def close(_file):
        entered.set()
        assert release.wait(3)
        if fail_close:
            raise OSError("disk full")

    monkeypatch.setattr(recording_copy, "finish_file", close)

    async def run():
        reader = asyncio.create_task(collection.gather_audio_once(owner))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            if not fail_close:
                for _ in range(2):
                    reader.cancel()
                    await asyncio.sleep(0)
                assert not reader.done()
                assert path.exists()
        finally:
            release.set()
        if fail_close:
            assert (await reader).streaming_session is session
            session.cancel.assert_not_awaited()
        else:
            with pytest.raises(asyncio.CancelledError):
                await reader
            session.cancel.assert_awaited_once()

    asyncio.run(run())
    assert owner.job.saved_audio_path is None and not path.exists()


def test_zero_frame_callback_does_not_drop_real_audio(monkeypatch):
    monkeypatch.setattr(Config, "save_audio", False)
    owner, queue = recording_queue()
    expected = np.ones((8, 1), dtype=np.float32)
    queue.put_nowait(AudioChunk("task", 0.9, np.empty((0, 1), dtype=np.float32)))
    queue.put_nowait(AudioChunk("task", 1.0, expected))
    queue.put_nowait(RecordingFinished("task", 1.1))
    result = asyncio.run(collection.gather_audio_once(owner))
    np.testing.assert_array_equal(result.audio, expected)


def test_flush_time_does_not_change_when_the_finish_boundary_was_read(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(Config, "save_audio", False)
    monkeypatch.setattr(Config, "threshold", 0.3)
    owner, queue = recording_queue()
    queue.put_nowait(AudioChunk("task", 0.29, np.ones((8, 1), dtype=np.float32)))
    queue.put_nowait(RecordingFinished("task", 0.31))
    clock = SimpleNamespace(time=lambda: 0.32)
    monkeypatch.setattr(collection, "time", clock)
    stream = AsyncMock()
    stream.send_audio.side_effect = lambda _: setattr(clock, "time", lambda: 55)
    monkeypatch.setattr(
        collection, "open_recording_session", AsyncMock(return_value=(None, stream))
    )
    result = asyncio.run(collection.gather_audio_once(owner))
    assert result.finish_received_at == 0.32


@pytest.mark.parametrize("stage", ["open", "write", "close"])
def test_optional_recording_failure_never_loses_main_audio_or_live_stream(
    monkeypatch, tmp_path, stage, caplog
):
    owner, queue = recording_queue()
    data = np.ones((800, 1), dtype=np.float32)
    for t in (0.8, 0.9):
        queue.put_nowait(AudioChunk("task", t, data))
    queue.put_nowait(RecordingFinished("task", 1.1))
    monkeypatch.setattr(Config, "save_audio", True)
    stream = AsyncMock()
    monkeypatch.setattr(
        collection, "open_recording_session", AsyncMock(return_value=(None, stream))
    )
    path = tmp_path / "partial.wav"

    def create(*_):
        if stage == "open":
            raise OSError("full")
        path.write_bytes(b"partial")
        return path, Mock()

    opened = Mock(side_effect=create)
    closed = Mock(side_effect=OSError("full") if stage == "close" else None)
    monkeypatch.setattr(recording_copy, "create_file", opened)
    monkeypatch.setattr(
        recording_copy,
        "write_file",
        Mock(side_effect=OSError("full") if stage == "write" else None),
    )
    monkeypatch.setattr(recording_copy, "finish_file", closed)
    result = asyncio.run(collection.gather_audio_once(owner))
    np.testing.assert_array_equal(result.audio, np.concatenate([data, data]))
    assert result.streaming_session is stream
    assert stream.send_audio.await_count == 2
    stream.cancel.assert_not_awaited()
    assert owner.job.saved_audio_path is None and not path.exists()
    assert opened.call_count == 1
    assert closed.call_count == int(stage != "open")
    assert "录音副本" in caplog.text
