import asyncio
import threading

from src.infra.async_submission import submit_coroutine_threadsafe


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
        assert "Async submission failed operation=test.detached" in caplog.text
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=1.0)
        loop.close()
