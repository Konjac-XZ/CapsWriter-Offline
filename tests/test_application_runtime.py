import asyncio

import pytest

from src.infra.application_runtime import ApplicationRuntime
from src.infra.task_supervisor import TaskSupervisor


def test_partial_startup_releases_resources_even_when_close_fails(caplog):
    async def run():
        events = []
        supervisor = TaskSupervisor()
        runtime = ApplicationRuntime(
            supervisor, gui=True, stop_accepting=lambda: events.append("closed")
        )

        async def fail():
            raise OSError("provider")

        async def release():
            events.append("release")

        with pytest.raises(ValueError, match="startup"):
            async with runtime:
                runtime.add_cleanup("provider", fail)
                runtime.add_cleanup("release", release)
                task = supervisor.start_critical("service", asyncio.Event().wait())
                raise ValueError("startup")
        assert task.cancelled()
        assert events == ["closed", "release"]
        assert "provider" in caplog.text
        assert supervisor.primary_failure is None

    asyncio.run(run())


def test_shutdown_quiesces_before_drain_and_all_callers_wait_for_one_close():
    async def run():
        supervisor = TaskSupervisor()
        events = []
        entered = asyncio.Event()
        release = asyncio.Event()
        runtime = ApplicationRuntime(
            supervisor, gui=True, stop_accepting=lambda: events.append("closed")
        )
        consumer = supervisor.start_critical("consumer", asyncio.Event().wait())

        async def drain():
            events.append("drain")
            entered.set()
            await release.wait()

        async def close():
            events.append(("resource", consumer.cancelled()))

        runtime.set_dictation_shutdown(drain)
        runtime.add_cleanup("resource", close)
        first = asyncio.create_task(runtime.shutdown())
        await asyncio.wait_for(entered.wait(), 1)
        assert events == ["closed", "drain"]
        assert not consumer.done()
        with pytest.raises(RuntimeError, match="accepting"):
            supervisor.start_critical("late", asyncio.sleep(0))
        second = asyncio.create_task(runtime.shutdown())
        await asyncio.sleep(0)
        assert not second.done()
        release.set()
        await asyncio.gather(first, second)
        await runtime.shutdown()
        assert events == ["closed", "drain", ("resource", True)]
        assert supervisor.primary_failure is None

    asyncio.run(run())


def test_one_deadline_limits_drain_and_slow_clients_without_skipping_other_cleanup(
    caplog,
):
    async def run():
        events = []
        supervisor = TaskSupervisor()
        runtime = ApplicationRuntime(supervisor, gui=True, stop_accepting=lambda: None)
        # The host deadline also includes logging and interpreter teardown.
        assert 0 < runtime.shutdown_budget <= 3.0 - 1.2
        runtime.shutdown_budget = 0.2

        async def hang():
            await asyncio.Future()

        async def release():
            events.append("released")

        runtime.set_dictation_shutdown(hang)
        runtime.add_cleanup("hung_client", hang)
        runtime.add_cleanup("ready_client", release)
        await asyncio.wait_for(runtime.shutdown(), 1)
        assert events == ["released"]
        assert "dictation" in caplog.text
        assert "hung_client" in caplog.text

    asyncio.run(run())


def test_cancelling_one_waiter_does_not_interrupt_shared_cleanup():
    async def run():
        supervisor = TaskSupervisor()
        runtime = ApplicationRuntime(supervisor, gui=True, stop_accepting=lambda: None)
        entered = asyncio.Event()
        release = asyncio.Event()
        completed = []

        async def close():
            entered.set()
            await release.wait()
            completed.append("closed")

        runtime.add_cleanup("client", close)
        waiter = asyncio.create_task(runtime.shutdown())
        await asyncio.wait_for(entered.wait(), 1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        await runtime.shutdown()
        assert completed == ["closed"]

    asyncio.run(run())


def test_slow_service_cancellation_does_not_block_last_cleanup(caplog):
    async def run():
        started = asyncio.Event()
        supervisor = TaskSupervisor()
        runtime = ApplicationRuntime(supervisor, gui=True, stop_accepting=lambda: None)
        runtime.shutdown_budget = 0.2
        events = []

        async def service():
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.Future()

        async def close():
            events.append("closed")

        worker = supervisor.start_critical("service", service())
        await started.wait()
        runtime.add_cleanup("client", close)
        await asyncio.wait_for(runtime.shutdown(), 1)
        assert "services" in caplog.text
        assert worker.cancelled()
        assert events == ["closed"]

    asyncio.run(run())
