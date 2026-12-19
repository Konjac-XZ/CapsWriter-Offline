import asyncio
import time

import pytest

from src.audio import retry_cache, send_audio
from src.gui_api import service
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


@pytest.mark.parametrize("late_ack", [False, True])
def test_burst_preview_binds_target_and_commits_once_without_polish(
    channels, monkeypatch, late_ack
):
    async def run():
        async with DictationHarness(monkeypatch, channels, polish=False) as h:
            job = h.session.claim(RecordingMode.POLISH)
            assert job is not None
            job.start_recognition()
            h.session.finish_sender(job)
            h.delivery.preview.pause()
            for i in range(1000):
                h.queue.put_nowait(
                    TranscriptionRevisionEvent(
                        job.task_id,
                        revision=TranscriptionRevision(
                            str(i), RevisionStability.REVISABLE
                        ),
                    )
                )
                if not i and late_ack:
                    await h.delivery.preview.wait()
            h.queue.put_nowait(final(job.task_id, "confirmed"))
            assert h.queue.qsize() <= 5
            h.delivery.preview.resume()
            await asyncio.wait_for(h.queue.join(), 2)
            assert h.delivery.revisions == [(job.task_id, "0")]
            assert h.delivery.commits == [(job.task_id, "confirmed")]
            assert h.history == ["confirmed"]

    asyncio.run(run())


def test_cancel_capture_drains_audio_boundary_before_next_dictation(
    channels, monkeypatch
):
    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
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


def test_cancelled_translation_keeps_previous_success_and_history(
    channels, monkeypatch
):
    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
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
def test_cancelled_provider_result_cannot_reach_next_task(channels, monkeypatch, stage):
    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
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


def test_only_owner_may_deliver_and_publish(channels, monkeypatch):
    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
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
def test_retry_never_started_releases_slot(channels, monkeypatch, tmp_path, reject):
    from src.audio.retry_request import start_retry

    recording = retry_cache.RetryRecording(tmp_path / "test.wav", RecordingMode.POLISH)
    monkeypatch.setattr(retry_cache, "get_latest_recording", lambda: recording)

    from src.infra.task_supervisor import TaskSupervisor

    async def run():
        if reject:
            supervisor = TaskSupervisor()
            await supervisor.shutdown()
            with pytest.raises(RuntimeError, match="no longer accepting"):
                start_retry("retry", channels=channels, supervisor=supervisor)
        else:
            task = start_retry("retry", channels=channels)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not channels.dictation.busy
        assert channels.dictation.claim(RecordingMode.POLISH)

    asyncio.run(run())


def test_retry_claim_is_synchronous_and_rejects_pending_delivery(
    channels, monkeypatch, tmp_path
):
    session = channels.dictation
    recording = retry_cache.RetryRecording(
        tmp_path / "test.wav", RecordingMode.TRANSLATE
    )
    monkeypatch.setattr(retry_cache, "get_latest_recording", lambda: recording)
    calls = []
    completed = asyncio.Event()

    async def retry(audio, *, job, channels):
        calls.append((audio, job))
        session.finish_sender(job)
        completed.set()

    monkeypatch.setattr(send_audio, "retry_latest_audio", retry)

    async def run():
        assert await service._dispatch_command(channels, "retry_latest", {}) == {
            "accepted": True
        }
        job = session.current
        assert job and job.mode is RecordingMode.TRANSLATE and job.retry
        with pytest.raises(RuntimeError):
            await service._dispatch_command(channels, "retry_latest", {})
        await asyncio.wait_for(completed.wait(), 2)
        assert calls == [(recording, job)]
        assert session.busy and not session.transcribing
        with pytest.raises(RuntimeError):
            await service._dispatch_command(channels, "retry_latest", {})
        session.finish_result(job)
        assert not session.busy

    asyncio.run(run())


def test_shutdown_is_not_swallowed_when_the_same_job_was_abandoned(
    channels, monkeypatch
):
    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
            h.polish.pause()
            job = h.start(RecordingMode.POLISH)
            await h.polish.wait()
            job.request_cancel()
            h.consumer.cancel()
            done, _ = await asyncio.wait({h.consumer}, timeout=0.5)
            assert done and h.consumer.cancelled()
            await h.finish()

    asyncio.run(run())


def test_failed_export_still_delivers_and_retries_the_new_recording(
    channels, monkeypatch, tmp_path
):
    from src.audio import recording_archive, recording_copy
    from src.audio.upload import EncodedAudio

    async def encode(pcm):
        assert pcm.shape == (48000, 1)
        return EncodedAudio(b"complete", "audio/mpeg", 0.1, 48000, 1)

    def fail_close(_writer):
        raise OSError("export volume full")

    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
            monkeypatch.setattr(retry_cache, "RECORDINGS_DIR", tmp_path / "archive")
            monkeypatch.setattr(
                retry_cache, "_schedule_recording_retention", lambda _: None
            )
            monkeypatch.setattr(recording_archive, "encode_audio", encode)
            monkeypatch.setattr(
                send_audio,
                "prepare_and_archive_recording",
                recording_archive.prepare_and_archive_recording,
            )
            first = h.start(RecordingMode.POLISH)
            await h.finish()
            assert retry_cache.get_latest_audio_path() == first.recording_path
            assert first.recording_path is not None

            partial = tmp_path / "partial.wav"
            partial.write_bytes(b"partial")
            monkeypatch.setattr(recording_copy.Config, "save_audio", True)
            monkeypatch.setattr(
                recording_copy, "create_file", lambda *_: (partial, object())
            )
            monkeypatch.setattr(recording_copy, "write_file", lambda *_: None)
            monkeypatch.setattr(recording_copy, "finish_file", fail_close)
            second = h.start(RecordingMode.TRANSLATE)
            await h.finish()
            assert second.phase is Phase.DELIVERED
            assert second.saved_audio_path is None and not partial.exists()
            assert second.recording_path != first.recording_path
            latest = retry_cache.get_latest_recording()
            assert latest is not None
            assert latest.path == second.recording_path
            assert latest.mode is RecordingMode.TRANSLATE
            assert latest.path.read_bytes() == b"complete"

    asyncio.run(run())


def test_late_final_result_releases_its_own_preparation(channels, monkeypatch):
    from dataclasses import replace

    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
            context = asyncio.create_task(asyncio.sleep(60))
            warmup = asyncio.create_task(asyncio.sleep(60))
            try:
                await h.inject(
                    replace(
                        final("expired", "stale"),
                        polish_warmup_task=warmup,
                        polish_prefetch_task=context,
                    )
                )
                await asyncio.sleep(0)
                assert context.cancelled() and warmup.cancelled()
                assert not h.stats and not h.delivery.commits
            finally:
                for task in (warmup, context):
                    task.cancel()
                await asyncio.gather(warmup, context, return_exceptions=True)

    asyncio.run(run())


def test_shutdown_drains_archival_after_delivery_and_closes_admission(
    channels, monkeypatch
):
    from src.pipeline.shutdown import shutdown_dictation

    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
            h.archive.pause()
            job = h.start(RecordingMode.TRANSLATE)
            await h.archive.wait()
            await asyncio.wait_for(h.delivery.released.wait(), 2)
            closing = asyncio.create_task(shutdown_dictation(h.consumer, channels))
            try:
                await asyncio.sleep(0)
                assert not closing.done() and h.session.busy
                assert job.archive is not None and not job.archive.cancelling()
            finally:
                h.archive.resume()
                await asyncio.wait_for(closing, 2)
            assert h.sender is not None and h.sender.done()
            assert h.session.latest.text == "translated"
            assert job.phase is Phase.DELIVERED
            assert not h.session.busy
            for retry in (False, True):
                assert h.session.claim(RecordingMode.POLISH, retry=retry) is None

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["asr", "polish", "translate"])
def test_shutdown_interrupts_blocked_request_before_stopping_consumer(
    channels, monkeypatch, stage
):
    from src.pipeline.shutdown import shutdown_dictation

    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
            gate = getattr(h, stage)
            gate.pause()
            job = h.start(RecordingMode.TRANSLATE)
            await gate.wait()
            await asyncio.wait_for(shutdown_dictation(h.consumer, channels), 2)
            assert job.phase is Phase.CANCELLED and job.result_done
            assert job.sender is job.archive is job.processor is None
            assert not h.consumer.done() and not h.session.busy
            assert not h.delivery.commits and not h.stats
            assert h.delivery.releases == [job.task_id]

    asyncio.run(run())


def test_shutdown_covers_retry_before_its_first_turn(channels, monkeypatch, tmp_path):
    from src.audio.retry_request import start_retry
    from src.pipeline.shutdown import shutdown_dictation

    recording = retry_cache.RetryRecording(tmp_path / "test.wav", RecordingMode.POLISH)
    monkeypatch.setattr(retry_cache, "get_latest_recording", lambda: recording)

    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
            retry = start_retry("retry", channels=channels)
            job = h.session.current
            assert job is not None and job.sender is None
            async with asyncio.timeout(2):
                await shutdown_dictation(h.consumer, channels)
            assert retry.done() and job.phase is Phase.CANCELLED
            assert not h.session.busy and not h.delivery.commits

    asyncio.run(run())


@pytest.mark.parametrize("stop_fails", [False, True])
def test_shutdown_reclaims_final_event_if_consumer_is_gone(
    channels, monkeypatch, caplog, stop_fails
):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from src.pipeline.shutdown import shutdown_dictation

    stop = AsyncMock(side_effect=OSError("device disconnected") if stop_fails else None)
    monkeypatch.setattr("src.pipeline.shutdown.stop_recording", stop)

    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
            h.consumer.cancel()
            await asyncio.gather(h.consumer, return_exceptions=True)
            job = h.session.claim(RecordingMode.POLISH, retry=True)
            assert job is not None
            context = asyncio.create_task(asyncio.sleep(60))
            h.queue.put_nowait(
                replace(final(job.task_id, "queued"), polish_prefetch_task=context)
            )
            h.session.finish_sender(job)
            await asyncio.wait_for(shutdown_dictation(h.consumer, channels), 2)
            assert context.cancelled() and job.phase is Phase.CANCELLED
            assert not h.session.busy and not h.stats
            await asyncio.wait_for(h.queue.join(), 1)
            stop.assert_awaited_once()
            if stop_fails:
                assert "device disconnected" in caplog.text

    asyncio.run(run())
