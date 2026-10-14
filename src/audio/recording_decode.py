"""Decode a retry working copy without modifying the archived recording."""

import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np

from src.audio.pcm import mono_float32, resample_audio


def decode_recording(path: Path) -> np.ndarray:
    """Return mono float32 at capture rate, including when FFmpeg is unavailable."""
    if path.suffix.lower() == ".wav":
        with wave.open(str(path), "rb") as recording:
            if recording.getcomptype() != "NONE" or recording.getsampwidth() != 2:
                raise ValueError("Retry WAV must be uncompressed 16-bit PCM")
            rate = recording.getframerate()
            channels = recording.getnchannels()
            samples = np.frombuffer(
                recording.readframes(recording.getnframes()), dtype="<i2"
            ).reshape(-1, channels)
        audio = mono_float32(samples.astype(np.float32) / 32768.0)
        return resample_audio(audio, rate, 48000).reshape(-1, 1)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RuntimeError("FFmpeg is unavailable for decoding the archived MP3")
    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            "48000",
            "-f",
            "f32le",
            "pipe:1",
        ],
        capture_output=True,
        timeout=30,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return np.frombuffer(result.stdout, dtype="<f4").reshape(-1, 1)
