"""Shared timing diagnostics for keyboard and native recording actions."""

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

_LOGGER = logging.getLogger("capswriter.keyboard.shortcut_handler")
SLOW_MS = 250.0


def _debug_enabled(force: bool = False) -> bool:
    if force:
        return True
    try:
        from src.transcribe.qwen_audio_legacy.settings import (
            should_show_realtime_logs,
        )

        return should_show_realtime_logs()
    except Exception:
        return False


def debug_log(message: str, *, force: bool = False) -> None:
    if not _debug_enabled(force):
        return
    _LOGGER.debug("[timing][hotkey] %s", message)


@contextmanager
def timed_step(name: str) -> Iterator[None]:
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        debug_log(
            f"{name} {elapsed_ms:.1f}ms",
            force=elapsed_ms >= SLOW_MS,
        )
