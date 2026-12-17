"""Ordered shutdown for a single backend run, including startup rollback."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from types import TracebackType

from src.infra.task_supervisor import TaskSupervisor

_LOGGER = logging.getLogger("capswriter.runtime")
Cleanup = Callable[[], Awaitable[None]]


class ApplicationRuntime:
    """Stop admission, settle dictation, stop services, then close independent resources."""

    def __init__(
        self,
        supervisor: TaskSupervisor,
        *,
        gui: bool,
        stop_accepting: Callable[[], object],
    ) -> None:
        self._supervisor = supervisor
        self._stop_accepting = stop_accepting
        self._drain: Cleanup | None = None
        self._cleanups: dict[str, Cleanup] = {}
        self._shutdown: asyncio.Task[None] | None = None
        # PythonServiceClient waits three seconds for the *process*. Reserve
        # 1.2s for asyncio.run, logging and interpreter teardown after main_mic.
        self.shutdown_budget = 1.8 if gui else 16.0
        self._dictation_budget = 1.35 if gui else 5.0

    async def __aenter__(self) -> ApplicationRuntime:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.shutdown()

    def set_dictation_shutdown(self, drain: Cleanup) -> None:
        self._drain = drain

    def add_cleanup(self, name: str, close: Cleanup) -> None:
        if self._shutdown is not None or name in self._cleanups:
            raise RuntimeError(f"cannot register cleanup {name!r}")
        self._cleanups[name] = close

    async def shutdown(self) -> None:
        if self._shutdown is None:
            deadline = asyncio.get_running_loop().time() + self.shutdown_budget
            self._supervisor.stop_accepting()
            try:
                self._stop_accepting()
            except Exception:
                _LOGGER.exception("停止接收语音请求失败")
            self._shutdown = asyncio.create_task(self._close(deadline), name="shutdown")
        await asyncio.shield(self._shutdown)

    async def _close(self, deadline: float) -> None:
        # Reserve time for service cancellation and network/audio cleanup even
        # when the foreground job is still waiting for a slow provider.
        if self._drain is not None:
            drain_deadline = min(
                asyncio.get_running_loop().time() + self._dictation_budget,
                deadline - self.shutdown_budget * 0.25,
            )
            await _run_until({"dictation": self._drain}, drain_deadline)
        await _run_until(
            {"services": self._supervisor.shutdown},
            deadline - self.shutdown_budget * 0.1,
        )
        await _run_until(self._cleanups, deadline)


async def _run_until(steps: dict[str, Cleanup], deadline: float) -> None:
    if not steps:
        return

    async def run(name: str, close: Cleanup) -> None:
        try:
            await close()
        except Exception:
            _LOGGER.exception("资源关闭失败 resource=%s", name)

    tasks = {
        asyncio.create_task(run(name, close), name=f"close:{name}"): name
        for name, close in steps.items()
    }
    _, pending = await asyncio.wait(
        tasks, timeout=max(0, deadline - asyncio.get_running_loop().time())
    )
    for task in pending:
        _LOGGER.warning("资源关闭超时 resource=%s", tasks[task])
        task.cancel()
    if pending:
        # Give cooperative cancellation a turn without waiting indefinitely for
        # a service that suppresses cancellation.
        await asyncio.sleep(0)
