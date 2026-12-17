from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from collections.abc import Callable, Coroutine
from typing import Any, ParamSpec, TypeVar

_T = TypeVar("_T")
_P = ParamSpec("_P")
_LOGGER = logging.getLogger("capswriter.async_submission")
_closing: set[asyncio.Task[Any]] = set()


async def wait_for_completion(task: asyncio.Task[_T]) -> _T:
    """Defer caller cancellation until required I/O or a worker join completes.

    Cancelling the asyncio waiter cannot stop an in-flight thread. Closing its
    file or reusing its device early is unsafe, even on repeated cancellation.
    A worker failure is still surfaced to the owner.
    """
    cancellation = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancellation = exc
    result = task.result()
    if cancellation is not None:
        raise cancellation
    return result


async def run_to_completion(
    operation: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
) -> _T:
    """Finish a blocking operation before its caller can dispose of its resources."""
    worker = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    return await wait_for_completion(worker)


def consume_detached_task(task: asyncio.Task[Any]) -> None:
    _closing.discard(task)
    try:
        error = task.exception()
    except asyncio.CancelledError:
        return
    if error is not None:
        _LOGGER.debug("后台工作结束时发生异常 task=%s", task.get_name(), exc_info=error)


def cancel_background(task: asyncio.Task[Any] | None) -> None:
    """Retire speculative work without blocking a real request or cancelling twice."""
    if task is None or task in _closing:
        return
    if task.done():
        consume_detached_task(task)
        return
    _closing.add(task)
    task.add_done_callback(consume_detached_task)
    if not task.cancelling():
        task.cancel()


async def drain_background() -> None:
    """Allow retired requests to close before their HTTP clients are disposed."""
    loop = asyncio.get_running_loop()
    pending = [task for task in _closing if task.get_loop() is loop and not task.done()]
    if pending:
        await asyncio.wait(pending)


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
            "异步任务提交被拒绝 operation=%s reason=loop_unavailable",
            operation,
        )
        return None

    try:
        future = asyncio.run_coroutine_threadsafe(coroutine, loop)
    except Exception:
        coroutine.close()
        target_logger.exception(
            "异步任务提交被拒绝 operation=%s reason=submit_failed",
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
                "异步任务执行失败 operation=%s",
                operation,
            )

    future.add_done_callback(consume_result)
    return future
