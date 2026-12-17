"""Ordered persistence for confirmed deliveries, outside the foreground slot."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from src.infra.async_submission import run_to_completion, wait_for_completion
from src.infra.runtime_logging import log_exception

logger = logging.getLogger("capswriter.pipeline.delivery_effects")


@contextmanager
def after_delivery(task_id: str, operation: str) -> Iterator[None]:
    """A secondary failure must not undo delivery or stop the consumer."""
    try:
        yield
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "delivery.side_effect_failed",
            f"文本已上屏，{operation}失败",
            exc,
            task_id=task_id,
            operation=operation,
        )


@dataclass(frozen=True, slots=True)
class DeliveredText:
    task_id: str
    text: str
    started_at: float
    duration: float
    submitted_duration: float | None
    audio_path: Path | None
    save_markdown: bool
    log_interval: int
    save_history: Callable[[], None] | None


class DeliveryEffects:
    """One result consumer, one FIFO. Queue.join includes all durable work."""

    def __init__(
        self,
        *,
        rename: Callable[[Path, str, float], Path | None],
        markdown: Callable[[str, float, Path | None], None],
        count: Callable[..., int | None],
        publish_count: Callable[[int], None],
        task_done: Callable[[], None],
    ) -> None:
        self._rename = rename
        self._markdown = markdown
        self._count = count
        self._publish_count = publish_count
        self._task_done = task_done
        self._queue: deque[DeliveredText] = deque()
        self._worker: asyncio.Task[None] | None = None

    def submit(self, record: DeliveredText) -> None:
        self._queue.append(record)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(
                self._write_pending(), name="delivery_effects"
            )

    async def drain(self) -> None:
        if self._worker is not None:
            await wait_for_completion(self._worker)

    async def _write_pending(self) -> None:
        while self._queue:
            record = self._queue.popleft()
            try:
                count = await run_to_completion(self._persist, record)
                if count is not None:
                    with after_delivery(record.task_id, "发布输入统计"):
                        self._publish_count(count)
            finally:
                self._task_done()

    def _persist(self, record: DeliveredText) -> int | None:
        if record.save_history is not None:
            with after_delivery(record.task_id, "持久化历史"):
                record.save_history()
        audio = None
        if record.audio_path is not None:
            with after_delivery(record.task_id, "重命名录音"):
                audio = self._rename(record.audio_path, record.text, record.started_at)
        if record.save_markdown:
            with after_delivery(record.task_id, "保存 Markdown"):
                self._markdown(record.text, record.started_at, audio)
        with after_delivery(record.task_id, "更新输入统计"):
            return self._count(
                record.text,
                audio_duration_seconds=record.duration,
                submitted_audio_duration_seconds=record.submitted_duration,
                log_interval=record.log_interval,
            )
        return None
