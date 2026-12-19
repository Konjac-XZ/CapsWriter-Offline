"""Prepare immutable file payloads without coupling VAD or encoding to ASR calls."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

import numpy as np

from src.audio.events import RecordingOptions
from src.audio.recording_decode import decode_recording, payload_duration_seconds
from src.audio.retry_cache import mime_for_path
from src.audio.silence import DetectionStatus, PreparedAudio, prepare_audio
from src.infra.runtime_logging import log_event, log_exception
from src.pipeline.dictation import DictationTask
from src.transcribe.openai.openai_transcribe_audio import (
    make_audio_payload,
    preprocess_audio,
)

logger = logging.getLogger("capswriter.audio.upload")


@dataclass(frozen=True, slots=True)
class EncodedAudio:
    data: bytes
    mime: str
    encode_ms: float
    sample_rate: int | None
    channels: int | None


@dataclass(frozen=True, slots=True, kw_only=True)
class FileUpload:
    audio: EncodedAudio
    started_at: float
    stopped_at: float
    finish_received_at: float
    duration: float
    preprocessing: dict[str, object] | None = None
    shortened: bool = False

    @property
    def submitted_duration(self) -> float:
        if self.preprocessing is None:
            return self.duration
        return cast(float, self.preprocessing["submitted_duration_seconds"])


async def encode_audio(audio: np.ndarray) -> EncodedAudio:
    processed, sample_rate = await asyncio.to_thread(preprocess_audio, audio)
    buffer, mime, elapsed, rate, channels = await make_audio_payload(
        processed, sample_rate
    )
    return EncodedAudio(buffer.getvalue(), mime, elapsed, rate, channels)


async def prepare_file_upload(
    audio: np.ndarray,
    original: EncodedAudio,
    *,
    job: DictationTask,
    options: RecordingOptions,
) -> tuple[EncodedAudio, PreparedAudio]:
    task_id = job.task_id
    analysis = await asyncio.to_thread(
        prepare_audio,
        audio,
        48000,
        trim_enabled=options.trim_long_pauses,
        long_pause_ms=options.long_pause_ms,
        speech_pad_ms=options.speech_pad_ms,
        boundary_silence_ms=options.boundary_silence_ms,
        auto_speed=options.auto_speed,
    )
    logger.debug(
        "Upload audio preprocessing task_id=%s details=%s",
        task_id,
        analysis.diagnostics(),
    )
    if analysis.status is DetectionStatus.UNAVAILABLE:
        log_event(
            logger,
            "WARNING",
            "transcription.silence_detection_unavailable",
            "本地语音检测不可用，跳过静音裁剪",
            task_id=task_id,
            audio_preprocessing=analysis.diagnostics(),
        )
    if analysis.error and "Acceleration failed:" in analysis.error:
        logger.warning(
            "音频倍速失败，保留裁剪结果 task_id=%s error=%s", task_id, analysis.error
        )
    if not analysis.changed or job.cancelled:
        return original, analysis
    accelerated = (
        analysis.submitted_duration_seconds < analysis.trimmed_duration_seconds
    )
    try:
        encoded = await encode_audio(analysis.audio)
        if not encoded.data:
            raise ValueError("Shortened audio encoder returned an empty payload")
        actual_duration = await asyncio.to_thread(
            payload_duration_seconds, encoded.data, encoded.mime
        )
        analysis = replace(analysis, submitted_duration_seconds=actual_duration)
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "transcription.shortened_audio_encode_failed",
            "缩短录音编码失败，上传完整录音",
            exc,
            task_id=task_id,
        )
        return original, replace(
            analysis,
            audio=audio,
            retained_ranges=((0, len(audio)),),
            submitted_duration_seconds=analysis.original_duration_seconds,
            error=f"Encoding failed: {type(exc).__name__}: {exc}",
        )
    original_seconds = analysis.original_duration_seconds
    submitted_seconds = analysis.trimmed_duration_seconds
    removed_seconds = original_seconds - submitted_seconds
    removed_percent = removed_seconds / original_seconds * 100
    if removed_seconds > 0:
        log_event(
            logger,
            "INFO",
            "transcription.silence_trimmed",
            f"静音裁剪：{original_seconds:.2f} 秒 → {submitted_seconds:.2f} 秒，"
            f"减少 {removed_seconds:.2f} 秒（{removed_percent:.1f}%）",
            task_id=task_id,
            original_duration_seconds=round(original_seconds, 3),
            submitted_duration_seconds=round(submitted_seconds, 3),
            removed_duration_seconds=round(removed_seconds, 3),
            removed_percent=round(removed_percent, 1),
            preprocessing_ms=round(analysis.processing_ms, 1),
        )
    if accelerated:
        log_event(
            logger,
            "INFO",
            "transcription.audio_accelerated",
            f"音频倍速：{analysis.trimmed_duration_seconds:.2f} 秒 → "
            f"{analysis.submitted_duration_seconds:.2f} 秒，减少 "
            f"{analysis.trimmed_duration_seconds - analysis.submitted_duration_seconds:.2f} 秒",
            task_id=task_id,
            auto_speed=analysis.auto_speed,
            original_duration_seconds=round(analysis.trimmed_duration_seconds, 3),
            submitted_duration_seconds=round(analysis.submitted_duration_seconds, 3),
        )
    return encoded, analysis


async def prepare_retry_upload(
    path: Path, job: DictationTask, options: RecordingOptions
) -> FileUpload:
    """Retry the archived full recording, including explicit retries of silence."""
    payload = await asyncio.to_thread(path.read_bytes)
    if not payload:
        raise ValueError("最近录音缓存为空，无法重试")
    now = time.time()
    original = EncodedAudio(payload, mime_for_path(path), 0.0, None, None)
    process = options.trim_long_pauses or options.auto_speed > 1.0
    duration = 0.0
    diagnostics = None
    encoded = original
    shortened = False
    try:
        audio = await asyncio.to_thread(decode_recording, path)
        if process and not job.cancelled:
            encoded, analysis = await prepare_file_upload(
                audio, original, job=job, options=options
            )
            diagnostics = {**analysis.diagnostics(), "explicit_retry": True}
            duration = analysis.original_duration_seconds
            shortened = analysis.changed
        else:
            duration = len(audio) / 48000
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "transcription.retry_preprocessing_failed"
            if process
            else "transcription.retry_duration_failed",
            "重试录音预处理失败，仍提交完整录音"
            if process
            else "读取重试录音时长失败，仍提交完整录音",
            exc,
            task_id=job.task_id,
        )
        encoded = original
    return FileUpload(
        audio=encoded,
        started_at=now,
        stopped_at=now,
        finish_received_at=now,
        duration=duration,
        preprocessing=diagnostics,
        shortened=shortened,
    )
