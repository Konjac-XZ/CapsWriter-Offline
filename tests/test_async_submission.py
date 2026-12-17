import asyncio
import threading

import pytest

from src.infra import async_submission
from src.infra.async_submission import submit_coroutine_threadsafe


def test_repeated_cancel_waits_for_real_worker_before_releasing_owner():
    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()
        completed = []

        async def write():
            entered.set()
            await release.wait()
            completed.append("write")

        async def close_after_write():
            try:
                await async_submission.wait_for_completion(asyncio.create_task(write()))
            finally:
                completed.append("close")

        owner = asyncio.create_task(close_after_write())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            for _ in range(3):
                owner.cancel()
                await asyncio.sleep(0)
                assert not owner.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await owner
        assert completed == ["write", "close"]

    asyncio.run(run())


def test_required_work_propagates_result_and_child_cancellation():
    async def run():
        result = asyncio.create_task(asyncio.sleep(0, result=42))
        assert await async_submission.wait_for_completion(result) == 42
        child = asyncio.create_task(asyncio.sleep(0))
        child.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(async_submission.wait_for_completion(child), 1)

    asyncio.run(run())


def test_submission_runs_on_foreign_loop_and_result_is_available():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    try:

        async def answer():
            return 42

        future = submit_coroutine_threadsafe(answer(), loop, operation="test.answer")
        assert future is not None
        assert future.result(timeout=1.0) == 42
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=1.0)
        loop.close()


def test_rejected_submission_closes_coroutine(caplog):
    loop = asyncio.new_event_loop()

    async def never_started():
        return None

    coroutine = never_started()
    future = submit_coroutine_threadsafe(coroutine, loop, operation="test.closed_loop")

    assert future is None
    assert coroutine.cr_frame is None
    assert "loop_unavailable" in caplog.text
    loop.close()


def test_detached_failure_is_consumed_and_logged(caplog):
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    try:

        async def fail():
            raise RuntimeError("detached failure")

        future = submit_coroutine_threadsafe(fail(), loop, operation="test.detached")
        assert future is not None
        try:
            future.result(timeout=1.0)
        except RuntimeError:
            pass
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result(timeout=1.0)
        assert "异步任务执行失败 operation=test.detached" in caplog.text
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=1.0)
        loop.close()


def test_warmup_cleanup_only_receives_one_cancel():
    from src.infra.transport_warmup import cancel_warmup_before_request

    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()
        closed = asyncio.Event()

        async def warmup():
            try:
                entered.set()
                await asyncio.Future()
            finally:
                await release.wait()
                closed.set()

        worker = asyncio.create_task(warmup())
        await entered.wait()
        try:
            await cancel_warmup_before_request(worker, stage="first")
            await cancel_warmup_before_request(worker, stage="finally")
            assert worker.cancelling() == 1
        finally:
            release.set()
            await asyncio.gather(worker, return_exceptions=True)
        assert closed.is_set()

    asyncio.run(run())
