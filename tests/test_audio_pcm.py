import numpy as np
import pytest

from src.audio.pcm import StreamingPCM16, audio_to_pcm16, pcm16


@pytest.mark.parametrize("target_rate", [16000, 24000, 44100, 48000])
@pytest.mark.parametrize("block_size", [800, 997])
def test_chunked_conversion_matches_whole_signal(target_rate, block_size):
    samples = np.arange(48000, dtype=np.float32)
    audio = (0.25 * np.sin(samples * (2 * np.pi * 440 / 48000))).reshape(-1, 1)
    converter = StreamingPCM16(target_rate)
    chunked = (
        b"".join(
            converter.process(audio[i : i + block_size])
            for i in range(0, len(audio), block_size)
        )
        + converter.finish()
    )
    assert len(chunked) == target_rate * 2
    assert chunked == audio_to_pcm16(audio, target_rate)
    assert converter.finish() == b""
    with pytest.raises(RuntimeError, match="flushed"):
        converter.process(audio)


@pytest.mark.parametrize("target_rate,tone_hz", [(16000, 12000), (24000, 18000)])
def test_downsampling_rejects_content_above_target_nyquist(target_rate, tone_hz):
    samples = np.arange(48000, dtype=np.float64)
    audio = (0.5 * np.sin(samples * (2 * np.pi * tone_hz / 48000))).astype(np.float32)
    output = np.frombuffer(audio_to_pcm16(audio, target_rate), dtype="<i2") / 32767.0
    assert np.sqrt(np.mean(output[1000:-1000] ** 2)) < 0.001


def test_pcm_conversion_clips_overrange_and_preserves_input():
    audio = np.array([0.99, 1.01, -1.01, np.nan, np.inf, -np.inf], dtype=np.float32)
    original = audio.copy()
    output = np.frombuffer(pcm16(audio), dtype="<i2")
    np.testing.assert_array_equal(output, [32439, 32767, -32767, 0, 32767, -32767])
    np.testing.assert_equal(audio, original)
