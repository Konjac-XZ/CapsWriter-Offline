from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from collections.abc import Coroutine
from typing import Any, TypeVar


_T = TypeVar("_T")
_LOGGER = logging.getLogger("capswriter.async_submission")


def submit_coroutine_threadsafe(
    coroutine: Coroutine[Any, Any, _T],
    loop: asyncio.AbstractEventLoop,
    *,
    operation: str,
    logger: logging.Logger | None = None,
) -> concurrent.futures.Future[_T] | None:
    """Submit from a foreign thread without leaking the coroutine or Future.

    The returned Future may still be cancelled by an owner. Its result is always
    observed by the installed callback, even when the caller intentionally
    detaches it.
    """

    target_logger = logger or _LOGGER
    if loop.is_closed() or not loop.is_running():
        coroutine.close()
        target_logger.warning(
            "Async submission rejected operation=%s reason=loop_unavailable",
            operation,
        )
        return None

    try:
        future = asyncio.run_coroutine_threadsafe(coroutine, loop)
    except Exception:
        coroutine.close()
        target_logger.exception(
            "Async submission rejected operation=%s reason=submit_failed",
            operation,
        )
        return None

    def consume_result(completed: concurrent.futures.Future[_T]) -> None:
        try:
            completed.result()
        except concurrent.futures.CancelledError:
            return
        except Exception:
            target_logger.exception(
                "Async submission failed operation=%s",
                operation,
            )

    future.add_done_callback(consume_result)
    return future
