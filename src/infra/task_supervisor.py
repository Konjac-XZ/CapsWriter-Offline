from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, TypeVar


_T = TypeVar("_T")
_LOGGER = logging.getLogger("capswriter.task_supervisor")


class ServiceHealth(StrEnum):
    HEALTHY = "healthy"
    RESTARTING = "restarting"
    DEGRADED = "degraded"
    RECOVERED = "recovered"
    STOPPING = "stopping"


@dataclass(frozen=True, slots=True)
class ServiceHealthEvent:
    task: str
    state: ServiceHealth
    failure_count: int = 0
    failure_window_seconds: float = 0.0
    next_delay_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class CriticalTaskFailure:
    task: str
    error: BaseException


HealthCallback = Callable[[ServiceHealthEvent], None]
TaskFactory = Callable[[], Coroutine[Any, Any, Any]]


class TaskSupervisor:
    """Own long-lived and detached asyncio tasks for one runtime."""

    def __init__(
        self,
        *,
        health_callback: HealthCallback | None = None,
        restart_delays: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 30.0),
        degraded_after: int = 5,
        failure_window_seconds: float = 600.0,
        recovery_seconds: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not restart_delays or any(delay < 0 for delay in restart_delays):
            raise ValueError("restart_delays must contain non-negative values")
        if degraded_after < 1:
            raise ValueError("degraded_after must be positive")
        self._health_callback = health_callback
        self._restart_delays = restart_delays
        self._degraded_after = degraded_after
        self._failure_window_seconds = failure_window_seconds
        self._recovery_seconds = recovery_seconds
        self._clock = clock
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._stopping = False
        self._accepting = True
        self._primary_failure: CriticalTaskFailure | None = None
        self._fatal_event = asyncio.Event()

    @property
    def accepting(self) -> bool:
        return self._accepting

    @property
    def primary_failure(self) -> CriticalTaskFailure | None:
        return self._primary_failure

    def start_critical(
        self, name: str, coroutine: Coroutine[Any, Any, Any]
    ) -> asyncio.Task[Any]:
        try:
            self._ensure_startable(name)
        except Exception:
            coroutine.close()
            raise
        started = False

        async def run() -> Any:
            nonlocal started
            started = True
            return await self._run_critical(name, coroutine)

        task = asyncio.create_task(run(), name=f"critical:{name}")
        self._tasks[name] = task

        def finish(completed: asyncio.Task[Any]) -> None:
            if not started:
                coroutine.close()
            if completed.cancelled() and not self._stopping:
                self._record_critical_failure(
                    name, RuntimeError(f"critical task {name!r} cancelled unexpectedly")
                )
            self._discard(name, completed)

        task.add_done_callback(finish)
        return task

    def start_restartable(self, name: str, factory: TaskFactory) -> asyncio.Task[None]:
        self._ensure_startable(name)
        task = asyncio.create_task(
            self._run_restartable(name, factory), name=f"restartable:{name}"
        )
        self._tasks[name] = task
        task.add_done_callback(lambda completed: self._discard(name, completed))
        return task

    def start_one_shot(
        self, name: str, coroutine: Coroutine[Any, Any, _T]
    ) -> asyncio.Task[_T]:
        try:
            self._ensure_startable(name)
        except Exception:
            coroutine.close()
            raise
        task = asyncio.create_task(coroutine, name=f"one-shot:{name}")
        self._tasks[name] = task
        task.add_done_callback(lambda completed: self._finish_one_shot(name, completed))
        return task

    async def wait_for_fatal(self) -> CriticalTaskFailure:
        await self._fatal_event.wait()
        failure = self._primary_failure
        if failure is None:  # pragma: no cover - defensive invariant
            raise RuntimeError("fatal event set without a primary failure")
        return failure

    def stop_accepting(self) -> None:
        """Keep the result consumer alive while the last dictation drains."""
        self._accepting = False

    async def shutdown(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        self._accepting = False
        tasks = tuple(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def _ensure_startable(self, name: str) -> None:
        if not self._accepting:
            raise RuntimeError("task supervisor is no longer accepting work")
        current = self._tasks.get(name)
        if current is not None and not current.done():
            raise ValueError(f"task {name!r} is already owned")

    async def _run_critical(
        self, name: str, coroutine: Coroutine[Any, Any, Any]
    ) -> Any:
        try:
            result = await coroutine
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self._record_critical_failure(name, exc)
            return None
        if not self._stopping:
            self._record_critical_failure(
                name, RuntimeError(f"critical task {name!r} returned unexpectedly")
            )
        return result

    def _record_critical_failure(self, name: str, error: BaseException) -> None:
        if self._stopping or self._primary_failure is not None:
            return
        self._primary_failure = CriticalTaskFailure(name, error)
        self._accepting = False
        self._fatal_event.set()
        _LOGGER.critical("关键任务执行失败 task=%s", name, exc_info=error)
        current = asyncio.current_task()
        for task in tuple(self._tasks.values()):
            if task is not current and not task.done():
                task.cancel()

    async def _run_restartable(self, name: str, factory: TaskFactory) -> None:
        failures: list[float] = []
        degraded = False
        self._emit_health(ServiceHealthEvent(name, ServiceHealth.HEALTHY))
        try:
            while self._accepting:
                generation = asyncio.create_task(
                    self._invoke_factory(factory), name=f"service:{name}"
                )
                recovery_timer: asyncio.Task[None] | None = None
                if failures:
                    recovery_timer = asyncio.create_task(
                        asyncio.sleep(self._recovery_seconds),
                        name=f"service-recovery:{name}",
                    )
                try:
                    if recovery_timer is not None:
                        done, _pending = await asyncio.wait(
                            (generation, recovery_timer),
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if recovery_timer in done and not generation.done():
                            failures.clear()
                            degraded = False
                            self._emit_health(
                                ServiceHealthEvent(name, ServiceHealth.RECOVERED)
                            )
                            await generation
                        else:
                            recovery_timer.cancel()
                            await asyncio.gather(recovery_timer, return_exceptions=True)
                            await generation
                    else:
                        await generation
                    if self._stopping:
                        return
                    raise RuntimeError(
                        f"restartable task {name!r} returned unexpectedly"
                    )
                except asyncio.CancelledError:
                    generation.cancel()
                    await asyncio.gather(generation, return_exceptions=True)
                    raise
                except Exception:
                    _LOGGER.warning(
                        "可重启任务执行失败 task=%s",
                        name,
                        exc_info=True,
                    )
                finally:
                    if recovery_timer is not None and not recovery_timer.done():
                        recovery_timer.cancel()
                        await asyncio.gather(recovery_timer, return_exceptions=True)

                now = self._clock()
                failures = [
                    failed_at
                    for failed_at in failures
                    if now - failed_at <= self._failure_window_seconds
                ]
                failures.append(now)
                failure_count = len(failures)
                delay = self._restart_delays[
                    min(failure_count - 1, len(self._restart_delays) - 1)
                ]
                state = ServiceHealth.RESTARTING
                if failure_count >= self._degraded_after:
                    degraded = True
                    state = ServiceHealth.DEGRADED
                elif degraded:
                    state = ServiceHealth.DEGRADED
                window = max(0.0, now - failures[0]) if failures else 0.0
                self._emit_health(
                    ServiceHealthEvent(name, state, failure_count, window, delay)
                )
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            self._emit_health(
                ServiceHealthEvent(
                    name,
                    ServiceHealth.STOPPING,
                    len(failures),
                    max(0.0, self._clock() - failures[0]) if failures else 0.0,
                )
            )
            raise

    @staticmethod
    async def _invoke_factory(factory: TaskFactory) -> Any:
        return await factory()

    def _emit_health(self, event: ServiceHealthEvent) -> None:
        if self._health_callback is None:
            return
        try:
            self._health_callback(event)
        except Exception:
            _LOGGER.exception(
                "任务健康状态回调失败 task=%s state=%s",
                event.task,
                event.state,
            )

    def _finish_one_shot(self, name: str, task: asyncio.Task[Any]) -> None:
        self._discard(name, task)
        if task.cancelled():
            return
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            _LOGGER.error("一次性任务执行失败 task=%s", name, exc_info=error)

    def _discard(self, name: str, task: asyncio.Task[Any]) -> None:
        if self._tasks.get(name) is task:
            self._tasks.pop(name, None)
