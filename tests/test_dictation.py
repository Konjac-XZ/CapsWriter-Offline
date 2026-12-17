import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from src.pipeline.dictation import (
    DeliveryOutcome,
    DictationSession,
    DictationTask,
    Phase,
)
from src.pipeline.transcription_state import TranscriptionTaskMachine
from src.provider.domain import TranscriptionResult, TranscriptionTiming
from src.transcribe.events import RecordingMode, TranscriptionFinalEvent


@pytest.mark.parametrize("sender_first", [False, True])
def test_slot_requires_both_archive_cleanup_and_delivery(sender_first):
    session = DictationSession()
    job = session.claim(RecordingMode.TRANSLATE)
    assert job is not None
    assert session.busy and session.transcribing
    assert job.phase is Phase.RECORDING
    job.start_recognition()
    assert job.phase is Phase.RECOGNIZING
    first, second = session.finish_sender, session.finish_result
    if not sender_first:
        first, second = second, first
    first(job)
    first(job)
    assert session.busy
    assert session.transcribing is not sender_first
    assert session.claim(RecordingMode.POLISH, retry=True) is None
    second(job)
    assert not session.busy
    assert session.owner_id == job.task_id
    newer = session.claim(RecordingMode.POLISH, retry=True)
    assert newer is not None and newer.phase is Phase.RECOGNIZING
    assert newer.task_id != job.task_id
    job.request_cancel()
    session.finish_sender(job)
    session.finish_result(job)
    session.abort_start(job)
    assert session.current is newer and not newer.cancelled
    session.abort_start(newer)
    assert not session.busy


def test_keyboard_and_retry_cannot_claim_same_slot():
    session = DictationSession()
    barrier = Barrier(2)

    def start(retry):
        barrier.wait(timeout=5)
        return session.claim(RecordingMode.POLISH, retry=retry)

    with ThreadPoolExecutor(2) as workers:
        winners = [t for t in workers.map(start, [False, True]) if t]
    assert winners == [session.current]
    job = winners[0]
    job.request_cancel()
    assert job.cancelled


@pytest.mark.parametrize("outcome", list(DeliveryOutcome))
def test_delivery_is_irreversible_and_only_keeps_recoverable_text(outcome):
    job = DictationTask("owner", RecordingMode.TRANSLATE)
    with pytest.raises(RuntimeError):
        job.start_delivery()
    job.start_recognition()
    job.start_processing(Phase.TRANSLATING)
    with pytest.raises(RuntimeError):
        job.start_processing(Phase.POLISHING)
    job.start_delivery()
    job.resolve_delivery(outcome, "result")
    assert job.delivery is outcome
    if outcome is DeliveryOutcome.CANCELLED:
        assert job.phase is Phase.CANCELLED and not job.final_text
    else:
        assert job.final_text == "result"
        confirmed = outcome in (
            DeliveryOutcome.COMMITTED,
            DeliveryOutcome.FALLBACK_PASTED,
        )
        assert job.phase is (Phase.DELIVERED if confirmed else Phase.UNCONFIRMED)
    with pytest.raises(RuntimeError):
        job.resolve_delivery(DeliveryOutcome.COMMITTED, "duplicate")
    with pytest.raises(RuntimeError):
        job.finish_without_output(Phase.FAILED)
    assert job.delivery is outcome


def test_interrupted_terminal_enqueue_can_still_report_cancellation():
    from src.provider.domain import CancellationReason
    from src.transcribe.events import TranscriptionCancelledEvent

    async def run():
        queue = asyncio.Queue(maxsize=1)
        queue.put_nowait("blocking")
        machine = TranscriptionTaskMachine(
            DictationTask("task", RecordingMode.POLISH), queue
        )
        await machine.begin()
        timing = TranscriptionTiming(0, 1, 2)
        publish = asyncio.create_task(
            machine.emit_result(TranscriptionResult.success("lost", timing))
        )
        await asyncio.sleep(0)
        publish.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publish
        assert not machine.terminal
        assert not machine.job.asr_text
        queue.get_nowait()
        assert await machine.cancel(CancellationReason.USER_ABORT, timing)
        assert isinstance(queue.get_nowait(), TranscriptionCancelledEvent)

    asyncio.run(run())


def test_asr_terminal_is_not_dictation_terminal():
    async def run():
        session = DictationSession()
        job = session.claim(RecordingMode.TRANSLATE, retry=True)
        assert job
        queue = asyncio.Queue()
        machine = TranscriptionTaskMachine(job, queue)
        assert machine.job is job
        assert machine.task_id == job.task_id
        await machine.begin()
        result = TranscriptionResult.success("raw", TranscriptionTiming(0, 1, 2))
        assert await machine.emit_result(result)
        assert not await machine.emit_result(result)
        event = queue.get_nowait()
        assert isinstance(event, TranscriptionFinalEvent)
        assert event.recording_mode is job.mode is RecordingMode.TRANSLATE
        assert machine.terminal and session.busy
        assert job.asr_text == "raw" and job.phase is Phase.RECOGNIZING
        assert queue.empty()

    asyncio.run(run())


def test_cancel_work_interrupts_only_owned_workers_and_preserves_cleanup():
    async def run():
        job = DictationTask("job", RecordingMode.POLISH)
        cleaning = asyncio.Event()
        release = asyncio.Event()
        archive = asyncio.create_task(release.wait())

        async def request():
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()

        job.archive = archive
        worker = job.sender = asyncio.create_task(request())
        await asyncio.sleep(0)
        try:
            await asyncio.to_thread(job.cancel_work)
            await asyncio.wait_for(cleaning.wait(), 1)
            assert job.cancelled
            job.cancel_work()
            await asyncio.sleep(0)
            assert worker.cancelling() == 1 and not worker.done()
            assert not archive.cancelling()
        finally:
            release.set()
            if not worker.cancelling():
                worker.cancel()
            await asyncio.gather(worker, archive, return_exceptions=True)
        assert worker.cancelled() and archive.result()

    asyncio.run(run())


def test_delayed_cancellation_skips_sender_after_ownership_transfer():
    async def run():
        job = DictationTask("one", RecordingMode.POLISH)
        worker = job.sender = asyncio.create_task(asyncio.sleep(0, result=42))
        job.cancel_work()
        job.sender = None
        assert await worker == 42
        assert job.cancelled

    asyncio.run(run())
