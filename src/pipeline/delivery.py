"""Resolve final input once and preserve recoverable text on uncertain delivery."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from src.infra.runtime_logging import log_event, log_exception
from src.pipeline.dictation import DeliveryOutcome, DictationTask, Phase
from src.pipeline.type_result import PartialInputError

logger = logging.getLogger("capswriter.pipeline.delivery")


class DeliveryTarget(Protocol):
    def owns_task(self, task_id: str) -> bool: ...
    async def commit(
        self, task_id: str, text: str, *, cancelled: Callable[[], bool]
    ) -> bool: ...
    async def cancel(self, task_id: str) -> bool: ...
    def take_failed_termination_rollback(self, task_id: str) -> bool: ...
    def can_fallback_to_foreground(self, task_id: str) -> bool: ...


class RecoveryClipboard(Protocol):
    @staticmethod
    def init() -> object: ...
    @staticmethod
    def set(text: str, /) -> object: ...


async def cancel_composition(tsf_bridge: DeliveryTarget, task_id: str) -> bool:
    try:
        return bool(await tsf_bridge.cancel(task_id))
    except Exception as exc:
        log_exception(
            logger,
            "WARNING",
            "delivery.composition_cancel_failed",
            "取消未完成的 TSF 输入失败",
            exc,
            task_id=task_id,
        )
        return False


@dataclass(frozen=True, slots=True)
class TextDeliveryService:
    bridge: DeliveryTarget
    type_result: Callable[..., Awaitable[bool]]
    clipboard: RecoveryClipboard
    report: Callable[..., None]

    async def deliver(self, job: DictationTask, text: str) -> DeliveryOutcome:
        job.start_delivery()
        outcome = await self.dispatch(job, text)
        job.resolve_delivery(outcome, text)
        if job.phase is Phase.UNCONFIRMED:
            self._recover_text(job.task_id, text, outcome)
        return outcome

    async def dispatch(self, job: DictationTask, text: str) -> DeliveryOutcome:
        task_id = job.task_id
        if job.cancelled:
            await cancel_composition(self.bridge, task_id)
            return DeliveryOutcome.CANCELLED
        if self.bridge.owns_task(task_id):
            try:
                committed = await self.bridge.commit(
                    task_id, text, cancelled=lambda: job.cancelled
                )
            except Exception as exc:
                # A missing reply cannot tell us whether input was dispatched.
                # Cleanup may still succeed after the target accepted the text.
                log_exception(
                    logger,
                    "WARNING",
                    "delivery.commit_unconfirmed",
                    "未能确认文本提交结果，停止自动输入",
                    exc,
                    task_id=task_id,
                )
                await cancel_composition(self.bridge, task_id)
                return (
                    DeliveryOutcome.CANCELLED
                    if job.cancelled
                    else DeliveryOutcome.SUPPRESSED
                )
            if committed:
                return DeliveryOutcome.COMMITTED
            rolled_back = await cancel_composition(self.bridge, task_id)
            if job.cancelled:
                return DeliveryOutcome.CANCELLED
            if not rolled_back:
                return DeliveryOutcome.SUPPRESSED
        elif self.bridge.take_failed_termination_rollback(task_id):
            return DeliveryOutcome.SUPPRESSED

        def allow_input() -> bool:
            return self.bridge.can_fallback_to_foreground(task_id) and not job.cancelled

        try:
            if not allow_input() or not await self.type_result(
                text, allow_input=allow_input
            ):
                if job.cancelled:
                    return DeliveryOutcome.CANCELLED
                return DeliveryOutcome.TARGET_CHANGED
        except PartialInputError:
            # Never retry a partial keystroke sequence, even on cancellation.
            return DeliveryOutcome.FAILED
        except Exception as exc:
            log_exception(
                logger,
                "ERROR",
                "delivery.fallback_paste_failed",
                "粘贴最终转录结果失败",
                exc,
                task_id=task_id,
            )
            return (
                DeliveryOutcome.CANCELLED if job.cancelled else DeliveryOutcome.FAILED
            )
        return DeliveryOutcome.FALLBACK_PASTED

    def _recover_text(self, task_id: str, text: str, delivery: DeliveryOutcome) -> None:
        clipboard_copied = False
        try:
            self.clipboard.init()
            self.clipboard.set(text)
            clipboard_copied = True
        except Exception as exc:
            log_exception(
                logger,
                "ERROR",
                "delivery.clipboard_copy_failed",
                "复制最终结果到剪贴板失败",
                exc,
                task_id=task_id,
            )
        event_id = log_event(
            logger,
            "ERROR",
            "delivery.final_failed",
            "无法安全上屏最终转录结果",
            task_id=task_id,
            delivery=delivery.value,
            clipboard_copied=clipboard_copied,
        )
        reason = {
            DeliveryOutcome.TARGET_CHANGED: "输入目标已变化或无法确认，已停止自动上屏",
            DeliveryOutcome.FAILED: "粘贴最终转录结果失败",
            DeliveryOutcome.SUPPRESSED: "无法确认撤销未完成文本，已抑制最终输出以避免重复",
        }[delivery]
        self.report(
            "ERROR",
            "delivery.final_failed",
            reason
            + "；"
            + (
                "最终结果已复制到剪贴板"
                if clipboard_copied
                else "复制最终结果到剪贴板失败"
            ),
            event_id,
            task_id=task_id,
            clipboard_copied=clipboard_copied,
        )
