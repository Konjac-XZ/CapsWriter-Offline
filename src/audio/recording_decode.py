"""Decode a retry working copy without modifying the archived recording."""

import io
import mmap
import shutil
import subprocess
import tempfile
import wave
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import IO

import numpy as np
import soxr

from src.audio.pcm import mono_float32
from src.audio.pcm_store import PcmStore

_RATE = 48000
_DECODE_TIMEOUT = 30


def _wav_blocks(recording: wave.Wave_read) -> Iterator[bytes]:
    channels = recording.getnchannels()
    width = channels * recording.getsampwidth()
    rate = recording.getframerate()
    if rate <= 0:
        raise ValueError("Invalid WAV sample rate")
    count = max(1, min(65536 // channels, 65536 * rate // _RATE))
    # FFmpeg uses 0xffffffff on non-seekable output. Stop at actual EOF.
    while block := recording.readframes(count):
        if len(block) % width:
            raise ValueError("Incomplete WAV frame")
        yield block


def _mono_blocks(recording: wave.Wave_read) -> Iterator[np.ndarray]:
    rate = recording.getframerate()
    converter = (
        soxr.ResampleStream(rate, _RATE, 1, dtype="float32") if rate != _RATE else None
    )
    for raw in _wav_blocks(recording):
        samples = np.frombuffer(raw, dtype="<i2").reshape(-1, recording.getnchannels())
        mono = mono_float32(samples.astype(np.float32) / 32768.0)
        yield converter.resample_chunk(mono) if converter is not None else mono
    if converter is not None:
        yield converter.resample_chunk(np.empty(0, dtype=np.float32), last=True)


def _decode_ffmpeg(source: bytes | Path, output: IO[bytes]) -> int:
    executable = shutil.which("ffmpeg")
    if executable is None:
        raise RuntimeError("FFmpeg is unavailable for decoding audio")
    # Windows communicate(input=...) can block in stdin.write before its
    # timeout starts. Redirect both sides to files, so only wait() can block.
    with ExitStack() as stack:
        if isinstance(source, bytes):
            stream = stack.enter_context(tempfile.TemporaryFile())
            stream.write(source)
            stream.seek(0)
            # Retain pipe semantics for compressed frame padding. Duration
            # needs only a sample count, so use one output byte per sample.
            name, fmt = "pipe:0", "u8"
        else:
            stream = subprocess.DEVNULL
            name, fmt = str(source), "f32le"
        subprocess.run(
            [
                executable,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-i",
                name,
                "-map",
                "0:a:0",
                "-ac",
                "1",
                "-ar",
                str(_RATE),
                "-f",
                fmt,
                "pipe:1",
            ],
            stdin=stream,
            stdout=output,
            stderr=subprocess.DEVNULL,
            timeout=_DECODE_TIMEOUT,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    size = output.seek(0, io.SEEK_END)
    if not size or (fmt == "f32le" and size % 4):
        raise ValueError("Invalid decoded audio")
    return size


def payload_duration_seconds(payload: bytes, mime: str) -> float:
    """Count decoded upload samples, including any compressed frame padding."""
    if mime in {"audio/wav", "audio/x-wav", "audio/wave"}:
        with wave.open(io.BytesIO(payload), "rb") as recording:
            frame_size = recording.getnchannels() * recording.getsampwidth()
            size = sum(map(len, _wav_blocks(recording)))
            if not size:
                raise ValueError("Invalid decoded upload WAV")
            return size / frame_size / recording.getframerate()
    with tempfile.TemporaryFile() as output:
        return _decode_ffmpeg(payload, output) / _RATE


def decode_recording(path: Path) -> np.ndarray:
    """Return mono float32 at capture rate, including when FFmpeg is unavailable."""
    if path.suffix.lower() == ".wav":
        with wave.open(str(path), "rb") as recording:
            if recording.getcomptype() != "NONE" or recording.getsampwidth() != 2:
                raise ValueError("Retry WAV must be uncompressed 16-bit PCM")
            return PcmStore.assemble(_mono_blocks(recording), 1)
    with tempfile.TemporaryFile() as output:
        _decode_ffmpeg(path, output)
        # NumPy retains the mapping until the last retry consumer releases it.
        data = mmap.mmap(output.fileno(), 0, access=mmap.ACCESS_READ)
        return np.frombuffer(data, dtype="<f4").reshape(-1, 1)
