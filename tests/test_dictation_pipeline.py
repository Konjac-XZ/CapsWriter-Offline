import asyncio
import time
from unittest.mock import AsyncMock

import numpy as np
import pytest

from src.audio import retry_cache, send_audio
from src.gui_api import service
from src.infra.cosmic import Cosmic
from src.pipeline import final_text
from src.pipeline import recv_result as pipeline
from src.pipeline.dictation import DeliveryOutcome, Phase
from src.provider.domain import TranscriptionResult, TranscriptionTiming
from src.transcribe.events import RecordingMode, TranscriptionFinalEvent
from tests.test_tsf_pipeline_integration import FakeBridge


def final(task_id, text, mode=RecordingMode.POLISH):
    now = time.time()
    return TranscriptionFinalEvent(
        task_id=task_id,
        text=text,
        recording_mode=mode,
        timing=TranscriptionTiming(now - 1, now, now),
    )


def test_only_owner_may_deliver_and_publish(monkeypatch):
    session = Cosmic.dictation
    job = session.claim(RecordingMode.TRANSLATE)
    assert job
    bridge = FakeBridge()
    releases = []
    monkeypatch.setattr(bridge, "release_input_target", releases.append, raising=False)
    monkeypatch.setattr(pipeline, "get_tsf_speech_tip_bridge", lambda: bridge)
    monkeypatch.setattr(final_text, "should_polish_text", lambda _: True)
    monkeypatch.setattr(pipeline, "record_input_characters", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "record_finalized_text", pytest.fail)
    monkeypatch.setattr(pipeline, "type_result", pytest.fail)
    monkeypatch.setattr("src.keyboard.play_music.play_completion_sound", lambda: None)
    monkeypatch.setattr(pipeline.Config, "save_markdown", False)
    phases = []

    async def polish(text, **kwargs):
        phases.append((job.phase, job.processor is asyncio.current_task(), text))
        return "polished"

    async def translate(text, **kwargs):
        phases.append((job.phase, job.processor is asyncio.current_task(), text))
        return "translated"

    monkeypatch.setattr(final_text, "polish_text", polish)
    monkeypatch.setattr(final_text, "translate_text", translate)

    async def run():
        queue = asyncio.Queue()
        monkeypatch.setattr(Cosmic, "queue_out", queue, raising=False)
        archive_started = asyncio.Event()
        finish_archive = asyncio.Event()

        async def archive(**kwargs):
            assert kwargs["job"] is job
            archive_started.set()
            await finish_archive.wait()

        now = time.time()
        stream = AsyncMock()
        stream.finish.return_value = TranscriptionResult.success(
            "raw", TranscriptionTiming(now - 1, now, now)
        )
        recording = send_audio.CapturedRecording(
            audio=np.zeros(16000, dtype=np.float32),
            duration=1,
            started_at=now - 1,
            stopped_at=now,
            finish_received_at=now,
            options=send_audio.RecordingOptions(trim_long_pauses=False),
            model=None,
            streaming_session=stream,
        )
        monkeypatch.setattr(
            send_audio, "_gather_audio_once", AsyncMock(return_value=recording)
        )
        monkeypatch.setattr(send_audio, "_prepare_and_archive_recording", archive)
        monkeypatch.setattr(send_audio, "should_polish_text", lambda _: True)
        queue.put_nowait(final("old", "ignore"))
        consumer = asyncio.create_task(pipeline.recv_result())
        sender = asyncio.create_task(send_audio.send_audio(job=job))
        try:
            await asyncio.wait_for(archive_started.wait(), 2)
            await asyncio.wait_for(queue.join(), 2)
            assert job.result_done and session.busy and not sender.done()
            queue.put_nowait(final(job.task_id, "duplicate", job.mode))
            await asyncio.wait_for(queue.join(), 2)
        finally:
            finish_archive.set()
            await asyncio.wait_for(sender, 2)
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer

    asyncio.run(run())
    assert phases == [
        (Phase.POLISHING, True, "raw"),
        (Phase.TRANSLATING, True, "polished"),
    ]
    assert (job.asr_text, job.polished_text, job.translated_text) == (
        "raw",
        "polished",
        "translated",
    )
    assert job.phase is Phase.DELIVERED and job.delivery is DeliveryOutcome.COMMITTED
    assert job.processor is None
    assert releases == [job.task_id]
    assert bridge.commits == [(job.task_id, "translated")]
    assert session.latest.text == job.final_text == "translated"
    assert not session.busy


@pytest.mark.parametrize("reject", [False, True])
def test_retry_never_started_releases_slot(monkeypatch, tmp_path, reject):
    from src.audio.retry_request import start_retry

    recording = retry_cache.RetryRecording(tmp_path / "test.wav", RecordingMode.POLISH)
    monkeypatch.setattr(retry_cache, "get_latest_recording", lambda: recording)
    monkeypatch.setattr(Cosmic, "on", False)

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
    monkeypatch.setattr(Cosmic, "on", False)
    recording = retry_cache.RetryRecording(
        tmp_path / "test.wav", RecordingMode.TRANSLATE
    )
    monkeypatch.setattr(retry_cache, "get_latest_recording", lambda: recording)
    calls = []

    async def retry(audio, *, job):
        calls.append((audio, job))
        session.finish_sender(job)

    monkeypatch.setattr(send_audio, "retry_latest_audio", retry)

    async def run():
        assert await service._dispatch_command("retry_latest", {}) == {"accepted": True}
        job = session.current
        assert job and job.mode is RecordingMode.TRANSLATE and job.retry
        with pytest.raises(RuntimeError):
            await service._dispatch_command("retry_latest", {})
        await asyncio.sleep(0)
        assert calls == [(recording, job)]
        assert session.busy and not session.transcribing
        with pytest.raises(RuntimeError):
            await service._dispatch_command("retry_latest", {})
        session.finish_result(job)
        assert not session.busy

    asyncio.run(run())
