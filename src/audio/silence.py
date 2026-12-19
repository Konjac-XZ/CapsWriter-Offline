"""Detect speech locally and remove only long pauses from an upload copy.

The NumPy ONNX adapter follows Silero's OnnxWrapper at MODEL_REVISION.
See docs/licenses/silero-vad.txt for the upstream MIT license.
"""

import math
import mmap
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import numpy as np

from src.audio.pcm import mono_chunks
from src.audio.silence_model import model_path, verify_model


VAD_SAMPLE_RATE = 16_000
FRAME_SAMPLES = 512
SPEECH_THRESHOLD = 0.5
EXIT_THRESHOLD = 0.35
BOUNDARY_SILENCE_MS = 100
LONG_PAUSE_MS = 1000
SPEECH_PAD_MS = 150
_PCM_RAM_LIMIT = 32 * 1024 * 1024


class DetectionStatus(StrEnum):
    SPEECH = "speech"
    NO_SPEECH = "no_speech"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class PreparedAudio:
    status: DetectionStatus
    audio: np.ndarray
    sample_rate: int
    retained_ranges: tuple[tuple[int, int], ...]
    original_duration_seconds: float
    submitted_duration_seconds: float
    processing_ms: float
    error: str | None = None
    trimmed_duration_seconds: float = 0.0
    long_pause_ms: int = LONG_PAUSE_MS
    speech_pad_ms: int = SPEECH_PAD_MS
    boundary_silence_ms: int = BOUNDARY_SILENCE_MS
    auto_speed: float = 1.0

    @property
    def changed(self) -> bool:
        return self.submitted_duration_seconds < self.original_duration_seconds

    def diagnostics(self) -> dict[str, object]:
        return {
            "detection_status": self.status.value,
            "original_duration_seconds": self.original_duration_seconds,
            "submitted_duration_seconds": self.submitted_duration_seconds,
            "removed_duration_seconds": max(
                0.0, self.original_duration_seconds - self.submitted_duration_seconds
            ),
            "preprocessing_ms": round(self.processing_ms, 1),
            "speech_threshold": SPEECH_THRESHOLD,
            "exit_threshold": EXIT_THRESHOLD,
            "long_pause_ms": self.long_pause_ms,
            "speech_pad_ms": self.speech_pad_ms,
            "boundary_silence_ms": self.boundary_silence_ms,
            "auto_speed": self.auto_speed,
            "trimmed_duration_seconds": self.trimmed_duration_seconds,
            "error": self.error,
        }


_session_lock = threading.Lock()
_session: Any = None
_session_key: tuple[str, int, int] | None = None


def _get_session() -> Any:
    global _session, _session_key
    path = model_path()
    details = path.stat()
    key = (str(path), details.st_size, details.st_mtime_ns)
    with _session_lock:
        if _session is None or _session_key != key:
            verify_model(path)
            import onnxruntime

            options = onnxruntime.SessionOptions()
            options.inter_op_num_threads = 1
            options.intra_op_num_threads = 1
            _session = onnxruntime.InferenceSession(
                str(path), providers=["CPUExecutionProvider"], sess_options=options
            )
            _session_key = key
        return _session


def _vad_frames(chunks: Iterable[np.ndarray]) -> Iterator[np.ndarray]:
    tail = np.empty(0, dtype=np.float32)
    for chunk in chunks:
        if len(tail):
            chunk = np.concatenate((tail, chunk))
        end = len(chunk) // FRAME_SAMPLES * FRAME_SAMPLES
        for offset in range(0, end, FRAME_SAMPLES):
            yield chunk[offset : offset + FRAME_SAMPLES]
        tail = chunk[end:].copy()
    if len(tail):
        yield np.pad(tail, (0, FRAME_SAMPLES - len(tail)))


def speech_probabilities(audio_16k: np.ndarray | Iterable[np.ndarray]) -> list[float]:
    """Share the immutable session; keep context and recurrent state per recording."""
    session = _get_session()
    state = np.zeros((2, 1, 128), dtype=np.float32)
    context = np.zeros((1, 64), dtype=np.float32)
    probabilities: list[float] = []
    chunks = (audio_16k,) if isinstance(audio_16k, np.ndarray) else audio_16k
    for frame in _vad_frames(chunks):
        inputs = np.concatenate((context, frame.reshape(1, -1)), axis=1)
        probability, state = session.run(
            None,
            {
                "input": inputs,
                "state": state,
                "sr": np.array(VAD_SAMPLE_RATE, dtype=np.int64),
            },
        )
        value = float(np.asarray(probability).reshape(-1)[0])
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError("Invalid VAD probability")
        probabilities.append(value)
        context = inputs[:, -64:]
    return probabilities


def speech_ranges(
    probabilities: Sequence[float],
    sample_count: int,
    boundary_silence_ms: int = BOUNDARY_SILENCE_MS,
) -> list[tuple[int, int]]:
    """Upstream hysteresis without a minimum speech length or forced splits."""
    ranges: list[tuple[int, int]] = []
    start: int | None = None
    pending_end: int | None = None
    min_silence = VAD_SAMPLE_RATE * boundary_silence_ms // 1000
    for index, probability in enumerate(probabilities):
        position = index * FRAME_SAMPLES
        if position >= sample_count:
            break
        if probability >= SPEECH_THRESHOLD:
            pending_end = None
            if start is None:
                start = position
        elif start is not None and probability < EXIT_THRESHOLD:
            if pending_end is None:
                pending_end = position
            if position - pending_end >= min_silence:
                if pending_end > start:
                    ranges.append((start, min(pending_end, sample_count)))
                start = None
                pending_end = None
    if start is not None and start < sample_count:
        # Retain the final tail when there wasn't enough silence to close it.
        ranges.append((start, sample_count))
    return ranges


def retained_ranges(
    speech: Sequence[tuple[int, int]],
    sample_count: int,
    sample_rate: int,
    long_pause_ms: int = LONG_PAUSE_MS,
    speech_pad_ms: int = SPEECH_PAD_MS,
) -> tuple[tuple[int, int], ...]:
    """Keep all short gaps and 150 ms on each side of a removed long gap."""
    if not speech:
        return ((0, sample_count),) if sample_count else ()
    merged: list[tuple[int, int]] = []
    for start, end in sorted(speech):
        start, end = max(0, start), min(sample_count, end)
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    if not merged:
        return ((0, sample_count),) if sample_count else ()
    minimum = math.ceil(sample_rate * long_pause_ms / 1000)
    pad = math.ceil(sample_rate * speech_pad_ms / 1000)
    cursor = merged[0][0] - pad if merged[0][0] >= minimum else 0
    kept: list[tuple[int, int]] = []
    for (_, previous_end), (next_start, _) in zip(merged, merged[1:]):
        if next_start - previous_end >= minimum and next_start - previous_end > 2 * pad:
            kept.append((cursor, previous_end + pad))
            cursor = next_start - pad
    end = merged[-1][1]
    kept.append((cursor, end + pad if sample_count - end >= minimum else sample_count))
    return tuple(kept)


def _compact(audio: np.ndarray, kept: tuple[tuple[int, int], ...]) -> np.ndarray:
    frames = sum(end - start for start, end in kept)
    if len(kept) == 1:
        start, end = kept[0]
        return audio[start:end]
    if frames * audio[0].nbytes <= _PCM_RAM_LIMIT:
        return np.concatenate([audio[start:end] for start, end in kept])
    with tempfile.TemporaryFile() as spool:
        for start, end in kept:
            for offset in range(start, end, 65536):
                data = np.ascontiguousarray(audio[offset : min(end, offset + 65536)])
                if spool.write(data.data.cast("B")) != data.nbytes:
                    raise OSError("Incomplete compacted PCM")
        spool.flush()
        view = mmap.mmap(spool.fileno(), 0, access=mmap.ACCESS_READ)
    return np.frombuffer(view, dtype=audio.dtype).reshape((frames, *audio.shape[1:]))


def prepare_audio(
    audio: np.ndarray,
    sample_rate: int,
    *,
    trim_enabled: bool,
    long_pause_ms: int = LONG_PAUSE_MS,
    speech_pad_ms: int = SPEECH_PAD_MS,
    boundary_silence_ms: int = BOUNDARY_SILENCE_MS,
    auto_speed: float = 1.0,
) -> PreparedAudio:
    """No downloads, no mutation, and fail open if local detection cannot run."""
    started = time.perf_counter()
    count = len(audio)
    if sample_rate <= 0:
        raise ValueError("Sample rate must be positive")
    duration = count / sample_rate
    kept = ((0, count),) if count else ()
    status = DetectionStatus.UNAVAILABLE
    error = None
    output = audio
    try:
        # Trimming off still needs the no-speech gate. Do not materialize a
        # full mono copy or the complete 16 kHz recording just for detection.
        chunks = mono_chunks(audio, sample_rate, VAD_SAMPLE_RATE)
        analysis = next(chunks) if 0 < count <= 65536 else chunks
        probabilities = speech_probabilities(analysis) if count else []
        samples = (count * VAD_SAMPLE_RATE + sample_rate // 2) // sample_rate
        detected = speech_ranges(probabilities, samples, boundary_silence_ms)
        status = DetectionStatus.SPEECH if detected else DetectionStatus.NO_SPEECH
        if detected and trim_enabled:
            mapped = [
                (
                    start * sample_rate // VAD_SAMPLE_RATE,
                    min(count, math.ceil(end * sample_rate / VAD_SAMPLE_RATE)),
                )
                for start, end in detected
            ]
            kept = retained_ranges(
                mapped, count, sample_rate, long_pause_ms, speech_pad_ms
            )
            if kept != ((0, count),):
                output = _compact(audio, kept)
    except Exception as exc:
        status = DetectionStatus.UNAVAILABLE
        error = f"{type(exc).__name__}: {exc}"
        kept = ((0, count),) if count else ()
    trimmed_duration = len(output) / sample_rate
    if auto_speed > 1.0 and len(output):
        try:
            output = accelerate_audio(output, sample_rate, auto_speed)
        except Exception as exc:
            error = f"{error + '; ' if error else ''}Acceleration failed: {type(exc).__name__}: {exc}"
    return PreparedAudio(
        status,
        output,
        sample_rate,
        kept,
        duration,
        len(output) / sample_rate,
        (time.perf_counter() - started) * 1000,
        error,
        trimmed_duration,
        long_pause_ms,
        speech_pad_ms,
        boundary_silence_ms,
        auto_speed,
    )


def accelerate_audio(audio: np.ndarray, sample_rate: int, speed: float) -> np.ndarray:
    """Shorten the upload copy with FFmpeg's pitch-preserving tempo filter."""
    executable = shutil.which("ffmpeg")
    if executable is None:
        raise RuntimeError("FFmpeg is required for automatic acceleration")
    channels = audio.shape[1] if audio.ndim == 2 else 1
    command = [
        executable,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "f32le",
        "-ar",
        str(sample_rate),
        "-ac",
        str(channels),
        "-i",
        "pipe:0",
        "-af",
        f"atempo={speed:.2f}",
        "-f",
        "f32le",
        "pipe:1",
    ]
    # Windows communicate(input=...) may block on a synchronous stdin write
    # before its timeout can take effect. Let FFmpeg read a seekable handle.
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as target:
        for offset in range(0, len(audio), 65536):
            block = np.ascontiguousarray(audio[offset : offset + 65536], dtype="<f4")
            if source.write(block.data.cast("B")) != block.nbytes:
                raise OSError("Incomplete acceleration input")
        source.seek(0)
        subprocess.run(
            command,
            stdin=source,
            stdout=target,
            stderr=subprocess.PIPE,
            timeout=120,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        view = mmap.mmap(target.fileno(), 0, access=mmap.ACCESS_READ)
    output = np.frombuffer(view, dtype="<f4")
    if channels > 1:
        output = output.reshape(-1, channels)
    if (
        not len(output)
        or len(output) >= len(audio)
        or any(
            not np.isfinite(output[i : i + 65536]).all()
            for i in range(0, len(output), 65536)
        )
    ):
        raise ValueError("Invalid accelerated audio output")
    return output
