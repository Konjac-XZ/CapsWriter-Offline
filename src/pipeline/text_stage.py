"""Shared streaming lifecycle for polishing and translation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from src.pipeline.dictation import DictationTask, Phase
from src.tsf_ipc.revision_coalescer import LatestTextRevisionCoalescer

Revision = Callable[[str], Awaitable[None]]
Request = Callable[[Revision], Coroutine[Any, Any, str]]


@dataclass(slots=True)
class TextStage:
    job: DictationTask
    phase: Phase
    revise: Revision
    started_at: float | None = None
    first_text_at: float | None = None
    completed_at: float | None = None

    def mark_started(self) -> None:
        # Polish does context retrieval before sending the actual request.
        self.started_at = time.monotonic()

    @property
    def elapsed(self) -> float:
        if self.started_at is None or self.completed_at is None:
            return 0.0
        return self.completed_at - self.started_at

    async def run(self, request: Request) -> str:
        job = self.job
        if job.cancelled:
            raise asyncio.CancelledError
        preview = LatestTextRevisionCoalescer(self.revise, label=job.task_id)
        first = True

        async def on_text(text: str) -> None:
            nonlocal first
            if job.cancelled:
                return
            if self.first_text_at is None and text.strip():
                self.first_text_at = time.monotonic()
            preview.submit(text)
            # Preserve the first polish preview even for buffered streams.
            if first or self.phase is Phase.TRANSLATING:
                first = False
                await asyncio.sleep(0)

        job.start_processing(self.phase)
        try:
            child = asyncio.create_task(
                request(on_text), name=f"{self.phase}:{job.task_id}"
            )
            job.processor = child
            if job.cancelled:
                child.cancel()
            try:
                result = await child
            except asyncio.CancelledError as exc:
                owner = asyncio.current_task()
                if job.cancelled or (owner is not None and owner.cancelling()):
                    raise
                # A provider abort is a stage failure. It must not tear down
                # the long-lived consumer that accepts subsequent recordings.
                raise RuntimeError(
                    f"{self.phase} request cancelled by provider"
                ) from exc
            if job.cancelled:
                raise asyncio.CancelledError
            # A final commit must never overtake a pending preview ACK.
            await preview.flush()
            return result
        finally:
            job.processor = None
            self.completed_at = time.monotonic()
            await preview.close(flush=False)
