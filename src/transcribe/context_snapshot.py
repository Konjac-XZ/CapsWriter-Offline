"""Each recognition attempt borrows the dictation's single context capture."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

from src.transcribe.context_builder import enrich_recognition_context
from src.transcribe.contracts import ContextCaptureStatus, RecognitionContext

if TYPE_CHECKING:
    from src.polish.llm_polish import PolishRequestContext


async def await_snapshot(
    capture: asyncio.Task[PolishRequestContext | None], timeout: float
) -> tuple[PolishRequestContext | None, bool]:
    """A reader's deadline never cancels another stage's snapshot."""
    try:
        if not capture.done():
            if timeout <= 0:
                return None, True
            done, _ = await asyncio.wait((capture,), timeout=timeout)
            if not done:
                return None, True
        if capture.cancelled():
            return None, False
        return capture.result(), False
    except Exception:
        return None, False


async def recognition_snapshot(
    base: RecognitionContext,
    capture: asyncio.Task[PolishRequestContext | None] | None,
    timeout: float | None,
) -> RecognitionContext:
    """Project the same sampled environment into each stage's model settings."""
    if timeout is None:
        return replace(base, capture_status=ContextCaptureStatus.DISABLED)
    if capture is None:
        return replace(base, capture_status=ContextCaptureStatus.UNAVAILABLE)
    captured, expired = await await_snapshot(capture, timeout)
    if expired:
        return replace(base, capture_status=ContextCaptureStatus.TIMED_OUT)
    if captured is None:
        return replace(base, capture_status=ContextCaptureStatus.UNAVAILABLE)
    context = enrich_recognition_context(base, captured)
    return replace(context, capture_status=ContextCaptureStatus.READY)
