import asyncio
import time

import pytest

from src.audio import retry_cache, send_audio
from src.gui_api import service
from src.infra.cosmic import Cosmic
from src.pipeline.dictation import DeliveryOutcome, Phase
from src.provider.domain import (
    RevisionStability,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.transcribe.events import (
    RecordingMode,
    TranscriptionFinalEvent,
    TranscriptionRevisionEvent,
)
from tests.support.dictation import DictationHarness


def final(task_id, text, mode=RecordingMode.POLISH):
    now = time.time()
    return TranscriptionFinalEvent(
        task_id=task_id,
        text=text,
        recording_mode=mode,
        timing=TranscriptionTiming(now - 1, now, now),
    )


def test_cancel_capture_drains_audio_boundary_before_next_dictation(monkeypatch):
    async def run():
        async with DictationHarness(monkeypatch) as h:
            first = h.start(RecordingMode.TRANSLATE, cancel_recording=True)
            await h.finish()
            assert first.phase is Phase.CANCELLED
            assert first.sender is first.archive is first.processor is None
            h.stream.send_audio.assert_awaited_once()
            h.stream.cancel.assert_awaited_once()
            h.stream.finish.assert_not_awaited()
            assert not h.archived and not h.phases
            assert not h.delivery.commits and not h.stats
            assert not h.session.busy

            second = h.start(RecordingMode.TRANSLATE)
            await h.finish()
            assert second.phase is Phase.DELIVERED
            assert h.archived == [second.task_id]
            assert h.delivery.cancels == [first.task_id]
            assert h.delivery.commits == [(second.task_id, "translated")]

    asyncio.run(run())


def test_cancelled_translation_keeps_previous_success_and_history(monkeypatch):
    async def run():
        async with DictationHarness(monkeypatch) as h:
            saved = h.start(RecordingMode.POLISH)
            await h.finish()
            assert saved.phase is Phase.DELIVERED
            previous = h.session.latest
            assert previous.text == "polished"

            h.translate.pause()
            abandoned = h.start(RecordingMode.TRANSLATE)
            await h.translate.wait()
            abandoned.request_cancel()
            h.translate.resume()
            await h.finish()
            assert abandoned.phase is Phase.CANCELLED
            assert h.session.latest is previous
            assert h.delivery.commits == [(saved.task_id, "polished")]
            assert h.delivery.cancels == [abandoned.task_id]
            assert h.stats == h.history == ["polished"]

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["asr", "polish", "translate"])
def test_cancelled_provider_result_cannot_reach_next_task(monkeypatch, stage):
    async def run():
        async with DictationHarness(monkeypatch) as h:
            blocked = getattr(h, stage)
            blocked.pause()
            first = h.start(RecordingMode.TRANSLATE)
            await blocked.wait()
            first.request_cancel()
            # Providers can still yield a result after cancellation.
            blocked.resume()
            await h.finish()
            assert first.phase is Phase.CANCELLED
            assert first.sender is first.processor is first.archive is None
            assert h.delivery.cancels == [first.task_id]
            assert not h.delivery.commits and not h.stats
            assert not h.session.latest.text
            assert not h.session.busy

            h.asr.pause()
            second = h.start(RecordingMode.TRANSLATE)
            await h.asr.wait()
            previews = list(h.delivery.revisions)
            await h.inject(
                TranscriptionRevisionEvent(
                    task_id=first.task_id,
                    revision=TranscriptionRevision("late", RevisionStability.REVISABLE),
                ),
                final(first.task_id, "stale", first.mode),
            )
            assert h.delivery.revisions == previews
            assert h.delivery.releases == [first.task_id]
            assert not h.delivery.commits and not h.stats
            assert h.session.current is second
            h.asr.resume()
            await h.finish()
            assert second.phase is Phase.DELIVERED
            assert h.delivery.commits == [(second.task_id, "translated")]
            assert h.delivery.releases == [first.task_id, second.task_id]
            assert h.stats == ["translated"]
            assert not h.history
            assert h.session.latest.text == "translated"
            assert not h.session.busy

    asyncio.run(run())


def test_only_owner_may_deliver_and_publish(monkeypatch):
    async def run():
        async with DictationHarness(monkeypatch) as h:
            h.archive.pause()
            job = h.start(RecordingMode.TRANSLATE)
            await h.inject(final("old", "ignore"))
            await h.archive.wait()
            await asyncio.wait_for(h.delivery.released.wait(), 2)
            assert (
                job.result_done and h.session.busy and h.sender and not h.sender.done()
            )
            await h.inject(final(job.task_id, "duplicate", job.mode))
            h.archive.resume()
            await h.finish()
            assert h.phases == [
                (Phase.POLISHING, True, "raw"),
                (Phase.TRANSLATING, True, "polished"),
            ]
            assert (job.asr_text, job.polished_text, job.translated_text) == (
                "raw",
                "polished",
                "translated",
            )
            assert (
                job.phase is Phase.DELIVERED
                and job.delivery is DeliveryOutcome.COMMITTED
            )
            assert job.processor is None
            assert h.delivery.releases == [job.task_id]
            assert h.delivery.commits == [(job.task_id, "translated")]
            assert h.session.latest.text == job.final_text == "translated"
            assert h.stats == ["translated"]
            assert not h.history
            assert not h.session.busy

    asyncio.run(run())


@pytest.mark.parametrize("reject", [False, True])
def test_retry_never_started_releases_slot(monkeypatch, tmp_path, reject):
    from src.audio.retry_request import start_retry

    recording = retry_cache.RetryRecording(tmp_path / "test.wav", RecordingMode.POLISH)
    monkeypatch.setattr(retry_cache, "get_latest_recording", lambda: recording)

    from src.infra.task_supervisor import TaskSupervisor

    async def run():
        if reject:
            supervisor = TaskSupervisor()
            await supervisor.shutdown()
            with pytest.raises(RuntimeError, match="no longer accepting"):
                start_retry("retry", supervisor=supervisor)
        else:
            task = start_retry("retry")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not Cosmic.dictation.busy
        assert Cosmic.dictation.claim(RecordingMode.POLISH)

    asyncio.run(run())


def test_retry_claim_is_synchronous_and_rejects_pending_delivery(monkeypatch, tmp_path):
    session = Cosmic.dictation
    recording = retry_cache.RetryRecording(
        tmp_path / "test.wav", RecordingMode.TRANSLATE
    )
    monkeypatch.setattr(retry_cache, "get_latest_recording", lambda: recording)
    calls = []
    completed = asyncio.Event()

    async def retry(audio, *, job):
        calls.append((audio, job))
        session.finish_sender(job)
        completed.set()

    monkeypatch.setattr(send_audio, "retry_latest_audio", retry)

    async def run():
        assert await service._dispatch_command("retry_latest", {}) == {"accepted": True}
        job = session.current
        assert job and job.mode is RecordingMode.TRANSLATE and job.retry
        with pytest.raises(RuntimeError):
            await service._dispatch_command("retry_latest", {})
        await asyncio.wait_for(completed.wait(), 2)
        assert calls == [(recording, job)]
        assert session.busy and not session.transcribing
        with pytest.raises(RuntimeError):
            await service._dispatch_command("retry_latest", {})
        session.finish_result(job)
        assert not session.busy

    asyncio.run(run())


def test_shutdown_is_not_swallowed_when_the_same_job_was_abandoned(monkeypatch):
    async def run():
        async with DictationHarness(monkeypatch) as h:
            h.polish.pause()
            job = h.start(RecordingMode.POLISH)
            await h.polish.wait()
            job.request_cancel()
            h.consumer.cancel()
            done, _ = await asyncio.wait({h.consumer}, timeout=0.5)
            assert done and h.consumer.cancelled()
            await h.finish()

    asyncio.run(run())
