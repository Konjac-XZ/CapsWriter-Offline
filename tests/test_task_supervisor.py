import asyncio

from src.infra.task_supervisor import ServiceHealth, TaskSupervisor


def test_critical_task_preserves_first_failure_and_stops_accepting():
    async def exercise():
        supervisor = TaskSupervisor()

        async def fail():
            raise ValueError("primary")

        async def fail_later():
            await asyncio.sleep(0.01)
            raise RuntimeError("secondary")

        supervisor.start_critical("first", fail())
        supervisor.start_critical("second", fail_later())
        failure = await asyncio.wait_for(supervisor.wait_for_fatal(), timeout=1.0)

        assert failure.task == "first"
        assert isinstance(failure.error, ValueError)
        assert supervisor.primary_failure is failure
        assert supervisor.accepting is False
        await asyncio.sleep(0)
        assert all(task.done() for task in tuple(supervisor._tasks.values()))
        await supervisor.shutdown()

    asyncio.run(exercise())


def test_critical_unexpected_return_is_a_failure():
    async def exercise():
        supervisor = TaskSupervisor()

        async def return_early():
            return None

        supervisor.start_critical("reader", return_early())
        failure = await asyncio.wait_for(supervisor.wait_for_fatal(), timeout=1.0)
        assert failure.task == "reader"
        assert "returned unexpectedly" in str(failure.error)
        await supervisor.shutdown()

    asyncio.run(exercise())


def test_restartable_uses_backoff_and_becomes_degraded_after_fifth_failure():
    async def exercise():
        events = []
        degraded = asyncio.Event()
        attempts = 0

        def receive(event):
            events.append(event)
            if event.state is ServiceHealth.DEGRADED:
                degraded.set()

        supervisor = TaskSupervisor(
            health_callback=receive,
            restart_delays=(0.001, 0.002, 0.004, 0.008, 0.03),
            recovery_seconds=10.0,
        )

        async def fail():
            nonlocal attempts
            attempts += 1
            raise RuntimeError(f"failure {attempts}")

        supervisor.start_restartable("watcher", fail)
        await asyncio.wait_for(degraded.wait(), timeout=1.0)
        retry_events = [
            event
            for event in events
            if event.state in {ServiceHealth.RESTARTING, ServiceHealth.DEGRADED}
        ]
        assert [event.next_delay_seconds for event in retry_events[:5]] == [
            0.001,
            0.002,
            0.004,
            0.008,
            0.03,
        ]
        assert retry_events[4].failure_count == 5
        await supervisor.shutdown()

    asyncio.run(exercise())


def test_restartable_reports_recovered_after_continuous_healthy_run():
    async def exercise():
        events = []
        recovered = asyncio.Event()
        release = asyncio.Event()
        attempts = 0

        def receive(event):
            events.append(event)
            if event.state is ServiceHealth.RECOVERED:
                recovered.set()

        supervisor = TaskSupervisor(
            health_callback=receive,
            restart_delays=(0.0,),
            recovery_seconds=0.02,
        )

        async def service():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient")
            await release.wait()

        supervisor.start_restartable("publisher", service)
        await asyncio.wait_for(recovered.wait(), timeout=1.0)
        assert events[-1].state is ServiceHealth.RECOVERED
        assert events[-1].failure_count == 0
        await supervisor.shutdown()
        assert events[-1].state is ServiceHealth.STOPPING

    asyncio.run(exercise())


def test_shutdown_cancellation_does_not_count_as_restart_failure():
    async def exercise():
        events = []
        started = asyncio.Event()
        supervisor = TaskSupervisor(health_callback=events.append)

        async def service():
            started.set()
            await asyncio.Event().wait()

        supervisor.start_restartable("idle", service)
        await started.wait()
        await supervisor.shutdown()

        assert [event.state for event in events] == [
            ServiceHealth.HEALTHY,
            ServiceHealth.STOPPING,
        ]
        assert events[-1].failure_count == 0

    asyncio.run(exercise())


def test_one_shot_failure_is_owned_and_observed(caplog):
    async def exercise():
        supervisor = TaskSupervisor()

        async def fail():
            raise RuntimeError("one shot failed")

        task = supervisor.start_one_shot("write-cache", fail())
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        assert "一次性任务执行失败 task=write-cache" in caplog.text
        assert "write-cache" not in supervisor._tasks
        await supervisor.shutdown()

    asyncio.run(exercise())


def test_restartable_captures_synchronous_factory_failure():
    async def exercise():
        restarted = asyncio.Event()
        calls = 0

        def factory():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("factory failed")

            async def wait_forever():
                restarted.set()
                await asyncio.Event().wait()

            return wait_forever()

        supervisor = TaskSupervisor(restart_delays=(0.0,))
        supervisor.start_restartable("factory", factory)
        await asyncio.wait_for(restarted.wait(), timeout=1.0)
        assert calls == 2
        await supervisor.shutdown()

    asyncio.run(exercise())


def test_critical_unexpected_cancel_is_visible_even_before_first_turn():
    async def run(before_start):
        supervisor = TaskSupervisor()

        async def cancel_self():
            raise asyncio.CancelledError

        consumer = supervisor.start_critical("consumer", cancel_self())
        if before_start:
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        assert supervisor.primary_failure is not None
        assert supervisor.primary_failure.task == "consumer"
        assert not supervisor.accepting
        await supervisor.shutdown()

    asyncio.run(run(True))
    asyncio.run(run(False))


def test_normal_shutdown_does_not_report_cancelled_consumer_as_fatal():
    async def run():
        supervisor = TaskSupervisor()
        supervisor.start_critical("consumer", asyncio.Event().wait())
        await supervisor.shutdown()
        assert supervisor.primary_failure is None

    asyncio.run(run())
