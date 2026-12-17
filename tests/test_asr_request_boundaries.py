import asyncio
import io
from unittest.mock import AsyncMock

import httpx
import pytest

from src.provider.domain import (
    FailureCode,
    InputMode,
    ModelRef,
    ResolvedModel,
    TranscriptionOutcome,
)
from src.transcribe import api
from src.transcribe.soniox import soniox_transcribe_http as rest


def file_model():
    return ResolvedModel(
        ModelRef("local", "test"),
        "local",
        "openai",
        "test",
        "test",
        InputMode.FILE_UPLOAD,
        frozenset({InputMode.FILE_UPLOAD}),
        False,
        {},
    )


@pytest.mark.parametrize(
    "error, code",
    [
        (httpx.ReadTimeout("slow"), FailureCode.TIMED_OUT),
        (httpx.ConnectError("offline"), FailureCode.CONNECT_FAILED),
        (TimeoutError(), FailureCode.TIMED_OUT),
        (httpx.RemoteProtocolError("EOF"), FailureCode.PROTOCOL_ERROR),
    ],
)
def test_transport_errors_have_one_owner(monkeypatch, error, code):
    provider = AsyncMock()
    provider.transcribe_request.side_effect = error
    monkeypatch.setattr(api, "prepare_provider_runtime", lambda model: provider)
    result = asyncio.run(
        api.transcribe_audio(
            b"data", "audio/wav", "id", 1, 2, 0, 0, resolved_model=file_model()
        )
    )
    provider.transcribe_request.assert_awaited_once()
    assert provider.transcribe_request.await_args.args[0].max_retries == 1
    assert result.failure is not None and result.failure.code is code
    assert result.failure.retryable and result.text == ""
    assert result.model["model_id"] == "test"


@pytest.fixture
def soniox(monkeypatch):
    monkeypatch.setattr(rest, "get_http_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(rest, "close_http_client", AsyncMock())
    monkeypatch.setattr(
        rest, "_upload_audio_file", AsyncMock(return_value=("file", 201))
    )
    monkeypatch.setattr(
        rest, "_create_transcription", AsyncMock(return_value=("job", 201, "queued"))
    )
    monkeypatch.setattr(
        rest,
        "_get_transcription_status",
        AsyncMock(return_value=("completed", 200, None)),
    )
    monkeypatch.setattr(
        rest, "_get_transcript_text", AsyncMock(return_value=("ok", 200))
    )
    return rest


async def submit(attempts=3):
    return await rest.transcribe_with_retries(
        io.BytesIO(b"data"), "audio/wav", "task", 1, 2, attempts, 0
    )


@pytest.mark.parametrize("step", ["create", "poll", "fetch"])
def test_soniox_retry_resumes_at_failed_step(soniox, step):
    if step == "create":
        soniox._create_transcription.side_effect = [
            (None, 503, None),
            ("job", 201, "queued"),
        ]
    if step == "poll":
        soniox._get_transcription_status.side_effect = [
            httpx.ReadTimeout("busy"),
            ("completed", 200, None),
        ]
    if step == "fetch":
        soniox._get_transcript_text.side_effect = [("", 503), ("ok", 200)]
    result = asyncio.run(submit(2))
    assert result.text == "ok"
    assert soniox._upload_audio_file.await_count == 1
    assert soniox._create_transcription.await_count == 1 + (step == "create")
    assert soniox._get_transcription_status.await_count == 1 + (step == "poll")
    assert soniox._get_transcript_text.await_count == 1 + (step == "fetch")


def test_soniox_poll_deadline_bounds_an_inflight_call(soniox, monkeypatch):
    async def stuck(*args):
        await asyncio.sleep(0.15)
        return "completed", 200, None

    monkeypatch.setenv("SONIOX_POLL_TIMEOUT", "0.02")
    soniox._get_transcription_status.side_effect = stuck
    result = asyncio.run(submit())
    assert result.failure is not None and result.failure.code is FailureCode.TIMED_OUT
    soniox._create_transcription.assert_awaited_once()
    soniox._get_transcription_status.assert_awaited_once()
    soniox._get_transcript_text.assert_not_called()


def test_soniox_cancel_does_not_retry(soniox):
    soniox._get_transcription_status.side_effect = asyncio.CancelledError
    assert asyncio.run(submit()).outcome is TranscriptionOutcome.CANCELLED
    soniox._upload_audio_file.assert_awaited_once()
    soniox._get_transcript_text.assert_not_called()


def test_soniox_terminal_http_failure_never_retries(soniox):
    soniox._get_transcription_status.return_value = ("", 401, None)
    result = asyncio.run(submit())
    assert (
        result.failure is not None
        and result.failure.code is FailureCode.AUTHENTICATION_FAILED
    )
    assert not result.failure.retryable
    soniox._get_transcription_status.assert_awaited_once()


def test_submit_measures_local_stages_with_a_monotonic_clock(monkeypatch):
    from types import SimpleNamespace

    from src.audio.upload import EncodedAudio, FileUpload
    from src.pipeline.dictation import DictationTask
    from src.pipeline.transcription_state import TranscriptionTaskMachine
    from src.provider.domain import TranscriptionResult, TranscriptionTiming
    from src.transcribe import file_submission
    from src.transcribe.events import RecordingMode

    local_time = iter((20.0, 20.05, 20.1, 20.9))
    monkeypatch.setattr(
        file_submission,
        "time",
        SimpleNamespace(monotonic=lambda: next(local_time), time=lambda: 1.0),
    )
    monkeypatch.setattr(
        file_submission,
        "transcribe_audio",
        AsyncMock(
            return_value=TranscriptionResult.success("ok", TranscriptionTiming(1, 1, 2))
        ),
    )
    job = DictationTask("sample", RecordingMode.POLISH)
    machine = TranscriptionTaskMachine(job, asyncio.Queue())
    upload = FileUpload(
        audio=EncodedAudio(b"x", "audio/wav", 12, 16000, 1),
        started_at=1,
        stopped_at=2,
        finish_received_at=2,
        duration=1,
    )
    result = asyncio.run(
        file_submission.transcribe_file(
            upload=upload, resolved_model=file_model(), machine=machine
        )
    )
    assert result is not None and result.timing.completed_at == 2
    assert job.metrics["asr_context_wait_ms"] == pytest.approx(50)
    assert job.metrics["asr_file_request_ms"] == pytest.approx(800)
    assert job.asr_submitted_tick == 20.1


def test_vision_age_does_not_follow_system_clock_changes(monkeypatch):
    from types import SimpleNamespace

    from src.polish import vision_context as vision

    service = vision.VisionContextService()
    monkeypatch.setattr(
        vision, "_cfg", lambda: {"enabled": True, "interval_seconds": 10}
    )
    service.payload = {"summary": "recent", "captured_at": 100, "captured_tick": 10}
    monkeypatch.setattr(
        vision, "time", SimpleNamespace(time=lambda: 2000, monotonic=lambda: 11)
    )
    assert service.recent_summary() == "recent"
    monkeypatch.setattr(
        vision, "time", SimpleNamespace(time=lambda: 50, monotonic=lambda: 35)
    )
    assert service.recent_summary() is None
