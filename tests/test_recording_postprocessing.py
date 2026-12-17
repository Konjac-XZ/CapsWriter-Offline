import asyncio
import importlib
import io
import json
import shutil
import wave
from unittest.mock import Mock

import numpy as np
import pytest

from src.audio import silence
from src.audio import upload as audio_upload
from src.audio.events import RecordingOptions
from src.audio.recording_decode import payload_duration_seconds
from src.gui_api import service
from src.pipeline.dictation import DictationTask
from src.transcribe.events import RecordingMode

client_config = importlib.import_module("src.infra.config")


@pytest.mark.parametrize(
    "values",
    [
        {"auto_speed": 1.51},
        {"auto_speed": 1.03},
        {"auto_speed": float("nan")},
        {"auto_speed": True},
        {"long_pause_ms": 499},
        {"speech_pad_ms": 251},
        {"boundary_silence_ms": 31},
        {"long_pause_ms": 1000.5},
        {"unexpected": 1},
        {"trim_long_pauses": "false"},
    ],
)
def test_invalid_settings_do_not_change_disk_or_runtime(
    channels, monkeypatch, tmp_path, values
):
    path = tmp_path / "config.toml"
    original = b"[client]\ntrim_long_pauses = true\n"
    path.write_bytes(original)
    monkeypatch.setattr(client_config, "config_toml_path", path)
    before = client_config.postprocessing_snapshot()
    with pytest.raises(ValueError):
        asyncio.run(
            service._dispatch_command(channels, "set_recording_postprocessing", values)
        )
    assert path.read_bytes() == original
    assert client_config.postprocessing_snapshot() == before


def test_settings_persist_together_and_reload(channels, monkeypatch, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("# keep\n[client]\nthreshold = 0.3\n", encoding="utf-8")
    monkeypatch.setattr(client_config, "config_toml_path", path)
    for key in client_config.POSTPROCESSING_KEYS:
        monkeypatch.setattr(
            client_config.config, key, getattr(client_config.config, key)
        )
    expected = dict(
        trim_long_pauses=False,
        long_pause_ms=1800,
        speech_pad_ms=200,
        boundary_silence_ms=200,
        auto_speed=1.35,
    )
    assert (
        asyncio.run(
            service._dispatch_command(
                channels, "set_recording_postprocessing", expected
            )
        )
        == expected
    )
    import tomllib

    loaded = client_config.ClientConfig.model_validate(
        tomllib.loads(path.read_text())["client"]
    )
    assert loaded.auto_speed == 1.35
    assert loaded.long_pause_ms == 1800
    assert "# keep\n" in path.read_text()
    assert "threshold = 0.3" in path.read_text()


def test_real_gui_protocol_can_disable_trimming_without_disabling_speed(
    channels, monkeypatch, tmp_path
):
    import sys

    path = tmp_path / "config.toml"
    path.write_text(
        "[client]\ntrim_long_pauses = true\nauto_speed = 1.35\n", encoding="utf-8"
    )
    monkeypatch.setattr(client_config, "config_toml_path", path)
    for key in client_config.POSTPROCESSING_KEYS:
        monkeypatch.setattr(
            client_config.config, key, getattr(client_config.config, key)
        )
    command = dict(
        protocol_version=2,
        request_id="disable",
        command="set_recording_postprocessing",
        trim_long_pauses=False,
        long_pause_ms=1000,
        speech_pad_ms=150,
        boundary_silence_ms=100,
        auto_speed=1.35,
    )
    shutdown = dict(protocol_version=2, request_id="stop-test-loop", command="shutdown")
    lines = (
        "\n".join(
            service.COMMAND_MARKER + json.dumps(value) for value in [command, shutdown]
        )
        + "\n"
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(lines))
    monkeypatch.setattr(service, "gui_protocol_enabled", lambda: True)
    events = Mock()
    monkeypatch.setattr(service, "gui_event", events)
    asyncio.run(service.run_gui_command_loop(channels))
    response = next(
        call.kwargs
        for call in events.call_args_list
        if call.kwargs.get("request_id") == "disable"
    )
    assert response["ok"] is True
    assert response["result"]["trim_long_pauses"] is False
    assert response["result"]["auto_speed"] == 1.35
    assert client_config.config.trim_long_pauses is False
    assert "trim_long_pauses = false" in path.read_text()


def test_configurable_pause_and_padding_do_not_duplicate_samples():
    assert silence.retained_ranges(
        [(0, 1000), (2500, 3500)], 3500, 1000, 2000, 200
    ) == ((0, 3500),)
    assert silence.retained_ranges(
        [(0, 1000), (2500, 3500)], 3500, 1000, 1000, 200
    ) == ((0, 1200), (2300, 3500))
    assert silence.retained_ranges([(0, 1000), (1500, 2500)], 2500, 1000, 500, 250) == (
        (0, 2500),
    )


def test_acceleration_failure_preserves_trimmed_copy(monkeypatch):
    audio = np.ones(48000 * 6, dtype=np.float32)
    monkeypatch.setattr(silence, "speech_probabilities", lambda _: [0.9])
    monkeypatch.setattr(
        silence, "speech_ranges", lambda *_: [(0, 16000), (64000, 96000)]
    )
    monkeypatch.setattr(
        silence, "accelerate_audio", Mock(side_effect=RuntimeError("missing ffmpeg"))
    )
    result = silence.prepare_audio(audio, 48000, trim_enabled=True, auto_speed=1.5)
    assert result.trimmed_duration_seconds == result.submitted_duration_seconds == 3.3
    assert "Acceleration failed" in (result.error or "")
    assert len(audio) == 48000 * 6


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg required")
def test_real_acceleration_preserves_pitch_and_uses_final_payload_duration(monkeypatch):
    samples = np.arange(48000 * 6) / 48000
    audio = (np.sin(2 * np.pi * 440 * samples) * 0.5).astype(np.float32)
    original = audio.copy()
    monkeypatch.setattr(silence, "speech_probabilities", lambda _: [0.9])
    monkeypatch.setattr(
        silence, "speech_ranges", lambda *_: [(0, 16000), (64000, 96000)]
    )
    monkeypatch.setattr(audio_upload, "preprocess_audio", lambda data: (data, 48000))
    logs = Mock()
    monkeypatch.setattr(audio_upload, "log_event", logs)

    async def encode(data, rate):
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(rate)
            output.writeframes((data * 32767).astype("<i2").tobytes())
        return buffer, "audio/wav", 0.0, rate, 1

    monkeypatch.setattr(audio_upload, "make_audio_payload", encode)
    payload, result = asyncio.run(
        audio_upload.prepare_file_upload(
            audio,
            audio_upload.EncodedAudio(b"original", "audio/wav", 0.0, 48000, 1),
            job=DictationTask("speed", RecordingMode.POLISH),
            options=RecordingOptions(True, auto_speed=1.5),
        )
    )
    with wave.open(io.BytesIO(payload.data), "rb") as output:
        rate = output.getframerate()
        decoded = np.frombuffer(output.readframes(output.getnframes()), dtype="<i2")
    assert result.trimmed_duration_seconds == 3.3
    assert result.submitted_duration_seconds == len(decoded) / rate
    assert result.submitted_duration_seconds == pytest.approx(3.3 / 1.5, abs=0.04)
    spectrum = np.abs(np.fft.rfft(decoded))
    frequency = np.fft.rfftfreq(len(decoded), 1 / rate)[np.argmax(spectrum)]
    assert frequency == pytest.approx(440, abs=2)
    np.testing.assert_array_equal(audio, original)
    messages = {call.args[2]: call.args[3] for call in logs.call_args_list}
    assert "6.00 秒 → 3.30 秒" in messages["transcription.silence_trimmed"]
    assert messages["transcription.audio_accelerated"].startswith(
        "音频倍速：3.30 秒 → "
    )


def test_speed_one_does_not_launch_ffmpeg(monkeypatch):
    monkeypatch.setattr(silence, "speech_probabilities", lambda _: [0.9])
    accelerator = Mock(side_effect=AssertionError("must not run"))
    monkeypatch.setattr(silence, "accelerate_audio", accelerator)
    silence.prepare_audio(np.ones(48000, dtype=np.float32), 48000, trim_enabled=False)
    accelerator.assert_not_called()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg required")
@pytest.mark.parametrize("speed", [1.0, 1.5])
def test_real_mp3_upload_duration_includes_encoded_padding(monkeypatch, speed):
    import subprocess

    audio = (
        np.sin(np.arange(48000 * 6, dtype=np.float32) * (2 * np.pi * 440 / 48000)) * 0.5
    )
    monkeypatch.setattr(silence, "speech_probabilities", lambda _: [0.9])
    monkeypatch.setattr(
        silence, "speech_ranges", lambda *_: [(0, 16000), (64000, 96000)]
    )
    monkeypatch.setattr(audio_upload, "preprocess_audio", lambda data: (data, 48000))

    async def encode(data, rate):
        result = subprocess.run(
            [
                shutil.which("ffmpeg") or "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "f32le",
                "-ar",
                str(rate),
                "-ac",
                "1",
                "-i",
                "pipe:0",
                "-c:a",
                "libmp3lame",
                "-ar",
                "16000",
                "-f",
                "mp3",
                "pipe:1",
            ],
            input=data.astype("<f4").tobytes(),
            capture_output=True,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return io.BytesIO(result.stdout), "audio/mpeg", 0.0, 16000, 1

    monkeypatch.setattr(audio_upload, "make_audio_payload", encode)
    payload, analysis = asyncio.run(
        audio_upload.prepare_file_upload(
            audio,
            audio_upload.EncodedAudio(b"original", "audio/mpeg", 0.0, 16000, 1),
            job=DictationTask("mp3-duration", RecordingMode.POLISH),
            options=RecordingOptions(True, auto_speed=speed),
        )
    )
    assert payload.mime == "audio/mpeg"
    assert analysis.submitted_duration_seconds == payload_duration_seconds(
        payload.data, payload.mime
    )
    assert analysis.submitted_duration_seconds == pytest.approx(3.3 / speed, abs=0.15)


def test_recording_begin_snapshots_all_postprocessing_settings(channels, monkeypatch):
    async def scenario():
        monkeypatch.setattr(client_config.config, "auto_speed", 1.35)
        monkeypatch.setattr(client_config.config, "long_pause_ms", 1700)
        job = DictationTask("snapshot", RecordingMode.POLISH)
        channels.capture.begin(job, 1.0, loop=asyncio.get_running_loop())
        monkeypatch.setattr(client_config.config, "auto_speed", 1.5)
        monkeypatch.setattr(client_config.config, "long_pause_ms", 2200)
        channels.capture.finish("snapshot", 2.0)
        await asyncio.sleep(0)
        from src.audio.events import RecordingStarted

        begin = job.audio_events.get_nowait()
        assert isinstance(begin, RecordingStarted)
        assert begin.options.auto_speed == 1.35
        assert begin.options.long_pause_ms == 1700

    asyncio.run(scenario())


def test_duration_counts_nonseekable_wav_bytes_instead_of_sentinel_header():
    import struct

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(48000)
        output.writeframes(bytes(48000 * 2))
    payload = bytearray(buffer.getvalue())
    struct.pack_into("<I", payload, 4, 0xFFFFFFFF)
    struct.pack_into("<I", payload, 40, 0xFFFFFFFF)
    assert payload_duration_seconds(bytes(payload), "audio/wav") == 1.0
