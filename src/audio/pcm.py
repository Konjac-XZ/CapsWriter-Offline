"""Filtered sample-rate conversion shared by file and streaming transports."""

from collections.abc import Iterator

import numpy as np
import soxr


def mono_float32(audio: np.ndarray) -> np.ndarray:
    # mean already owns its result. Sanitizing must not mutate captured PCM.
    mono = (
        audio.mean(axis=1, dtype=np.float32)
        if audio.ndim == 2
        else np.array(audio, dtype=np.float32, copy=True)
    )
    np.nan_to_num(mono, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
    return np.clip(mono, -1.0, 1.0, out=mono)


def mono_chunks(
    audio: np.ndarray, source_rate: int, target_rate: int
) -> Iterator[np.ndarray]:
    """Carry the resampler's filter state across bounded input blocks."""
    converter = (
        soxr.ResampleStream(source_rate, target_rate, 1, dtype="float32")
        if source_rate != target_rate
        else None
    )
    frames = 65536
    for offset in range(0, len(audio), frames):
        block = mono_float32(audio[offset : offset + frames])
        if converter is not None:
            block = converter.resample_chunk(block, last=offset + frames >= len(audio))
        yield block


def upload_chunks(
    audio: np.ndarray, target_rate: int, downmix: bool
) -> Iterator[np.ndarray]:
    """Resample captured 48 kHz audio, retaining the requested channel layout."""
    channels = 1 if downmix else audio.shape[1]
    converter = (
        soxr.ResampleStream(48000, target_rate, channels, dtype="float32")
        if target_rate != 48000
        else None
    )
    frames = 65536
    for offset in range(0, len(audio), frames):
        block = audio[offset : offset + frames]
        if downmix:
            block = block.mean(axis=1, keepdims=True)
        if converter is not None:
            block = converter.resample_chunk(
                np.ascontiguousarray(block, dtype=np.float32),
                last=offset + frames >= len(audio),
            )
        yield block


def pcm16(samples: np.ndarray) -> bytes:
    bounded = np.array(samples, dtype=np.float32, copy=True)
    np.nan_to_num(bounded, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
    return (np.clip(bounded, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def resample_audio(audio: np.ndarray, source_rate: int, target_rate: int) -> np.ndarray:
    if source_rate <= 0 or target_rate <= 0:
        raise ValueError("Sample rates must be positive")
    if source_rate == target_rate or audio.size == 0:
        return audio
    return soxr.resample(audio.astype(np.float32, copy=False), source_rate, target_rate)


class StreamingPCM16:
    def __init__(self, target_rate: int, source_rate: int = 48000) -> None:
        self._resampler = (
            soxr.ResampleStream(source_rate, target_rate, 1, dtype="float32")
            if source_rate != target_rate
            else None
        )
        self._finished = False

    def process(self, audio: np.ndarray) -> bytes:
        if self._finished:
            raise RuntimeError("Audio resampler has already been flushed")
        mono = mono_float32(audio)
        if mono.size == 0:
            return b""
        if self._resampler is not None:
            mono = self._resampler.resample_chunk(mono)
        return pcm16(mono)

    def finish(self) -> bytes:
        if self._finished:
            return b""
        self._finished = True
        if self._resampler is None:
            return b""
        return pcm16(
            self._resampler.resample_chunk(np.empty(0, dtype=np.float32), last=True)
        )


def audio_to_pcm16(audio: np.ndarray, target_rate: int) -> bytes:
    converter = StreamingPCM16(target_rate)
    return converter.process(audio) + converter.finish()
