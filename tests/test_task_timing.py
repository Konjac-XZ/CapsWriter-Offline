"""A wall-clock correction must not shorten or lengthen local dictation stages."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.audio import collection, recording
from src.pipeline import final_text, transcription_state
from src.pipeline.dictation import DictationTask
from src.provider.domain import (
    RevisionStability,
    TranscriptionResult,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.transcribe.events import RecordingMode


@pytest.mark.parametrize(
    "wall_end, duration, accepted", [(1, 1, True), (99999, 0.05, False)]
)
def test_capture_threshold_uses_boundary_ticks(
    monkeypatch, channels, wall_end, duration, accepted
):
    async def run():
        job = DictationTask("a", RecordingMode.POLISH)
        clock = SimpleNamespace(monotonic=lambda: 10 + duration, time=lambda: wall_end)
        monkeypatch.setattr(recording, "time", clock)
        monkeypatch.setattr(collection, "time", clock)
        monkeypatch.setattr(collection.Config, "threshold", 0.3)
        capture = channels.capture
        capture.begin(job, 100, loop=asyncio.get_running_loop(), started_tick=10)
        capture.push(np.zeros((480, 1), dtype=np.float32), wall_end)
        capture.finish(job.task_id, wall_end)
        start = await job.audio_events.get()
        assert isinstance(start, collection.RecordingStarted)
        buffer = collection._RecordingBuffer(job, start)
        monkeypatch.setattr(buffer, "copy", SimpleNamespace(write=AsyncMock()))
        end, _ = await collection._read_blocks(job.audio_events, buffer)
        assert isinstance(end, collection.RecordingFinished) == accepted
        assert bool(buffer.duration) == accepted
        assert end.time == wall_end
        assert job.metrics["recording_queue_delay_ms"] == 0

    asyncio.run(run())


def test_delivery_preserves_earlier_stage_metrics(monkeypatch, channels):
    from tests.support.dictation import DictationHarness

    async def run():
        async with DictationHarness(monkeypatch, channels) as h:
            job = h.start(RecordingMode.TRANSLATE)
            job.metrics["asr_context_wait_ms"] = 17.0
            job.recording_stopped_tick = time.monotonic() - 1
            await h.finish()
            metrics = h.session.latest.metrics
            assert metrics["asr_context_wait_ms"] == 17.0
            delivery = metrics["delivery_elapsed_ms"]
            stop_to_delivery = metrics["stop_to_delivery_ms"]
            total = metrics["total_elapsed_ms"]
            assert delivery is not None and delivery >= 0
            assert stop_to_delivery is not None and total is not None
            assert stop_to_delivery >= total >= 1000

    asyncio.run(run())


def test_fallback_timing_uses_local_ticks_and_preserves_provider_timestamps(
    monkeypatch,
):
    async def run():
        job = DictationTask("b", RecordingMode.POLISH)
        queue = asyncio.Queue()
        machine = transcription_state.TranscriptionTaskMachine(job, queue)
        ticks = iter([1.0, 3.5, 4.0])
        monkeypatch.setattr(transcription_state, "monotonic", lambda: next(ticks))
        await machine.emit_live_revision(
            TranscriptionRevision("old", RevisionStability.REVISABLE, 55)
        )
        await queue.get()
        await machine.begin_fallback()
        job.recording_stopped_tick = 2.0
        job.asr_submitted_tick = 3.0
        await machine.emit_revision(
            TranscriptionRevision("new", RevisionStability.REVISABLE, 45)
        )
        await queue.get()
        timing = TranscriptionTiming(10, 30, 9000)
        await machine.emit_result(
            TranscriptionResult.success("new", timing), audio_duration_seconds=2
        )
        event = await queue.get()
        assert event.first_text_at == 45
        processing = final_text.FinalText(job, event, Mock(), Mock())
        metrics = processing.metrics()
        assert metrics["transcription_speed_ratio"] == 2
        assert metrics["transcription_ttft_ms"] == 500
        log = Mock()
        monkeypatch.setattr(final_text, "log_event", log)
        monkeypatch.setattr(final_text, "time", SimpleNamespace(monotonic=lambda: 5))
        processing.polish_elapsed = 1.0
        processing._log_timing()
        assert log.call_args.args[3] == "总耗时：3.00s = 2.00s + 1.00s"
        assert log.call_args.kwargs["asr_elapsed_ms"] == 2000
        assert log.call_args.kwargs["total_elapsed_ms"] == 3000

        processing.translation_requested = True
        processing.translation = Mock(elapsed=0.25)
        processing.polish_elapsed = 0.75
        processing._log_timing()
        assert log.call_args.args[3] == "总耗时：3.00s = 2.00s + 0.75s + 0.25s"

    asyncio.run(run())


def test_wall_clock_rollback_does_not_invalidate_a_provider_result():
    from src.provider.domain import TranscriptionTiming

    assert TranscriptionTiming.from_wall_clock(10, 11, 12) == TranscriptionTiming(
        10, 11, 12
    )
    assert TranscriptionTiming.from_wall_clock(10, 11, 8) == TranscriptionTiming(
        8, None, 8
    )
    assert TranscriptionTiming.from_wall_clock(10, 9, 12) == TranscriptionTiming(
        10, None, 12
    )
    with pytest.raises(ValueError):
        TranscriptionTiming(10, 11, 8)
