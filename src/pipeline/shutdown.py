"""Quiesce foreground dictation before its consumer and providers shut down."""

from __future__ import annotations

import asyncio
import logging

from src.infra.async_submission import drain_background
from src.pipeline.channels import DictationChannels
from src.keyboard.shortcut_handler import stop_recording
from src.pipeline.dictation import Phase
from src.pipeline.recv_result import release_preparation

_LOGGER = logging.getLogger("capswriter.pipeline.shutdown")


async def _settle_results(consumer: asyncio.Task, channels: DictationChannels) -> None:
    # The last sender has stopped. In a fatal shutdown the consumer may already
    # have died with a terminal event (and its preparation tasks) in the queue.
    drained = asyncio.create_task(channels.queue_out.join())
    try:
        await asyncio.wait((drained, consumer), return_when=asyncio.FIRST_COMPLETED)
    finally:
        if not drained.done():
            drained.cancel()
            await asyncio.gather(drained, return_exceptions=True)
    if not consumer.done():
        return
    while not channels.queue_out.empty():
        event = channels.queue_out.get_nowait()
        try:
            release_preparation(event)
        finally:
            channels.queue_out.task_done()
    job = channels.dictation.current
    if job is not None and not job.result_done:
        job.finish_without_output(Phase.CANCELLED)
        channels.dictation.finish_result(job)


async def shutdown_dictation(
    consumer: asyncio.Task, channels: DictationChannels
) -> None:
    """Block new work, interrupt requests, and let required writes finish."""
    job = channels.dictation.stop_accepting()
    if job is not None and not job.result_done:
        job.cancel_work()
    try:
        await stop_recording()
    except Exception:
        _LOGGER.warning("停止录音设备失败，继续等待归档并回收结果", exc_info=True)
    if job is not None:
        await job.wait_for_sender()
    await _settle_results(consumer, channels)
    await drain_background()
