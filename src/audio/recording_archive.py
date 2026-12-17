"""Persist full and processed recordings independently of recognition success."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import numpy as np

from src.audio.retry_cache import (
    reserve_latest_recording,
    write_optional_trimmed_recording,
    write_recording_archive,
)
from src.audio.upload import EncodedAudio, encode_audio
from src.infra.async_submission import run_to_completion
from src.infra.runtime_logging import log_event, log_exception
from src.pipeline.dictation import DictationTask

logger = logging.getLogger("capswriter.audio.recording_archive")


async def prepare_and_archive_recording(
    *,
    audio_concat: np.ndarray,
    job: DictationTask,
    time_start: float,
) -> EncodedAudio:
    """Archive the full recording; reuse this payload when no shortening is needed."""
    task_id = job.task_id
    await asyncio.to_thread(reserve_latest_recording, task_id, time_start, job.mode)
    encoded = await encode_audio(audio_concat)
    if audio_concat.size == 0 or not encoded.data:
        return encoded
    if encoded.mime != "audio/mpeg":
        log_event(
            logger,
            "WARNING",
            "recording.mp3_fallback",
            "MP3 编码不可用，录音已回落为 WAV",
            task_id=task_id,
        )
    try:
        job.recording_path = await asyncio.to_thread(
            write_recording_archive,
            encoded.data,
            encoded.mime,
            task_id=task_id,
            recorded_at=time_start,
        )
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "recording.archive_write_failed",
            "录音持久化失败",
            exc,
            task_id=task_id,
        )
    return encoded


def _store_trimmed_recording(
    payload: bytes,
    mime: str,
    *,
    task_id: str,
    recorded_at: float,
    optional_original: Path | None,
) -> None:
    try:
        write_recording_archive(
            payload, mime, task_id=task_id, recorded_at=recorded_at, trimmed=True
        )
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "recording.trimmed_archive_write_failed",
            "缩短版录音持久化失败，完整录音仍保留",
            exc,
            task_id=task_id,
        )
    if optional_original is not None:
        try:
            write_optional_trimmed_recording(optional_original, payload, mime)
        except Exception as exc:
            log_exception(
                logger,
                "WARNING",
                "recording.trimmed_copy_write_failed",
                "缩短版录音文件保存失败，完整录音仍保留",
                exc,
                task_id=task_id,
            )


async def persist_trimmed_recording(
    payload: EncodedAudio, job: DictationTask, recorded_at: float
) -> None:
    await run_to_completion(
        _store_trimmed_recording,
        payload.data,
        payload.mime,
        task_id=job.task_id,
        recorded_at=recorded_at,
        optional_original=job.saved_audio_path,
    )


async def persist_retry_copy(
    job: DictationTask, path: Path, encoded: EncodedAudio
) -> None:
    try:
        await run_to_completion(
            write_optional_trimmed_recording, path, encoded.data, encoded.mime
        )
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "recording.trimmed_copy_write_failed",
            "重试录音的缩短版保存失败，完整录音仍保留",
            exc,
            task_id=job.task_id,
        )
