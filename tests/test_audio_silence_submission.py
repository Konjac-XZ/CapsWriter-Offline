import asyncio
import io
import threading
import time
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.audio import collection, recording_archive, retry_cache, send_audio
from src.audio import upload as audio_upload
from src.audio.events import RecordingOptions
from src.audio.silence import DetectionStatus, PreparedAudio
from src.infra.config import config as Config
from src.pipeline.dictation import DictationTask
from src.pipeline.transcription_state import TranscriptionTaskMachine
from src.provider.domain import (
    InputMode,
    ModelRef,
    ResolvedModel,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.transcribe import file_submission
from src.transcribe.contracts import RecognitionContext
from src.transcribe.events import (
    RecordingMode,
    TranscriptionCancelledEvent,
    TranscriptionEmptyEvent,
    TranscriptionFailureEvent,
    TranscriptionFinalEvent,
)

ORIGINAL_SUBMIT = send_audio._submit_payload


async def run_recording(channels, mode=RecordingMode.POLISH):
    job = channels.dictation.claim(mode)
    assert job
    await send_audio.send_audio(channels=channels, job=job)


async def retry_latest(channels):
    from src.audio.retry_request import start_retry

    await start_retry("test-retry", channels=channels)


def model(live=False):
    return ResolvedModel(
        ModelRef("silence-test", "test"),
        "test",
        "openai",
        "test",
        "test",
        InputMode.LIVE_AUDIO if live else InputMode.FILE_UPLOAD,
        frozenset({InputMode.FILE_UPLOAD, InputMode.LIVE_AUDIO}),
        False,
        {"sample_rate": 16000},
    )


def analysis(audio, status=DetectionStatus.SPEECH, shortened=False):
    output = audio[:48000] if shortened else audio
    return PreparedAudio(
        status,
        output,
        48000,
        ((0, len(output)),),
        len(audio) / 48000,
        len(output) / 48000,
        12.0,
    )


@pytest.fixture
def setup_recording(channels, monkeypatch, tmp_path):
    monkeypatch.setattr(retry_cache, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(retry_cache, "RETRY_AUDIO_DIR", tmp_path / "legacy")
    # Keep upload fixtures independent of settings changed in the running app.
    monkeypatch.setattr(Config, "auto_speed", 1.0)
    monkeypatch.setattr(Config, "long_pause_ms", 1000)
    monkeypatch.setattr(Config, "speech_pad_ms", 150)
    monkeypatch.setattr(Config, "boundary_silence_ms", 100)
    audio = np.zeros((48000 * 6, 1), dtype=np.float32)
    now = time.time()
    bound = model()
    monkeypatch.setattr(channels, "queue_out", asyncio.Queue(), raising=False)
    monkeypatch.setattr(send_audio, "get_tsf_speech_tip_bridge", lambda: Mock())
    gather = AsyncMock(
        return_value=collection.CapturedRecording(
            audio=audio,
            duration=6.0,
            started_at=now - 6,
            stopped_at=now,
            finish_received_at=now,
            model=bound,
            options=RecordingOptions(Config.trim_long_pauses),
        )
    )
    monkeypatch.setattr(send_audio, "gather_audio_once", gather)
    monkeypatch.setattr(
        audio_upload, "preprocess_audio", lambda samples: (samples, 48000)
    )

    async def encode(samples, _rate):
        return (
            io.BytesIO(b"full" if len(samples) == len(audio) else b"short"),
            "audio/mpeg",
            1.0,
            16000,
            1,
        )

    encoder = AsyncMock(side_effect=encode)
    archive = Mock()

    async def complete(**kwargs):
        return await kwargs["machine"].emit_result(
            TranscriptionResult.success("ok", TranscriptionTiming(1, 2, 3))
        )

    submit = AsyncMock(side_effect=complete)
    detector = Mock(return_value=analysis(audio))
    monkeypatch.setattr(audio_upload, "make_audio_payload", encoder)
    monkeypatch.setattr(audio_upload, "payload_duration_seconds", lambda *_: 1.0)
    monkeypatch.setattr(recording_archive, "write_recording_archive", archive)
    monkeypatch.setattr(send_audio, "_submit_payload", submit)
    monkeypatch.setattr(audio_upload, "prepare_audio", detector)
    return audio, bound, gather, encoder, archive, submit, detector


@pytest.mark.parametrize(
    "stage", ["before", "after", "interrupted", "error", "success"]
)
def test_retry_owns_sender_and_timed_out_context(
    channels, monkeypatch, tmp_path, stage
):
    from src.provider.provider_config import provider_manager

    audio_path = tmp_path / "original.wav"
    audio_path.write_bytes(b"test")
    recording = retry_cache.RetryRecording(audio_path, RecordingMode.TRANSLATE)
    monkeypatch.setattr(channels, "queue_out", asyncio.Queue(), raising=False)
    monkeypatch.setattr(send_audio, "get_tsf_speech_tip_bridge", Mock())
    monkeypatch.setattr(provider_manager, "resolve_model", model)
    monkeypatch.setattr(Config, "trim_long_pauses", False)
    monkeypatch.setattr(Config, "auto_speed", 1.0)
    monkeypatch.setattr(audio_upload, "decode_recording", lambda _: np.zeros(100))
    monkeypatch.setattr(
        file_submission,
        "context_capture_policy_for_model",
        lambda _: Mock(timeout_seconds=0),
    )
    monkeypatch.setattr(
        file_submission, "build_recognition_context", lambda _: RecognitionContext()
    )
    monkeypatch.setattr(file_submission, "build_recognition_options", Mock())
    monkeypatch.setattr(send_audio, "should_polish_text", lambda _: True)

    async def scenario():
        contexts = []
        job = channels.dictation.claim(recording.mode, retry=True)
        assert job is not None
        if stage == "before":
            job.request_cancel()

        async def prefetch(_):
            contexts.append(asyncio.current_task())
            await asyncio.Event().wait()

        async def asr(*args, **kwargs):
            await asyncio.sleep(0)
            assert job.sender is asyncio.current_task()
            if stage == "error":
                raise OSError("endpoint unavailable")
            if stage in ("after", "interrupted"):
                job.request_cancel()
            if stage == "interrupted":
                raise asyncio.CancelledError
            return TranscriptionResult.success("ASR", TranscriptionTiming(1, 2, 3))

        monkeypatch.setattr(file_submission, "prefetch_request_context", prefetch)
        request = AsyncMock(side_effect=asr)
        monkeypatch.setattr(file_submission, "transcribe_audio", request)
        if stage == "interrupted":
            with pytest.raises(asyncio.CancelledError):
                await send_audio.retry_latest_audio(
                    recording, channels=channels, job=job
                )
        else:
            await send_audio.retry_latest_audio(recording, channels=channels, job=job)
        await asyncio.sleep(0)
        assert request.await_count == int(stage != "before")
        assert channels.queue_out.qsize() == 1
        event = channels.queue_out.get_nowait()
        assert event.task_id == job.task_id
        assert job.sender is None
        assert job.recording_path == audio_path
        assert channels.dictation.busy
        if stage == "success":
            assert isinstance(event, TranscriptionFinalEvent)
            assert event.model["source"] == "retry"
            assert event.polish_prefetch_task is contexts[0]
            assert not contexts[0].done()
            contexts[0].cancel()
            await asyncio.gather(*contexts, return_exceptions=True)
        else:
            assert isinstance(
                event,
                TranscriptionFailureEvent
                if stage == "error"
                else TranscriptionCancelledEvent,
            )
            if stage != "before":
                assert contexts[0].cancelled()
        channels.dictation.finish_result(job)
        assert not channels.dictation.busy

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", list(RecordingMode))
def test_retry_uses_archived_recording_mode(
    channels, monkeypatch, setup_recording, mode
):
    from src.provider.provider_config import provider_manager

    audio, bound, _, _, _, submit, _ = setup_recording
    monkeypatch.setattr(retry_cache, "_schedule_recording_retention", Mock())
    monkeypatch.setattr(
        recording_archive,
        "write_recording_archive",
        retry_cache.write_recording_archive,
    )
    monkeypatch.setattr(audio_upload, "decode_recording", lambda _: audio)
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    asyncio.run(run_recording(channels, mode))
    original = submit.call_args.kwargs["machine"].job
    assert channels.queue_out.get_nowait().task_id == original.task_id
    assert original.recording_path == retry_cache.get_latest_audio_path()
    channels.dictation.finish_result(original)
    submit.reset_mock()
    asyncio.run(retry_latest(channels))
    submit.assert_awaited_once()
    machine = submit.call_args.kwargs["machine"]
    assert machine.job is not original
    assert machine.job.retry
    assert channels.queue_out.get_nowait().recording_mode is mode


def test_route_diagnostics_failure_does_not_skip_recording(
    channels, monkeypatch, setup_recording
):
    _, _, gather, _, _, submit, _ = setup_recording
    bridge = Mock()
    bridge.reset_route_log.side_effect = OSError("route log unavailable")
    monkeypatch.setattr(send_audio, "get_tsf_speech_tip_bridge", lambda: bridge)
    job = channels.dictation.claim(RecordingMode.TRANSLATE)
    assert job is not None
    asyncio.run(send_audio.send_audio(channels=channels, job=job))
    gather.assert_awaited_once()
    assert gather.await_args.args[0].job is job
    assert submit.call_args.kwargs["machine"].job is job
    event = channels.queue_out.get_nowait()
    assert event.task_id == job.task_id
    assert event.recording_mode is RecordingMode.TRANSLATE
    assert channels.queue_out.empty()


def test_failed_archive_blocks_stale_retry_and_gui_acceptance(
    channels, monkeypatch, setup_recording
):
    from src.gui_api.service import _dispatch_command

    _, _, _, _, archive, submit, _ = setup_recording
    monkeypatch.setattr(retry_cache, "_schedule_recording_retention", Mock())
    old = retry_cache.write_recording_archive(
        b"old", "audio/wav", task_id="old", recorded_at=1
    )
    assert retry_cache.get_latest_recording() == retry_cache.RetryRecording(
        old, RecordingMode.POLISH
    )
    archive.side_effect = OSError("disk full")
    asyncio.run(run_recording(channels))
    submit.assert_awaited_once()
    channels.dictation.finish_result(submit.call_args.kwargs["machine"].job)
    submit.reset_mock()
    assert old.exists()
    assert retry_cache.get_latest_recording() is None
    with pytest.raises(RuntimeError, match="没有可重试"):
        asyncio.run(retry_latest(channels))
    submit.assert_not_awaited()
    with pytest.raises(RuntimeError, match="没有可重试"):
        asyncio.run(_dispatch_command(channels, "retry_latest", {}))


@pytest.mark.parametrize("trim_enabled", [False, True])
def test_initial_no_speech_is_archived_and_skipped(
    channels, monkeypatch, setup_recording, trim_enabled
):
    audio, _, gather, encoder, archive, submit, detector = setup_recording
    monkeypatch.setattr(Config, "trim_long_pauses", trim_enabled)
    gather.return_value = replace(
        gather.return_value, options=RecordingOptions(trim_enabled)
    )
    detector.return_value = analysis(audio, DetectionStatus.NO_SPEECH)
    log = Mock()
    monkeypatch.setattr(send_audio, "log_event", log)
    asyncio.run(run_recording(channels))
    submit.assert_not_called()
    archive.assert_called_once()
    assert archive.call_args.args[0] == b"full"
    encoder.assert_awaited_once()
    assert detector.call_args.kwargs["trim_enabled"] is trim_enabled
    events = []
    while not channels.queue_out.empty():
        events.append(channels.queue_out.get_nowait())
    assert sum(isinstance(event, TranscriptionEmptyEvent) for event in events) == 1
    assert any(
        call.args[2] == "transcription.no_speech_skipped" for call in log.call_args_list
    )
    assert channels.dictation.transcribing is False


def test_shortened_upload_preserves_archive_and_recording_duration(
    channels, setup_recording
):
    audio, _, _, encoder, archive, submit, detector = setup_recording
    detector.return_value = analysis(audio, shortened=True)
    asyncio.run(run_recording(channels))
    assert [call.args[0] for call in archive.call_args_list] == [b"full", b"short"]
    assert archive.call_args_list[1].kwargs["trimmed"] is True
    assert (
        archive.call_args_list[0].kwargs["recorded_at"]
        == archive.call_args_list[1].kwargs["recorded_at"]
    )
    assert submit.call_args.kwargs["upload"].audio.data == b"short"
    assert submit.call_args.kwargs["upload"].duration == 6.0
    assert (
        submit.call_args.kwargs["upload"].preprocessing["submitted_duration_seconds"]
        == 1.0
    )
    assert encoder.await_count == 2


@pytest.mark.parametrize(
    "status", [DetectionStatus.SPEECH, DetectionStatus.UNAVAILABLE]
)
def test_unchanged_or_unavailable_detection_reuses_original(
    channels, setup_recording, status
):
    audio, _, _, encoder, _, submit, detector = setup_recording
    detector.return_value = analysis(audio, status)
    asyncio.run(run_recording(channels))
    assert submit.call_args.kwargs["upload"].audio.data == b"full"
    encoder.assert_awaited_once()


def test_shortened_encoding_failure_uploads_original(channels, setup_recording):
    audio, _, _, encoder, archive, submit, detector = setup_recording
    detector.return_value = analysis(audio, shortened=True)
    encoder.side_effect = [
        (io.BytesIO(b"full"), "audio/mpeg", 1.0, 16000, 1),
        RuntimeError("encoder failed"),
    ]
    asyncio.run(run_recording(channels))
    assert archive.call_args.args[0] == b"full"
    assert submit.call_args.kwargs["upload"].audio.data == b"full"
    assert (
        submit.call_args.kwargs["upload"].preprocessing["submitted_duration_seconds"]
        == 6.0
    )


def test_successful_live_session_does_not_run_detection(channels, setup_recording):
    _, _, gather, encoder, archive, submit, detector = setup_recording
    session = Mock()
    session.finish = AsyncMock(
        return_value=TranscriptionResult.success("hello", TranscriptionTiming(1, 2, 3))
    )
    gather.return_value = replace(
        gather.return_value, streaming_session=session, model=model(live=True)
    )
    asyncio.run(run_recording(channels))
    detector.assert_not_called()
    submit.assert_not_called()
    encoder.assert_awaited_once()
    archive.assert_called_once()
    events = []
    while not channels.queue_out.empty():
        events.append(channels.queue_out.get_nowait())
    final = events[-1]
    assert final.audio_duration_seconds == 6.0
    assert final.submitted_audio_duration_seconds == 6.0


def test_live_delivery_cannot_release_owner_before_cancelled_senders_archive(
    channels, monkeypatch, setup_recording
):
    _, _, gather, *_ = setup_recording
    live = Mock()
    live.finish = AsyncMock(
        return_value=TranscriptionResult.success("hello", TranscriptionTiming(1, 2, 3))
    )
    gather.return_value = replace(
        gather.return_value, streaming_session=live, model=model(live=True)
    )

    async def run():
        started, release, saved = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def archive(**kwargs):
            started.set()
            await release.wait()
            saved.set()
            return audio_upload.EncodedAudio(b"full", "audio/mpeg", 1, 16000, 1)

        monkeypatch.setattr(send_audio, "prepare_and_archive_recording", archive)
        sender = asyncio.create_task(run_recording(channels))
        try:
            await started.wait()
            event = await channels.queue_out.get()
            job = channels.dictation.current
            assert job and job.task_id == event.task_id
            channels.dictation.finish_result(job)
            sender.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert channels.dictation.current is job
            assert channels.dictation.claim(RecordingMode.POLISH, retry=True) is None
        finally:
            release.set()
            await asyncio.gather(sender, return_exceptions=True)
        await saved.wait()
        await asyncio.sleep(0)
        assert not channels.dictation.busy
        assert channels.queue_out.empty()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_live_failure_uses_shortened_file_fallback(channels, setup_recording):
    audio, _, gather, _, archive, submit, detector = setup_recording
    session = Mock()
    session.finish = AsyncMock(
        return_value=TranscriptionResult.empty(TranscriptionTiming(1, 2, 3))
    )
    gather.return_value = replace(
        gather.return_value, streaming_session=session, model=model(live=True)
    )
    detector.return_value = analysis(audio, shortened=True)
    asyncio.run(run_recording(channels))
    assert submit.call_args.kwargs["upload"].audio.data == b"short"
    assert [call.args[0] for call in archive.call_args_list] == [b"full", b"short"]


def test_abandon_during_detector_never_submits(channels, monkeypatch, setup_recording):
    audio, _, _, _, archive, submit, detector = setup_recording

    def detect(*_args, **_kwargs):
        job = channels.dictation.current
        assert job is not None
        job.request_cancel()
        return analysis(audio, shortened=True)

    detector.side_effect = detect
    asyncio.run(run_recording(channels))
    submit.assert_not_called()
    archive.assert_called_once()
    assert isinstance(channels.queue_out.get_nowait(), TranscriptionCancelledEvent)
    assert channels.queue_out.empty()


def test_detector_worker_does_not_block_event_loop(
    channels, monkeypatch, setup_recording
):
    audio, _, _, _, archive, submit, detector = setup_recording
    entered, release = threading.Event(), threading.Event()

    def slow(*_args, **_kwargs):
        entered.set()
        assert release.wait(3)
        return analysis(audio)

    detector.side_effect = slow

    async def scenario():
        task = asyncio.create_task(run_recording(channels))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            assert not task.done()
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()

    asyncio.run(scenario())
    submit.assert_not_called()
    archive.assert_called_once()


@pytest.mark.parametrize(
    "status",
    [DetectionStatus.NO_SPEECH, DetectionStatus.SPEECH, DetectionStatus.UNAVAILABLE],
)
def test_explicit_retry_always_submits_original_when_not_shortened(
    channels, monkeypatch, tmp_path, setup_recording, status
):
    audio, bound, _, encoder, archive, submit, detector = setup_recording
    from src.provider.provider_config import provider_manager

    path = tmp_path / "original.mp3"
    path.write_bytes(b"retry original")
    monkeypatch.setattr(Config, "trim_long_pauses", True)
    monkeypatch.setattr(
        retry_cache,
        "get_latest_recording",
        lambda: retry_cache.RetryRecording(path, RecordingMode.POLISH),
    )
    monkeypatch.setattr(audio_upload, "decode_recording", lambda _: audio)
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    detector.return_value = analysis(audio, status)
    asyncio.run(retry_latest(channels))
    submit.assert_awaited_once()
    assert submit.call_args.kwargs["upload"].audio.data == b"retry original"
    assert submit.call_args.kwargs["machine"].job.retry
    assert submit.call_args.kwargs["upload"].audio.sample_rate is None
    assert submit.call_args.kwargs["upload"].audio.channels is None
    encoder.assert_not_called()
    archive.assert_not_called()
    assert path.read_bytes() == b"retry original"


@pytest.mark.parametrize("trim_enabled", [False, True])
def test_retry_decode_failure_or_disabled_trimming_still_submits(
    channels, monkeypatch, tmp_path, setup_recording, trim_enabled
):
    _, bound, _, encoder, _, submit, detector = setup_recording
    from src.provider.provider_config import provider_manager

    path = tmp_path / "original.mp3"
    path.write_bytes(b"retry original")
    monkeypatch.setattr(Config, "trim_long_pauses", trim_enabled)
    monkeypatch.setattr(
        retry_cache,
        "get_latest_recording",
        lambda: retry_cache.RetryRecording(path, RecordingMode.POLISH),
    )
    monkeypatch.setattr(
        audio_upload, "decode_recording", Mock(side_effect=RuntimeError("no ffmpeg"))
    )
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    asyncio.run(retry_latest(channels))
    assert submit.call_args.kwargs["upload"].audio.data == b"retry original"
    detector.assert_not_called()
    encoder.assert_not_called()


def test_retry_without_trimming_measures_original_duration(
    channels, monkeypatch, tmp_path, setup_recording
):
    audio, bound, _, encoder, _, submit, detector = setup_recording
    from src.provider.provider_config import provider_manager

    path = tmp_path / "original.mp3"
    path.write_bytes(b"retry original")
    monkeypatch.setattr(Config, "trim_long_pauses", False)
    monkeypatch.setattr(
        retry_cache,
        "get_latest_recording",
        lambda: retry_cache.RetryRecording(path, RecordingMode.POLISH),
    )
    monkeypatch.setattr(audio_upload, "decode_recording", lambda _: audio)
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    asyncio.run(retry_latest(channels))
    assert submit.call_args.kwargs["upload"].duration == 6.0
    assert submit.call_args.kwargs["upload"].preprocessing is None
    assert submit.call_args.kwargs["upload"].audio.data == b"retry original"
    detector.assert_not_called()
    encoder.assert_not_called()


def test_explicit_retry_saves_shortened_sibling_and_preserves_full(
    channels, monkeypatch, tmp_path, setup_recording
):
    audio, bound, _, _, _, submit, detector = setup_recording
    from src.provider.provider_config import provider_manager

    path = tmp_path / "original.mp3"
    path.write_bytes(b"retry original")
    monkeypatch.setattr(Config, "trim_long_pauses", True)
    monkeypatch.setattr(
        retry_cache,
        "get_latest_recording",
        lambda: retry_cache.RetryRecording(path, RecordingMode.POLISH),
    )
    monkeypatch.setattr(audio_upload, "decode_recording", lambda _: audio)
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    detector.return_value = analysis(audio, shortened=True)
    asyncio.run(retry_latest(channels))
    assert submit.call_args.kwargs["upload"].audio.data == b"short"
    assert path.read_bytes() == b"retry original"
    assert (tmp_path / "original.trimmed.mp3").read_bytes() == b"short"


def test_recording_begin_snapshots_setting_before_queue_is_consumed(
    channels, monkeypatch
):
    async def scenario():
        monkeypatch.setattr(Config, "trim_long_pauses", True)
        job = DictationTask("snapshot", RecordingMode.POLISH)
        channels.capture.begin(job, 1.0, loop=asyncio.get_running_loop())
        recording_id = channels.capture.recording_id
        assert recording_id
        monkeypatch.setattr(Config, "trim_long_pauses", False)
        channels.capture.finish("snapshot", 2.0)
        await asyncio.sleep(0)
        monkeypatch.setattr(
            collection,
            "open_recording_session",
            AsyncMock(return_value=(model(), None)),
        )
        machine = TranscriptionTaskMachine(job, asyncio.Queue())
        capture = await collection.gather_audio_once(machine)
        assert capture.options.trim_long_pauses is True

    asyncio.run(scenario())


def test_submission_preserves_provider_metadata_and_full_duration(
    monkeypatch, setup_recording
):
    _, bound, _, _, _, _, _ = setup_recording
    response = TranscriptionResult.success(
        "hello", TranscriptionTiming(1, 2, 3), transport={"http2": True}
    )
    request = AsyncMock(return_value=response)
    monkeypatch.setattr(file_submission, "transcribe_audio", request)
    monkeypatch.setattr(
        file_submission, "context_capture_policy_for_model", lambda _: None
    )
    monkeypatch.setattr(
        file_submission, "build_recognition_context", lambda _: RecognitionContext()
    )
    monkeypatch.setattr(file_submission, "build_recognition_options", Mock())
    monkeypatch.setattr(send_audio, "should_polish_text", lambda _: False)
    machine = Mock()
    machine.job = DictationTask("test", RecordingMode.POLISH)
    machine.emit_result = AsyncMock(return_value=True)
    assert asyncio.run(
        ORIGINAL_SUBMIT(
            upload=audio_upload.FileUpload(
                audio=audio_upload.EncodedAudio(b"short", "audio/mpeg", 1.0, 16000, 1),
                started_at=1.0,
                stopped_at=2.0,
                finish_received_at=2.0,
                duration=6.0,
                preprocessing={"submitted_duration_seconds": 1.0},
            ),
            resolved_model=bound,
            machine=machine,
        )
    )
    request.assert_awaited_once()
    assert request.await_args is not None
    assert request.await_args.args[0].getvalue() == b"short"
    assert request.await_args.args[1:5] == ("audio/mpeg", "test", 1.0, 2.0)
    emitted = machine.emit_result.call_args.args[0]
    assert emitted.model["source"] == "mic"
    assert emitted.transport["http2"] is True
    assert emitted.transport["audio_preprocessing"] == {
        "submitted_duration_seconds": 1.0
    }
    assert machine.emit_result.call_args.kwargs["audio_duration_seconds"] == 6.0
    assert (
        machine.emit_result.call_args.kwargs["submitted_audio_duration_seconds"] == 1.0
    )


@pytest.mark.parametrize("allow_file", [False, True])
@pytest.mark.parametrize(
    "result_kind", ["success", "empty", "failure", "cancelled", "exception"]
)
def test_live_routing_only_uses_file_for_unsuccessful_non_cancelled_attempts(
    channels, setup_recording, result_kind, allow_file
):
    from src.provider.domain import (
        CancellationReason,
        FailureCategory,
        FailureCode,
        TranscriptionFailure,
    )

    _, _, gather, _, archive, submit, detector = setup_recording
    bound = model(live=True)
    if not allow_file:
        bound = replace(bound, input_modes=frozenset({InputMode.LIVE_AUDIO}))
    session = AsyncMock()
    timing = TranscriptionTiming(1, 2, 3)
    failure = TranscriptionFailure.create(
        FailureCategory.INTERNAL, FailureCode.INTERNAL_ERROR, "live", retryable=False
    )
    if result_kind == "exception":
        session.finish.side_effect = OSError("disconnected")
    else:
        session.finish.return_value = {
            "success": TranscriptionResult.success("live", timing),
            "empty": TranscriptionResult.empty(timing),
            "failure": TranscriptionResult.failure(failure, timing),
            "cancelled": TranscriptionResult.cancelled(
                CancellationReason.USER_ABORT, timing
            ),
        }[result_kind]
    gather.return_value = replace(
        gather.return_value, streaming_session=session, model=bound
    )
    asyncio.run(run_recording(channels))
    event = channels.queue_out.get_nowait()
    assert channels.queue_out.empty()
    use_file = allow_file and result_kind in {"empty", "failure", "exception"}
    assert submit.await_count == int(use_file)
    assert detector.call_count == int(use_file)
    archive.assert_called_once()
    assert session.cancel.await_count == int(result_kind == "exception")
    if use_file or result_kind == "success":
        assert isinstance(event, TranscriptionFinalEvent)
        assert event.text == ("ok" if use_file else "live")
    elif result_kind == "cancelled":
        assert isinstance(event, TranscriptionCancelledEvent)
    elif result_kind == "empty":
        assert isinstance(event, TranscriptionEmptyEvent)
    else:
        assert isinstance(event, TranscriptionFailureEvent)


def test_cancelled_shortened_copy_blocks_reuse_until_actual_write_finishes(
    channels, monkeypatch, setup_recording
):
    audio, _, _, _, _, submit, detector = setup_recording
    detector.return_value = analysis(audio, shortened=True)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        finished.set()

    monkeypatch.setattr(recording_archive, "_store_trimmed_recording", delayed)

    async def run():
        task = asyncio.create_task(run_recording(channels))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            job = channels.dictation.current
            assert job is not None
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
            assert not task.done() and not finished.is_set()
            assert channels.dictation.busy
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
        assert finished.is_set()
        submit.assert_not_called()
        assert isinstance(channels.queue_out.get_nowait(), TranscriptionCancelledEvent)

    asyncio.run(run())


def test_retry_uses_encoded_duration_to_decide_whether_to_keep_trimmed_copy(
    channels, monkeypatch, tmp_path, setup_recording
):
    from src.provider.provider_config import provider_manager

    audio, bound, _, _, _, submit, detector = setup_recording
    path = tmp_path / "original.mp3"
    path.write_bytes(b"original")
    monkeypatch.setattr(Config, "trim_long_pauses", True)
    monkeypatch.setattr(
        retry_cache,
        "get_latest_recording",
        lambda: retry_cache.RetryRecording(path, RecordingMode.POLISH),
    )
    monkeypatch.setattr(audio_upload, "decode_recording", lambda _: audio)
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    detector.return_value = analysis(audio, shortened=True)
    monkeypatch.setattr(
        audio_upload, "payload_duration_seconds", lambda *_: len(audio) / 48000 + 0.02
    )
    asyncio.run(retry_latest(channels))
    upload = submit.call_args.kwargs["upload"]
    assert upload.audio.data == b"short"
    assert not upload.shortened and not (tmp_path / "original.trimmed.mp3").exists()
    assert path.read_bytes() == b"original"
