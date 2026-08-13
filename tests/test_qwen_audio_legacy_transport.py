import asyncio
import io
import time

from src.provider.domain import FailureCode, TranscriptionOutcome, TranscriptionResult
from src.transcribe.qwen_audio_legacy import qwen_audio_legacy_transcribe_http as legacy
from src.transcribe.qwen_audio_legacy.sdk_transport import TransportAttempt


class _Client:
    async def aclose(self) -> None:
        return None


def _run() -> TranscriptionResult:
    return asyncio.run(
        legacy.transcribe_with_retries(
            io.BytesIO(b"RIFF-test"),
            "audio/wav",
            "task",
            1.0,
            2.0,
            1,
            0.0,
        )
    )


def test_missing_credential_is_typed_failure(monkeypatch):
    monkeypatch.setattr(legacy, "get_api_key", lambda: "")

    result = _run()

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.code is FailureCode.MISSING_CREDENTIAL


def test_http_success_returns_typed_transcript(monkeypatch):
    monkeypatch.setattr(legacy, "get_api_key", lambda: "sk-test")
    monkeypatch.setattr(legacy, "use_sdk", lambda: False)
    monkeypatch.setattr(legacy, "get_http_client", lambda: _async_value(_Client()))
    monkeypatch.setattr(legacy, "should_reuse_http_client", lambda: True)

    async def send_once(*_args, **_kwargs):
        return TransportAttempt(
            "legacy text", 200, time.time(), {"provider": "legacy"}, None
        )

    monkeypatch.setattr(legacy, "_send_once", send_once)

    result = _run()

    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "legacy text"
    assert result.transport["provider"] == "legacy"


def test_malformed_http_success_is_failure_not_empty(monkeypatch):
    monkeypatch.setattr(legacy, "get_api_key", lambda: "sk-test")
    monkeypatch.setattr(legacy, "use_sdk", lambda: False)
    monkeypatch.setattr(legacy, "get_http_client", lambda: _async_value(_Client()))
    monkeypatch.setattr(legacy, "should_reuse_http_client", lambda: True)

    async def send_once(*_args, **_kwargs):
        return TransportAttempt("", 200, time.time(), {"provider": "legacy"}, None)

    monkeypatch.setattr(legacy, "_send_once", send_once)

    result = _run()

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.code is FailureCode.RESPONSE_PARSE_ERROR


async def _async_value(value):
    return value
