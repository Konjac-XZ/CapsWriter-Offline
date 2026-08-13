from __future__ import annotations

import asyncio
import io
import time
from typing import Any

import httpx
import pytest

from src.provider.domain import FailureCategory, FailureCode, TranscriptionOutcome
from src.transcribe.gemini import gemini_transcribe_http as gemini


def _run_transcription() -> Any:
    started = time.time()
    return asyncio.run(
        gemini.transcribe_with_retries(
            io.BytesIO(b"audio"),
            "audio/wav",
            "task-gemini",
            started,
            started,
            0,
            0.0,
        )
    )


def test_missing_credential_is_failure_not_transcript(monkeypatch) -> None:
    monkeypatch.setattr(gemini, "get_api_key", lambda: "")

    result = _run_transcription()

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.CONFIGURATION
    assert result.failure.code is FailureCode.MISSING_CREDENTIAL
    assert result.timing.submitted_at is None


def test_empty_network_exception_has_stable_failure_message(monkeypatch) -> None:
    class Client:
        async def post(self, *args, **kwargs):
            request = httpx.Request("POST", "https://example.invalid")
            raise httpx.ReadError("", request=request)

    monkeypatch.setattr(gemini, "get_api_key", lambda: "key")
    monkeypatch.setattr(gemini, "get_http_client", Client)

    result = _run_transcription()

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.CONNECTION
    assert result.failure.code is FailureCode.CONNECT_FAILED
    assert result.failure.safe_message
    assert not result.failure.safe_message.endswith(":")


def test_malformed_success_response_is_failure(monkeypatch) -> None:
    class Response:
        status_code = 200
        http_version = "HTTP/2"

        def json(self) -> dict[str, Any]:
            return {"candidates": []}

    class Client:
        async def post(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(gemini, "get_api_key", lambda: "key")
    monkeypatch.setattr(gemini, "get_http_client", Client)

    result = _run_transcription()

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.category is FailureCategory.RESPONSE
    assert result.failure.code is FailureCode.RESPONSE_PARSE_ERROR


@pytest.mark.parametrize(
    ("status", "category", "code", "retryable"),
    [
        (401, FailureCategory.AUTHENTICATION, FailureCode.AUTHENTICATION_FAILED, False),
        (403, FailureCategory.AUTHORIZATION, FailureCode.PERMISSION_DENIED, False),
        (408, FailureCategory.TIMEOUT, FailureCode.TIMED_OUT, True),
        (429, FailureCategory.RATE_LIMIT, FailureCode.RATE_LIMITED, True),
        (500, FailureCategory.HTTP, FailureCode.UPSTREAM_UNAVAILABLE, True),
        (422, FailureCategory.HTTP, FailureCode.HTTP_ERROR, False),
    ],
)
def test_http_failure_mapping(monkeypatch, status, category, code, retryable) -> None:
    class Response:
        status_code = status
        http_version = "HTTP/2"

        def json(self) -> dict[str, Any]:
            return {"error": {"status": "UPSTREAM_CODE", "message": "ignored"}}

    class Client:
        async def post(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(gemini, "get_api_key", lambda: "key")
    monkeypatch.setattr(gemini, "get_http_client", Client)

    result = _run_transcription()

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.category is category
    assert result.failure.code is code
    assert result.failure.retryable is retryable
    assert result.failure.http_status == status
    assert result.failure.provider_code == "UPSTREAM_CODE"
    assert result.text == ""


def test_explicit_empty_text_is_empty_outcome(monkeypatch) -> None:
    class Response:
        status_code = 200
        http_version = "HTTP/2"

        def json(self) -> dict[str, Any]:
            return {"candidates": [{"content": {"parts": [{"text": ""}]}}]}

    class Client:
        async def post(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(gemini, "get_api_key", lambda: "key")
    monkeypatch.setattr(gemini, "get_http_client", Client)

    result = _run_transcription()

    assert result.outcome is TranscriptionOutcome.EMPTY
    assert result.text == ""
    assert result.failure is None
