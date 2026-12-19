"""Retry decoding and upload duration checks with local, synthetic media."""

import mmap
import shutil
import struct
import subprocess
import sys
import wave

import numpy as np
import pytest

from src.audio import pcm_store, recording_decode as decoding
from src.audio.pcm import mono_float32, resample_audio


def _mapped(samples):
    base = samples
    while isinstance(base, np.ndarray):
        base = base.base
    return isinstance(base, memoryview) and isinstance(base.obj, mmap.mmap)


@pytest.mark.parametrize("sentinel", [False, True])
def test_wav_duration_and_resampling_use_bounded_reads(tmp_path, monkeypatch, sentinel):
    path = tmp_path / "test.wav"
    stereo = np.random.default_rng(1).integers(-32768, 32768, (140001, 2), dtype="<i2")
    with wave.open(str(path), "wb") as writer:
        writer.setparams((2, 2, 44100, 0, "NONE", "not compressed"))
        writer.writeframes(stereo.tobytes())
    if sentinel:
        with path.open("r+b") as stream:
            for offset in (4, 40):
                stream.seek(offset)
                stream.write(struct.pack("<I", 0xFFFFFFFF))
    payload = path.read_bytes()
    reference = resample_audio(
        mono_float32(stereo.astype(np.float32) / 32768), 44100, 48000
    )
    original = wave.Wave_read.readframes
    reads = []

    def bounded(self, count):
        assert count <= 32768
        reads.append(count)
        return original(self, count)

    monkeypatch.setattr(wave.Wave_read, "readframes", bounded)
    monkeypatch.setattr(pcm_store, "_MEMORY_LIMIT", 512)
    assert (
        decoding.payload_duration_seconds(payload, "audio/wav") == len(stereo) / 44100
    )
    assert len(reads) > 1
    decoded = decoding.decode_recording(path)
    assert _mapped(decoded)
    np.testing.assert_array_equal(decoded, reference.reshape(-1, 1))
    assert path.read_bytes() == payload
    with pytest.raises(ValueError, match="Incomplete WAV frame"):
        decoding.payload_duration_seconds(payload[:-1], "audio/wav")


def test_stalled_decoder_does_not_block_writing_upload(monkeypatch):
    original = subprocess.run
    handles = []

    def stalled(command, **kwargs):
        assert "input" not in kwargs and "capture_output" not in kwargs
        handles.extend([kwargs["stdin"], kwargs["stdout"]])
        assert all(handle.fileno() >= 0 for handle in handles)
        return original([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)

    monkeypatch.setattr(decoding.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(decoding.subprocess, "run", stalled)
    monkeypatch.setattr(decoding, "_DECODE_TIMEOUT", 0.15)
    with pytest.raises(subprocess.TimeoutExpired):
        decoding.payload_duration_seconds(bytes(2 * 1024 * 1024), "audio/mpeg")
    assert len(handles) == 2 and all(handle.closed for handle in handles)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires local FFmpeg")
def test_ffmpeg_mp3_padding_and_nonseekable_wav(tmp_path):
    path = tmp_path / "tone.mp3"

    def ffmpeg(*args, stdin=subprocess.DEVNULL):
        return subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *args],
            stdin=stdin,
            stdout=subprocess.PIPE,
            check=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout

    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1.23:sample_rate=44100",
        str(path),
    )
    with path.open("rb") as source:
        piped = ffmpeg(
            "-i",
            "pipe:0",
            "-ac",
            "1",
            "-ar",
            "48000",
            "-f",
            "f32le",
            "pipe:1",
            stdin=source,
        )
    assert decoding.payload_duration_seconds(path.read_bytes(), "audio/mpeg") == len(
        piped
    ) / (4 * 48000)
    file_pcm = ffmpeg(
        "-i", str(path), "-ac", "1", "-ar", "48000", "-f", "f32le", "pipe:1"
    )
    decoded = decoding.decode_recording(path)
    assert _mapped(decoded)
    assert decoded.tobytes() == file_pcm
    wav = ffmpeg("-i", str(path), "-ac", "1", "-ar", "48000", "-f", "wav", "pipe:1")
    assert wav[4:8] == b"\xff" * 4
    assert decoding.payload_duration_seconds(wav, "audio/wav") == len(decoded) / 48000
    streamed = tmp_path / "stream.wav"
    streamed.write_bytes(wav)
    assert decoding.decode_recording(streamed).shape == decoded.shape
