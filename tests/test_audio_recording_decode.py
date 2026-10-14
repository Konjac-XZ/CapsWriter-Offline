import hashlib
import shutil
import wave

import numpy as np
import pytest

from src.audio import create_file as creating
from src.audio.finish_file import finish_file
from src.audio.recording_decode import decode_recording
from src.audio.write_file import write_file


def test_wav_decoding_preserves_archive_and_resamples(monkeypatch, tmp_path):
    path = tmp_path / "original.wav"
    samples = np.array([[32767, -32767], [16384, 16384]], dtype="<i2")
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(2)
        writer.setsampwidth(2)
        writer.setframerate(48000)
        writer.writeframes(samples.tobytes())
    original = hashlib.sha256(path.read_bytes()).digest()
    monkeypatch.setattr(shutil, "which", lambda _: None)
    decoded = decode_recording(path)
    np.testing.assert_array_equal(decoded, np.array([[0.0], [0.5]], dtype=np.float32))
    assert hashlib.sha256(path.read_bytes()).digest() == original


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="FFmpeg is needed for an MP3 round trip"
)
def test_complete_saved_mp3_preserves_leading_silence(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(creating.Config, "reduce_audio_files", True)
    rate = 48000
    tone = (0.2 * np.sin(2 * np.pi * 440 * np.arange(rate) / rate)).astype(np.float32)
    audio = np.concatenate(
        (np.zeros(rate * 2, np.float32), tone, np.zeros(rate * 2, np.float32))
    ).reshape(-1, 1)
    path, writer = creating.create_file(1, 1.0)
    try:
        write_file(writer, audio)
    finally:
        finish_file(writer)
    original = hashlib.sha256(path.read_bytes()).digest()
    decoded = decode_recording(path)
    assert len(decoded) / rate == pytest.approx(5.0, abs=0.05)
    assert np.max(np.abs(decoded[:rate])) < 0.001
    assert np.max(np.abs(decoded[rate * 2 : rate * 3])) > 0.1
    assert hashlib.sha256(path.read_bytes()).digest() == original
