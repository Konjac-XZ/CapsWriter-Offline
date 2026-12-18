"""Two recognition passes share one recording and one terminal event."""

import asyncio
import time
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.audio import send_audio
from src.audio.events import (
    AudioChunk,
    RecordingFinished,
    RecordingOptions,
    RecordingStarted,
)
from src.audio.upload import EncodedAudio
from src.infra.config import config
from src.provider.domain import (
    CancellationReason,
    InputMode,
    ModelRef,
    ResolvedModel,
    RevisionStability,
    TranscriptionResult,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.provider.provider_config import provider_manager
from src.provider.provider_settings import get_resolved_model
from src.transcribe import live, file_submission
from src.transcribe.contracts import RecognitionContext
from src.transcribe.events import (
    RecordingMode,
    TranscriptionCancelledEvent,
    TranscriptionFinalEvent,
    TranscriptionRevisionEvent,
)


@pytest.mark.parametrize(
    "case",
    ["success", "empty", "exception", "cancelled", "abort", "stream_failed", "plain"],
)
def test_hybrid_dictation(monkeypatch, channels, case):
    realtime = ResolvedModel(
        ModelRef("other-provider", "dual"),
        "Provider",
        "openai",
        "Dual",
        "stream-model",
        InputMode.LIVE_AUDIO,
        frozenset(InputMode),
        True,
        {"sample_rate": 16000},
        final_redecode=case != "plain",
    )
    file = replace(
        realtime,
        input_mode=InputMode.FILE_UPLOAD,
        upstream_model="file-model",
        settings={"sample_rate": 24000},
        final_redecode=None,
    )
    resolve = Mock(side_effect=lambda *args: file if args else realtime)
    monkeypatch.setattr(provider_manager, "resolve_model", resolve)
    monkeypatch.setattr(config, "threshold", 0)
    monkeypatch.setattr(config, "save_audio", False)
    monkeypatch.setattr(send_audio, "get_tsf_speech_tip_bridge", Mock())
    monkeypatch.setattr(send_audio, "should_polish_text", lambda text: False)
    monkeypatch.setattr(live, "prefetch_request_context", AsyncMock(return_value=None))
    for module in (live, file_submission):
        monkeypatch.setattr(
            module, "build_recognition_context", lambda _: RecognitionContext()
        )
    monkeypatch.setattr(
        file_submission, "context_capture_policy_for_model", lambda _: None
    )
    provider = Mock()
    provider.context_capture_policy.return_value = None
    monkeypatch.setattr(live, "prepare_provider_runtime", lambda _: provider)
    stream = AsyncMock()
    provider.create_bound_streaming_session.return_value = stream
    timing = TranscriptionTiming(1, 2, 3)
    job = channels.dictation.claim(RecordingMode.POLISH)
    assert job is not None
    ticks = []

    async def show(*texts):
        sink = provider.create_bound_streaming_session.call_args.kwargs["revision_sink"]
        for text in texts:
            await sink(TranscriptionRevision(text, RevisionStability.REVISABLE, 2.5))

    async def send(data):
        await show("初", "初", "修订", "初稿")
        ticks.append((job.first_text_tick, job.asr_submitted_tick))

    async def finish():
        await show("初稿迟到")
        if case == "stream_failed":
            return TranscriptionResult.empty(timing)
        return TranscriptionResult.success("实时全文", timing)

    stream.send_audio.side_effect = send
    stream.finish.side_effect = finish
    observed = []

    async def archive(**kwargs):
        observed.append((get_resolved_model(), len(kwargs["audio_concat"])))
        return EncodedAudio(b"full", "audio/mpeg", 1, 24000, 1)

    monkeypatch.setattr(send_audio, "prepare_and_archive_recording", archive)
    submit = AsyncMock(return_value=TranscriptionResult.success("独立终稿", timing))
    if case == "exception":
        submit.side_effect = RuntimeError("file transport unavailable")
    if case == "empty":
        submit.return_value = TranscriptionResult.empty(timing)
    if case == "cancelled":
        submit.return_value = TranscriptionResult.cancelled(
            CancellationReason.USER_ABORT, timing
        )
    if case == "abort":

        async def abort(*args, **kwargs):
            job.request_cancel()
            return TranscriptionResult.success("不应交付", timing)

        submit.side_effect = abort
    monkeypatch.setattr(file_submission, "transcribe_audio", submit)
    start = time.time() - 2
    for event in (
        RecordingStarted(job.task_id, start, RecordingOptions(True, auto_speed=1.5)),
        AudioChunk(job.task_id, start + 1, np.ones((48000, 1), dtype=np.float32)),
        RecordingFinished(job.task_id, start + 1),
    ):
        job.audio_events.put_nowait(event)
    asyncio.run(send_audio.send_audio(job=job, channels=channels))
    events = []
    while not channels.queue_out.empty():
        events.append(channels.queue_out.get_nowait())
    assert all(isinstance(event, TranscriptionRevisionEvent) for event in events[:-1])
    terminal = events[-1]
    if case == "plain":
        assert observed == [(realtime, 48000)]
        assert terminal.text == "实时全文"
        submit.assert_not_called()
        assert any(event.revision.text == "修订" for event in events[:-1])
        return
    assert observed == [(file, 48000)]
    assert [event.revision.text for event in events[:-1]] == ["初", "初稿"]
    assert all(
        event.revision.stability is RevisionStability.APPEND_ONLY
        for event in events[:-1]
    )
    assert ticks == [(job.first_text_tick, job.asr_submitted_tick)]
    resolve.assert_any_call(realtime.ref, InputMode.FILE_UPLOAD)
    submit.assert_awaited_once()
    assert submit.call_args.kwargs["revision_sink"] is None
    assert submit.call_args.kwargs["resolved_model"] is file
    assert submit.call_args.args[0].getvalue() == b"full"
    assert submit.call_args.args[5] == 1
    if case in ("cancelled", "abort"):
        assert isinstance(terminal, TranscriptionCancelledEvent)
        return
    assert isinstance(terminal, TranscriptionFinalEvent)
    assert terminal.first_text_at == 2.5
    if case in ("empty", "exception"):
        assert terminal.text == "实时全文"
    else:
        assert terminal.text == "独立终稿"
        assert terminal.model["final_redecode"]
        assert not terminal.model["fell_back"]
        assert terminal.model["requested_input_mode"] == "live_audio"
        assert terminal.model["completed_input_mode"] == "file_upload"
