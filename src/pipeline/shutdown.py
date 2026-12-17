"""Quiesce foreground dictation before its consumer and providers shut down."""

from __future__ import annotations

import asyncio
import logging

from src.infra.async_submission import drain_background
from src.infra.cosmic import Cosmic
from src.keyboard.shortcut_handler import stop_recording
from src.pipeline.dictation import Phase
from src.pipeline.recv_result import release_preparation

_LOGGER = logging.getLogger("capswriter.pipeline.shutdown")


async def _settle_results(consumer: asyncio.Task) -> None:
    # The last sender has stopped. In a fatal shutdown the consumer may already
    # have died with a terminal event (and its preparation tasks) in the queue.
    drained = asyncio.create_task(Cosmic.queue_out.join())
    try:
        await asyncio.wait((drained, consumer), return_when=asyncio.FIRST_COMPLETED)
    finally:
        if not drained.done():
            drained.cancel()
            await asyncio.gather(drained, return_exceptions=True)
    if not consumer.done():
        return
    while not Cosmic.queue_out.empty():
        event = Cosmic.queue_out.get_nowait()
        try:
            release_preparation(event)
        finally:
            Cosmic.queue_out.task_done()
    job = Cosmic.dictation.current
    if job is not None and not job.result_done:
        job.finish_without_output(Phase.CANCELLED)
        Cosmic.dictation.finish_result(job)


async def shutdown_dictation(consumer: asyncio.Task) -> None:
    """Block new work, interrupt requests, and let required writes finish."""
    job = Cosmic.dictation.stop_accepting()
    if job is not None and not job.result_done:
        job.cancel_work()
    try:
        await stop_recording()
    except Exception:
        _LOGGER.warning("停止录音设备失败，继续等待归档并回收结果", exc_info=True)
    if job is not None:
        await job.wait_for_sender()
    await _settle_results(consumer)
    await drain_background()
