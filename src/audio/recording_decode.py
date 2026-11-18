"""Decode a retry working copy without modifying the archived recording."""

import shutil
import io
import subprocess
import wave
from pathlib import Path

import numpy as np

from src.audio.pcm import mono_float32, resample_audio


def payload_duration_seconds(payload: bytes, mime: str) -> float:
    """Count decoded upload samples, including any compressed frame padding."""
    if mime in {"audio/wav", "audio/x-wav", "audio/wave"}:
        with wave.open(io.BytesIO(payload), "rb") as recording:
            frame_size = recording.getnchannels() * recording.getsampwidth()
            # A non-seekable FFmpeg WAV uses 0xffffffff for the data size.
            # Count the bytes actually present rather than trusting that header.
            frames = recording.readframes(recording.getnframes())
            if not frames or len(frames) % frame_size:
                raise ValueError("Invalid decoded upload WAV")
            return len(frames) / frame_size / recording.getframerate()
    executable = shutil.which("ffmpeg")
    if executable is None:
        raise RuntimeError("FFmpeg is unavailable for verifying upload duration")
    result = subprocess.run(
        [
            executable,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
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
        input=payload,
        capture_output=True,
        timeout=30,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if not result.stdout or len(result.stdout) % 4:
        raise ValueError("Invalid decoded upload audio")
    return len(result.stdout) / (4 * 48000)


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
