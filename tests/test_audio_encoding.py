import asyncio
import io
import shutil
import subprocess
import wave
from unittest.mock import AsyncMock

import numpy as np
import pytest

from src.transcribe.openai import openai_transcribe_audio as encoding
from src.audio import pcm_store
from src.audio.pcm import resample_audio


def test_encoder_cancellation_kills_and_reaps_process(monkeypatch):
    async def scenario():
        started = asyncio.Event()
        killed = asyncio.Event()

        class FakeEncoder:
            returncode = None
            reaped = False

            async def communicate(self, *, input):
                started.set()
                await killed.wait()
                return b"", b""

            def kill(self):
                self.returncode = -9
                killed.set()

            async def wait(self):
                self.reaped = True
                return self.returncode

        process = FakeEncoder()
        monkeypatch.setattr(
            encoding.asp, "create_subprocess_exec", AsyncMock(return_value=process)
        )
        task = asyncio.create_task(encoding._run_encoder(["encoder"], b"audio"))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert process.returncode == -9
        assert process.reaped

    asyncio.run(scenario())


@pytest.mark.parametrize("target_rate", [16000, 24000, 44100])
def test_python_preprocessing_uses_filtered_resampling(monkeypatch, target_rate):
    monkeypatch.setattr(encoding, "_ffmpeg_processing_enabled", lambda: False)
    monkeypatch.setattr(encoding, "_get_target_sample_rate", lambda: target_rate)
    samples = np.arange(48000, dtype=np.float64)
    audio = (
        (0.25 * np.sin(samples * 2 * np.pi * 500 / 48000))
        .astype(np.float32)
        .reshape(-1, 1)
    )
    processed, actual_rate = encoding.preprocess_audio(audio)
    assert actual_rate == target_rate
    assert len(processed) == target_rate


@pytest.mark.parametrize("target_rate", [16000, 24000])
def test_python_downsample_then_mp3_preserves_duration_and_pitch(
    monkeypatch, target_rate
):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("Real MP3 round-trip requires FFmpeg")
    monkeypatch.setattr(encoding, "_ffmpeg_processing_enabled", lambda: False)
    monkeypatch.setattr(encoding, "_get_target_sample_rate", lambda: target_rate)
    monkeypatch.setattr(encoding, "_use_mp3_upload", lambda: True)
    samples = np.arange(48000 * 3, dtype=np.float64)
    audio = (
        (0.25 * np.sin(samples * 2 * np.pi * 500 / 48000))
        .astype(np.float32)
        .reshape(-1, 1)
    )
    processed, actual_rate = encoding.preprocess_audio(audio)
    buffer, mime, *_ = asyncio.run(encoding.make_audio_payload(processed, actual_rate))
    assert mime == "audio/mpeg"
    result = subprocess.run(
        [ffmpeg, "-v", "error", "-i", "pipe:0", "-f", "f32le", "pipe:1"],
        input=buffer.getvalue(),
        capture_output=True,
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    decoded = np.frombuffer(result.stdout, dtype=np.float32)
    assert len(decoded) / target_rate == pytest.approx(3.0, abs=0.15)
    middle = decoded[target_rate : target_rate * 2]
    peak_hz = np.argmax(np.abs(np.fft.rfft(middle)))
    assert peak_hz == pytest.approx(500, abs=1)


@pytest.mark.parametrize("target", [16000, 24000, 44100, 48000])
@pytest.mark.parametrize("mono", [True, False])
def test_python_resampling_with_spilled_output_matches_whole_input(
    monkeypatch, target, mono
):
    monkeypatch.setattr(encoding, "_ffmpeg_path", lambda: None)
    monkeypatch.setattr(encoding, "_force_mono", lambda: mono)
    monkeypatch.setattr(encoding, "_get_target_sample_rate", lambda: target)
    monkeypatch.setattr(pcm_store, "_MEMORY_LIMIT", 4096)
    audio = np.random.default_rng(7).uniform(-1, 1, (131073, 2)).astype(np.float32)
    audio.flags.writeable = False
    source = audio.mean(axis=1, keepdims=True) if mono else audio
    expected = resample_audio(source, 48000, target)
    output, rate = encoding.preprocess_audio(audio)
    assert rate == target
    assert output.shape == expected.shape
    np.testing.assert_array_equal(output, expected)
    if target == 48000 and not mono:
        assert output is audio
    else:
        assert not output.flags.writeable


def test_python_wav_fallback_reports_actual_sample_rate(monkeypatch):
    monkeypatch.setattr(encoding, "_ffmpeg_path", lambda: None)
    audio = np.zeros((16000, 1), dtype=np.float32)
    buffer, mime, _, rate, channels = asyncio.run(
        encoding.make_audio_payload(audio, 16000)
    )
    assert (mime, rate, channels) == ("audio/wav", 16000, 1)
    with wave.open(io.BytesIO(buffer.getvalue()), "rb") as wav:
        assert wav.getframerate() == 16000
        assert wav.getnframes() == 16000
