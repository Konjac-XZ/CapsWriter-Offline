import asyncio
import io
import subprocess
import sys
import wave
from unittest.mock import Mock

import numpy as np
import pytest

from src.audio import create_file as creating
from src.audio import recording_copy
from src.audio.finish_file import finish_file
from src.audio.write_file import write_file


@pytest.mark.parametrize("compress", [False, True])
def test_create_file_leaves_only_the_actual_recording(monkeypatch, tmp_path, compress):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(creating.Config, "reduce_audio_files", compress)
    monkeypatch.setattr(
        creating.shutil, "which", lambda _: "ffmpeg" if compress else None
    )
    process = Mock(spec=subprocess.Popen)
    process.stdin = Mock()
    process.wait.return_value = 0
    monkeypatch.setattr(creating, "Popen", Mock(return_value=process))
    path, writer = creating.create_file(1, 0.0)
    assert path.suffix == (".mp3" if compress else ".wav")
    assert list(path.parent.iterdir()) == [path]
    finish_file(writer)


def test_wav_writer_clips_instead_of_wrapping():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(48000)
        write_file(writer, np.array([[1.01], [-1.01], [np.nan]], dtype=np.float32))
    with wave.open(io.BytesIO(buffer.getvalue()), "rb") as reader:
        np.testing.assert_array_equal(
            np.frombuffer(reader.readframes(3), dtype="<i2"), [32767, -32767, 0]
        )


def test_unbuffered_encoder_retries_short_writes():
    process = Mock(spec=subprocess.Popen)
    received = bytearray()

    def write_some(chunk):
        received.extend(chunk[:5])
        return len(chunk[:5])

    process.stdin = Mock()
    process.stdin.write.side_effect = write_some
    audio = np.arange(20, dtype=np.float32)
    write_file(process, audio)
    assert received == audio.tobytes()


def test_stalled_optional_encoder_is_reaped_and_partial_copy_removed(
    monkeypatch, tmp_path
):
    path = tmp_path / "stalled.mp3"
    path.touch()
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(8)"],
        stdin=subprocess.PIPE,
        bufsize=0,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    monkeypatch.setattr(recording_copy.Config, "save_audio", True)
    monkeypatch.setattr(recording_copy, "_WRITE_TIMEOUT", 0.2)
    monkeypatch.setattr(recording_copy, "create_file", lambda *_: (path, process))

    async def exercise():
        copy = recording_copy.RecordingCopy("test", 0)
        async with asyncio.timeout(4):
            await copy.write(np.ones((1024 * 1024, 1), dtype=np.float32))
            assert await copy.close() is None
            assert process.poll() is not None
            assert process.stdin is not None and process.stdin.closed
            assert not path.exists()

    try:
        asyncio.run(exercise())
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2)


def test_encoder_creation_failure_removes_its_temporary_file(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(creating.Config, "reduce_audio_files", True)
    monkeypatch.setattr(creating.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(
        creating, "Popen", Mock(side_effect=OSError("cannot start encoder"))
    )
    with pytest.raises(OSError, match="cannot start encoder"):
        creating.create_file(1, 0.0)
    assert list(tmp_path.rglob("*.mp3")) == []


def test_encoder_finish_waits_and_reports_failure():
    process = Mock(spec=subprocess.Popen)
    process.stdin = Mock()
    process.wait.return_value = 7
    with pytest.raises(RuntimeError, match="exit code 7"):
        finish_file(process)
    process.stdin.close.assert_called_once()
    process.wait.assert_called_once_with(timeout=30)


def test_encoder_finish_kills_and_reaps_after_timeout():
    process = Mock(spec=subprocess.Popen)
    process.stdin = Mock()
    process.wait.side_effect = [subprocess.TimeoutExpired("ffmpeg", 30), -9]
    with pytest.raises(RuntimeError, match="30 seconds"):
        finish_file(process)
    process.kill.assert_called_once()
    assert process.wait.call_count == 2
