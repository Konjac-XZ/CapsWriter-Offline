"""Admit a retry before its caller acknowledges or schedules another command."""

from __future__ import annotations

import asyncio

from src.pipeline.channels import DictationChannels
from src.infra.task_supervisor import TaskSupervisor


def start_retry(
    name: str, *, channels: DictationChannels, supervisor: TaskSupervisor | None = None
) -> asyncio.Task[None]:
    from src.audio.retry_cache import get_latest_recording
    from src.audio.send_audio import retry_latest_audio

    busy = "当前正在录音或识别，不能重试最近录音"
    session = channels.dictation
    if channels.capture.active or session.busy:
        raise RuntimeError(busy)
    recording = get_latest_recording()
    if recording is None:
        raise RuntimeError("没有可重试的最近录音")
    job = session.claim(recording.mode, retry=True)
    if job is None:
        raise RuntimeError(busy)

    operation = retry_latest_audio(recording, job=job, channels=channels)
    try:
        task = (
            supervisor.start_one_shot(name, operation)
            if supervisor is not None
            else asyncio.create_task(operation, name=name)
        )
    except BaseException:
        operation.close()
        session.abort_start(job)
        raise

    def release_unstarted(completed: asyncio.Task[None]) -> None:
        # A coroutine cancelled before its first turn never runs its finally.
        if completed.cancelled() and session.current is job and session.transcribing:
            session.abort_start(job)

    task.add_done_callback(release_unstarted)
    return task
