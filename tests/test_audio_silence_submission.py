import asyncio
import io
import threading
import time
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.audio import retry_cache, send_audio
from src.audio.silence import DetectionStatus, PreparedAudio
from src.infra.config import config as Config
from src.infra.cosmic import Cosmic
from src.provider.domain import (
    InputMode,
    ModelRef,
    ResolvedModel,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.transcribe.events import RecordingMode, TranscriptionEmptyEvent

ORIGINAL_SUBMIT = send_audio._submit_payload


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
def setup_recording(monkeypatch, tmp_path):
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
    monkeypatch.setattr(Cosmic, "queue_out", asyncio.Queue(), raising=False)
    for name, value in (
        ("abandon_requested", False),
        ("abandoned_task_ids", set()),
        ("active_context_prefetch_task", None),
        ("active_polish_warmup_task", None),
        ("active_asr_warmup_task", None),
        ("active_send_task", None),
        ("active_task_id", None),
        ("transcribe_busy", False),
        ("audio_files", {}),
    ):
        monkeypatch.setattr(Cosmic, name, value)
    monkeypatch.setattr(send_audio, "get_tsf_speech_tip_bridge", lambda: Mock())
    gather = AsyncMock(return_value=(audio, 6.0, now - 6, now, now, None, None, bound))
    monkeypatch.setattr(send_audio, "_gather_audio_once", gather)
    monkeypatch.setattr(
        send_audio, "preprocess_audio", lambda samples: (samples, 48000)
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
    submit = AsyncMock(return_value=True)
    detector = Mock(return_value=analysis(audio))
    monkeypatch.setattr(send_audio, "make_audio_payload", encoder)
    monkeypatch.setattr(send_audio, "payload_duration_seconds", lambda *_: 1.0)
    monkeypatch.setattr(send_audio, "write_recording_archive", archive)
    monkeypatch.setattr(send_audio, "_submit_payload", submit)
    monkeypatch.setattr(send_audio, "prepare_audio", detector)
    return audio, bound, gather, encoder, archive, submit, detector


@pytest.mark.parametrize("mode", list(RecordingMode))
def test_retry_uses_archived_recording_mode(monkeypatch, setup_recording, mode):
    from src.provider.provider_config import provider_manager

    audio, bound, _, _, _, submit, _ = setup_recording
    monkeypatch.setattr(retry_cache, "_schedule_recording_retention", Mock())
    monkeypatch.setattr(
        send_audio, "write_recording_archive", retry_cache.write_recording_archive
    )
    monkeypatch.setattr(send_audio, "decode_recording", lambda _: audio)
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    asyncio.run(send_audio.send_audio(mode))
    submit.reset_mock()
    asyncio.run(send_audio.retry_latest_audio())
    submit.assert_awaited_once()
    machine = submit.call_args.kwargs["machine"]
    asyncio.run(
        machine.emit_result(
            TranscriptionResult.success("ok", TranscriptionTiming(1, 2, 3))
        )
    )
    assert Cosmic.queue_out.get_nowait().recording_mode is mode


def test_failed_archive_blocks_stale_retry_and_gui_acceptance(
    monkeypatch, setup_recording
):
    from src.gui_api.service import _dispatch_command

    _, _, _, _, archive, submit, _ = setup_recording
    monkeypatch.setattr(Cosmic, "on", False)
    monkeypatch.setattr(retry_cache, "_schedule_recording_retention", Mock())
    old = retry_cache.write_recording_archive(
        b"old", "audio/wav", task_id="old", recorded_at=1
    )
    assert retry_cache.get_latest_recording() == retry_cache.RetryRecording(
        old, RecordingMode.POLISH
    )
    archive.side_effect = OSError("disk full")
    asyncio.run(send_audio.send_audio())
    submit.assert_awaited_once()
    submit.reset_mock()
    assert old.exists()
    assert retry_cache.get_latest_recording() is None
    asyncio.run(send_audio.retry_latest_audio())
    submit.assert_not_awaited()
    with pytest.raises(RuntimeError, match="没有可重试"):
        asyncio.run(_dispatch_command("retry_latest", {}))


@pytest.mark.parametrize("trim_enabled", [False, True])
def test_initial_no_speech_is_archived_and_skipped(
    monkeypatch, setup_recording, trim_enabled
):
    audio, _, _, encoder, archive, submit, detector = setup_recording
    monkeypatch.setattr(Config, "trim_long_pauses", trim_enabled)
    detector.return_value = analysis(audio, DetectionStatus.NO_SPEECH)
    log = Mock()
    monkeypatch.setattr(send_audio, "log_event", log)
    asyncio.run(send_audio.send_audio())
    submit.assert_not_called()
    archive.assert_called_once()
    assert archive.call_args.args[0] == b"full"
    encoder.assert_awaited_once()
    assert detector.call_args.kwargs["trim_enabled"] is trim_enabled
    events = []
    while not Cosmic.queue_out.empty():
        events.append(Cosmic.queue_out.get_nowait())
    assert sum(isinstance(event, TranscriptionEmptyEvent) for event in events) == 1
    assert any(
        call.args[2] == "transcription.no_speech_skipped" for call in log.call_args_list
    )
    assert Cosmic.transcribe_busy is False


def test_shortened_upload_preserves_archive_and_recording_duration(setup_recording):
    audio, _, _, encoder, archive, submit, detector = setup_recording
    detector.return_value = analysis(audio, shortened=True)
    asyncio.run(send_audio.send_audio())
    assert [call.args[0] for call in archive.call_args_list] == [b"full", b"short"]
    assert archive.call_args_list[1].kwargs["trimmed"] is True
    assert (
        archive.call_args_list[0].kwargs["recorded_at"]
        == archive.call_args_list[1].kwargs["recorded_at"]
    )
    assert submit.call_args.kwargs["payload_buf"].getvalue() == b"short"
    assert submit.call_args.kwargs["duration"] == 6.0
    assert submit.call_args.kwargs["preprocessing"]["submitted_duration_seconds"] == 1.0
    assert encoder.await_count == 2


@pytest.mark.parametrize(
    "status", [DetectionStatus.SPEECH, DetectionStatus.UNAVAILABLE]
)
def test_unchanged_or_unavailable_detection_reuses_original(setup_recording, status):
    audio, _, _, encoder, _, submit, detector = setup_recording
    detector.return_value = analysis(audio, status)
    asyncio.run(send_audio.send_audio())
    assert submit.call_args.kwargs["payload_buf"].getvalue() == b"full"
    encoder.assert_awaited_once()


def test_shortened_encoding_failure_uploads_original(setup_recording):
    audio, _, _, encoder, archive, submit, detector = setup_recording
    detector.return_value = analysis(audio, shortened=True)
    encoder.side_effect = [
        (io.BytesIO(b"full"), "audio/mpeg", 1.0, 16000, 1),
        RuntimeError("encoder failed"),
    ]
    asyncio.run(send_audio.send_audio())
    assert archive.call_args.args[0] == b"full"
    assert submit.call_args.kwargs["payload_buf"].getvalue() == b"full"
    assert submit.call_args.kwargs["preprocessing"]["submitted_duration_seconds"] == 6.0


def test_successful_live_session_does_not_run_detection(setup_recording):
    _, _, gather, encoder, archive, submit, detector = setup_recording
    session = Mock()
    session.finish = AsyncMock(
        return_value=TranscriptionResult.success("hello", TranscriptionTiming(1, 2, 3))
    )
    gathered = list(gather.return_value)
    gathered[6], gathered[7] = session, model(live=True)
    gather.return_value = tuple(gathered)
    asyncio.run(send_audio.send_audio())
    detector.assert_not_called()
    submit.assert_not_called()
    encoder.assert_awaited_once()
    archive.assert_called_once()
    events = []
    while not Cosmic.queue_out.empty():
        events.append(Cosmic.queue_out.get_nowait())
    final = events[-1]
    assert final.audio_duration_seconds == 6.0
    assert final.submitted_audio_duration_seconds == 6.0


def test_live_failure_uses_shortened_file_fallback(setup_recording):
    audio, _, gather, _, archive, submit, detector = setup_recording
    session = Mock()
    session.finish = AsyncMock(
        return_value=TranscriptionResult.empty(TranscriptionTiming(1, 2, 3))
    )
    gathered = list(gather.return_value)
    gathered[6], gathered[7] = session, model(live=True)
    gather.return_value = tuple(gathered)
    detector.return_value = analysis(audio, shortened=True)
    asyncio.run(send_audio.send_audio())
    assert submit.call_args.kwargs["payload_buf"].getvalue() == b"short"
    assert [call.args[0] for call in archive.call_args_list] == [b"full", b"short"]


def test_abandon_during_detector_never_submits(monkeypatch, setup_recording):
    audio, _, _, _, archive, submit, detector = setup_recording

    def detect(*_args, **_kwargs):
        Cosmic.abandon_requested = True
        return analysis(audio, shortened=True)

    detector.side_effect = detect
    asyncio.run(send_audio.send_audio())
    submit.assert_not_called()
    archive.assert_called_once()


def test_detector_worker_does_not_block_event_loop(monkeypatch, setup_recording):
    audio, _, _, _, archive, submit, detector = setup_recording
    entered, release = threading.Event(), threading.Event()

    def slow(*_args, **_kwargs):
        entered.set()
        assert release.wait(3)
        return analysis(audio)

    detector.side_effect = slow

    async def scenario():
        task = asyncio.create_task(send_audio.send_audio())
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
    monkeypatch, tmp_path, setup_recording, status
):
    audio, bound, _, encoder, archive, submit, detector = setup_recording
    from src.provider.provider_config import provider_manager

    path = tmp_path / "original.mp3"
    path.write_bytes(b"retry original")
    monkeypatch.setattr(Config, "trim_long_pauses", True)
    monkeypatch.setattr(
        send_audio,
        "get_latest_recording",
        lambda: retry_cache.RetryRecording(path, RecordingMode.POLISH),
    )
    monkeypatch.setattr(send_audio, "decode_recording", lambda _: audio)
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    detector.return_value = analysis(audio, status)
    asyncio.run(send_audio.retry_latest_audio())
    submit.assert_awaited_once()
    assert submit.call_args.kwargs["payload_buf"].getvalue() == b"retry original"
    assert submit.call_args.kwargs["source"] == "retry"
    encoder.assert_not_called()
    archive.assert_not_called()
    assert path.read_bytes() == b"retry original"


@pytest.mark.parametrize("trim_enabled", [False, True])
def test_retry_decode_failure_or_disabled_trimming_still_submits(
    monkeypatch, tmp_path, setup_recording, trim_enabled
):
    _, bound, _, encoder, _, submit, detector = setup_recording
    from src.provider.provider_config import provider_manager

    path = tmp_path / "original.mp3"
    path.write_bytes(b"retry original")
    monkeypatch.setattr(Config, "trim_long_pauses", trim_enabled)
    monkeypatch.setattr(
        send_audio,
        "get_latest_recording",
        lambda: retry_cache.RetryRecording(path, RecordingMode.POLISH),
    )
    monkeypatch.setattr(
        send_audio, "decode_recording", Mock(side_effect=RuntimeError("no ffmpeg"))
    )
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    asyncio.run(send_audio.retry_latest_audio())
    assert submit.call_args.kwargs["payload_buf"].getvalue() == b"retry original"
    detector.assert_not_called()
    encoder.assert_not_called()


def test_retry_without_trimming_measures_original_duration(
    monkeypatch, tmp_path, setup_recording
):
    audio, bound, _, encoder, _, submit, detector = setup_recording
    from src.provider.provider_config import provider_manager

    path = tmp_path / "original.mp3"
    path.write_bytes(b"retry original")
    monkeypatch.setattr(Config, "trim_long_pauses", False)
    monkeypatch.setattr(
        send_audio,
        "get_latest_recording",
        lambda: retry_cache.RetryRecording(path, RecordingMode.POLISH),
    )
    monkeypatch.setattr(send_audio, "decode_recording", lambda _: audio)
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    asyncio.run(send_audio.retry_latest_audio())
    assert submit.call_args.kwargs["duration"] == 6.0
    assert submit.call_args.kwargs["preprocessing"] is None
    assert submit.call_args.kwargs["payload_buf"].getvalue() == b"retry original"
    detector.assert_not_called()
    encoder.assert_not_called()


def test_explicit_retry_saves_shortened_sibling_and_preserves_full(
    monkeypatch, tmp_path, setup_recording
):
    audio, bound, _, _, _, submit, detector = setup_recording
    from src.provider.provider_config import provider_manager

    path = tmp_path / "original.mp3"
    path.write_bytes(b"retry original")
    monkeypatch.setattr(Config, "trim_long_pauses", True)
    monkeypatch.setattr(
        send_audio,
        "get_latest_recording",
        lambda: retry_cache.RetryRecording(path, RecordingMode.POLISH),
    )
    monkeypatch.setattr(send_audio, "decode_recording", lambda _: audio)
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    detector.return_value = analysis(audio, shortened=True)
    asyncio.run(send_audio.retry_latest_audio())
    assert submit.call_args.kwargs["payload_buf"].getvalue() == b"short"
    assert path.read_bytes() == b"retry original"
    assert (tmp_path / "original.trimmed.mp3").read_bytes() == b"short"


def test_recording_begin_snapshots_setting_before_queue_is_consumed(monkeypatch):
    from src.audio import recording

    async def scenario():
        monkeypatch.setattr(Cosmic, "loop", asyncio.get_running_loop())
        monkeypatch.setattr(Cosmic, "queue_in", asyncio.Queue(), raising=False)
        monkeypatch.setattr(Cosmic, "on", False)
        monkeypatch.setattr(recording, "_recording_id", None)
        monkeypatch.setattr(Config, "trim_long_pauses", True)
        recording.begin_recording(1.0)
        monkeypatch.setattr(Config, "trim_long_pauses", False)
        recording.end_recording("finish", 2.0)
        await asyncio.sleep(0)
        monkeypatch.setattr(
            send_audio,
            "_open_recording_session",
            AsyncMock(return_value=(model(), None)),
        )
        options = send_audio.RecordingOptions(False)
        await send_audio._gather_audio_once("snapshot", Mock(), options)
        assert options.trim_long_pauses is True

    asyncio.run(scenario())


def test_submission_preserves_provider_metadata_and_full_duration(
    monkeypatch, setup_recording
):
    _, bound, _, _, _, _, _ = setup_recording
    response = TranscriptionResult.success(
        "hello", TranscriptionTiming(1, 2, 3), transport={"http2": True}
    )
    request = AsyncMock(return_value=response)
    monkeypatch.setattr(send_audio, "transcribe_audio", request)
    monkeypatch.setattr(send_audio, "context_capture_policy_for_model", lambda _: None)
    monkeypatch.setattr(send_audio, "build_recognition_context", Mock())
    monkeypatch.setattr(
        send_audio, "enrich_recognition_context", lambda context, _: context
    )
    monkeypatch.setattr(send_audio, "build_recognition_options", Mock())
    monkeypatch.setattr(send_audio, "should_polish_text", lambda _: False)
    machine = Mock()
    machine.emit_result = AsyncMock(return_value=True)
    assert asyncio.run(
        ORIGINAL_SUBMIT(
            payload_buf=io.BytesIO(b"short"),
            payload_mime="audio/mpeg",
            task_id="test",
            time_start=1.0,
            record_stop=2.0,
            t_finish_entry=2.0,
            encode_ms=1.0,
            payload_sr=16000,
            payload_ch=1,
            duration=6.0,
            source="mic",
            cache_retry_audio=False,
            resolved_model=bound,
            preprocessing={"submitted_duration_seconds": 1.0},
            machine=machine,
        )
    )
    request.assert_awaited_once()
    emitted = machine.emit_result.call_args.args[0]
    assert emitted.transport["http2"] is True
    assert emitted.transport["audio_preprocessing"] == {
        "submitted_duration_seconds": 1.0
    }
    assert machine.emit_result.call_args.kwargs["audio_duration_seconds"] == 6.0
    assert (
        machine.emit_result.call_args.kwargs["submitted_audio_duration_seconds"] == 1.0
    )
