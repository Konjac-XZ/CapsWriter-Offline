from unittest.mock import Mock

import numpy as np
import pytest

from src.audio import silence
from src.audio.pcm import mono_chunks, mono_float32, resample_audio
from src.audio.silence import DetectionStatus
from src.audio.silence_model import model_path


@pytest.mark.parametrize("rate", [16000, 32000, 44100, 48000])
def test_streaming_vad_preserves_samples_and_frame_boundaries(rate):
    audio = np.random.default_rng(42).standard_normal((223_791, 2), dtype=np.float32)
    audio[0, 0] = np.nan
    audio.flags.writeable = False
    expected = resample_audio(mono_float32(audio), rate, 16000)
    frames = np.stack(list(silence._vad_frames(mono_chunks(audio, rate, 16000))))
    assert frames.shape[1] == silence.FRAME_SAMPLES
    samples = frames.ravel()
    np.testing.assert_allclose(samples[: len(expected)], expected, atol=1e-6)
    assert not np.any(samples[len(expected) :])


def test_large_compaction_spills_only_retained_samples(monkeypatch):
    monkeypatch.setattr(silence, "_PCM_RAM_LIMIT", 64)
    data = np.arange(300000, dtype=np.float32).reshape(-1, 2)
    kept = ((5, 70006), (140000, 150000))
    result = silence._compact(data, kept)
    assert not result.flags.writeable
    np.testing.assert_array_equal(
        result, np.concatenate((data[5:70006], data[140000:]))
    )


def test_failed_trim_spool_falls_back_to_full_recording(monkeypatch):
    monkeypatch.setattr(silence, "_PCM_RAM_LIMIT", 64)
    monkeypatch.setattr(silence, "speech_probabilities", lambda _: [0.9])
    monkeypatch.setattr(
        silence, "speech_ranges", lambda *_: [(0, 16000), (64000, 96000)]
    )
    monkeypatch.setattr(
        silence.tempfile, "TemporaryFile", Mock(side_effect=OSError("disk full"))
    )
    data = np.ones(96000, dtype=np.float32)
    result = silence.prepare_audio(data, 16000, trim_enabled=True)
    assert result.audio is data
    assert result.status is DetectionStatus.UNAVAILABLE
    assert result.retained_ranges == ((0, len(data)),)


@pytest.mark.parametrize(
    "gap,expected",
    [
        (999, ((0, 2999),)),
        (1000, ((0, 1150), (1850, 3000))),
        (1001, ((0, 1150), (1851, 3001))),
    ],
)
def test_internal_pause_threshold(gap, expected):
    assert (
        silence.retained_ranges([(0, 1000), (1000 + gap, 2000 + gap)], 2000 + gap, 1000)
        == expected
    )


@pytest.mark.parametrize("edge", [999, 1000, 5000, 30000])
def test_leading_and_trailing_silence(edge):
    expected = ((edge - 150, edge + 1150),) if edge >= 1000 else ((0, edge * 2 + 1000),)
    assert (
        silence.retained_ranges([(edge, edge + 1000)], edge * 2 + 1000, 1000)
        == expected
    )


def test_short_gaps_and_overlapping_speech_are_merged_without_duplication():
    assert silence.retained_ranges(
        [(500, 1100), (1000, 1500), (1600, 1900), (3500, 4000)], 4500, 1000
    ) == ((0, 2050), (3350, 4500))


@pytest.mark.parametrize("sample_rate", [16000, 44100, 48000])
@pytest.mark.parametrize("channels", [1, 2])
def test_compaction_retains_exact_original_samples(monkeypatch, sample_rate, channels):
    audio = np.linspace(
        -0.8, 0.8, sample_rate * 6 * channels, dtype=np.float32
    ).reshape(-1, channels)
    original = audio.copy()
    monkeypatch.setattr(silence, "speech_probabilities", lambda _: [0.9])
    monkeypatch.setattr(
        silence, "speech_ranges", lambda *_: [(0, 16000), (64000, 96000)]
    )
    result = silence.prepare_audio(audio, sample_rate, trim_enabled=True)
    pad = sample_rate * 150 // 1000
    expected = np.concatenate(
        (audio[: sample_rate + pad], audio[sample_rate * 4 - pad :])
    )
    assert result.status is DetectionStatus.SPEECH
    assert result.submitted_duration_seconds == 3.3
    np.testing.assert_array_equal(result.audio, expected)
    np.testing.assert_array_equal(audio, original)


def test_disabling_trimming_still_detects_no_speech(monkeypatch):
    audio = np.zeros((16000, 1), dtype=np.float32)
    detector = Mock(return_value=[0.0] * 32)
    monkeypatch.setattr(silence, "speech_probabilities", detector)
    result = silence.prepare_audio(audio, 16000, trim_enabled=False)
    detector.assert_called_once()
    assert result.status is DetectionStatus.NO_SPEECH
    assert result.audio is audio
    assert not result.changed


def test_detector_failure_preserves_original_buffer(monkeypatch):
    audio = np.array([[np.nan], [np.inf], [-np.inf]], dtype=np.float32)
    original = audio.copy()
    monkeypatch.setattr(
        silence, "speech_probabilities", Mock(side_effect=RuntimeError("offline"))
    )
    result = silence.prepare_audio(audio, 48000, trim_enabled=True)
    assert result.status is DetectionStatus.UNAVAILABLE
    assert result.audio is audio
    assert result.error == "RuntimeError: offline"
    np.testing.assert_array_equal(audio, original)


def test_hysteresis_retains_short_speech_and_unfinished_tail():
    assert silence.speech_ranges([0.9] + [0.0] * 8, 512 * 9) == [(0, 512)]
    assert silence.speech_ranges([0.0, 0.9, 0.4, 0.0], 1600) == [(512, 1600)]
    assert silence.speech_ranges([0.0] * 9, 512 * 9) == []


def test_onnx_adapter_pads_last_frame_and_resets_state(monkeypatch):
    inputs = []

    def run(_outputs, feed):
        inputs.append({key: value.copy() for key, value in feed.items()})
        return np.array([[0.9]], dtype=np.float32), np.ones(
            (2, 1, 128), dtype=np.float32
        )

    monkeypatch.setattr(silence, "_get_session", lambda: Mock(run=run))
    assert len(silence.speech_probabilities(np.ones(600, dtype=np.float32))) == 2
    silence.speech_probabilities(np.ones(100, dtype=np.float32))
    assert inputs[0]["input"].shape == (1, 576)
    assert not np.any(inputs[0]["state"])
    assert np.all(inputs[1]["state"] == 1)
    assert np.all(inputs[1]["input"][0, :64] == 1)
    assert np.all(inputs[1]["input"][0, 64 + 88 :] == 0)
    assert not np.any(inputs[2]["state"])
    assert not np.any(inputs[2]["input"][0, :64])


def test_corrupt_model_fails_open(monkeypatch, tmp_path):
    path = tmp_path / "corrupt.onnx"
    path.write_bytes(b"not a model")
    monkeypatch.setattr(silence, "model_path", lambda: path)
    result = silence.prepare_audio(
        np.zeros(16000, dtype=np.float32), 16000, trim_enabled=True
    )
    assert result.status is DetectionStatus.UNAVAILABLE
    assert result.error is not None
    assert "model size mismatch" in result.error


@pytest.mark.skipif(
    not model_path().is_file(),
    reason="Provision the local model for ONNX smoke testing",
)
def test_cached_model_detects_silence_without_network(monkeypatch):
    import urllib.request

    monkeypatch.setattr(
        urllib.request, "urlopen", Mock(side_effect=AssertionError("no network"))
    )
    result = silence.prepare_audio(
        np.zeros(16000, dtype=np.float32), 16000, trim_enabled=True
    )
    assert result.status is DetectionStatus.NO_SPEECH
    assert result.error is None
