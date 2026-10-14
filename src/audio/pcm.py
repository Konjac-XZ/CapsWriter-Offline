"""Filtered sample-rate conversion shared by file and streaming transports."""

import numpy as np
import soxr


def mono_float32(audio: np.ndarray) -> np.ndarray:
    mono = audio.mean(axis=1, dtype=np.float32) if audio.ndim == 2 else audio
    # Own the buffer: sanitizing must never mutate the captured recording.
    mono = np.array(mono, dtype=np.float32, copy=True)
    np.nan_to_num(mono, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
    return np.clip(mono, -1.0, 1.0)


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
