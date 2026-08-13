from __future__ import annotations

import asyncio
import io
import time
from typing import Any

import httpx
import pytest

from src.provider.domain import (
    FailureCategory,
    FailureCode,
    RevisionStability,
    TranscriptionOutcome,
)
from src.transcribe.vercel_ai_gateway import vercel_transcribe as vercel


class _Response:
    def __init__(self, status: int, payload: Any) -> None:
        self.status_code = status
        self._payload = payload

    def json(self) -> Any:
        return self._payload


def _run_file(monkeypatch, response: _Response | BaseException):
    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            if isinstance(response, BaseException):
                raise response
            return response

    monkeypatch.setattr(vercel.httpx, "AsyncClient", lambda **kwargs: Client())
    monkeypatch.setattr(vercel, "get_api_key", lambda: "key")
    started = time.time()
    return asyncio.run(
        vercel.transcribe_with_retries(
            io.BytesIO(b"audio"),
            "audio/wav",
            "task-vercel",
            started,
            started,
            1,
            0.0,
        )
    )


def test_file_transport_distinguishes_empty_from_missing_text(monkeypatch) -> None:
    empty = _run_file(monkeypatch, _Response(200, {"text": "  "}))
    assert empty.outcome is TranscriptionOutcome.EMPTY
    assert empty.text == ""

    malformed = _run_file(monkeypatch, _Response(200, {}))
    assert malformed.outcome is TranscriptionOutcome.FAILURE
    assert malformed.failure is not None
    assert malformed.failure.category is FailureCategory.RESPONSE
    assert malformed.failure.code is FailureCode.RESPONSE_PARSE_ERROR


def test_file_transport_missing_credential_fails_before_submit(monkeypatch) -> None:
    def missing_key() -> str:
        raise RuntimeError("AI_GATEWAY_API_KEY is required")

    monkeypatch.setattr(vercel, "get_api_key", missing_key)
    started = time.time()
    result = asyncio.run(
        vercel.transcribe_with_retries(
            io.BytesIO(b"audio"),
            "audio/wav",
            "task-vercel",
            started,
            started,
            1,
            0.0,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.category is FailureCategory.CONFIGURATION
    assert result.failure.code is FailureCode.MISSING_CREDENTIAL
    assert result.timing.submitted_at is None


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
def test_file_transport_maps_http_failures(
    monkeypatch, status, category, code, retryable
) -> None:
    result = _run_file(monkeypatch, _Response(status, {"error": "ignored"}))

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.category is category
    assert result.failure.code is code
    assert result.failure.retryable is retryable
    assert result.failure.http_status == status
    assert result.text == ""


def test_file_transport_empty_exception_message_is_not_transcript(monkeypatch) -> None:
    error = httpx.ReadError(
        "", request=httpx.Request("POST", "https://example.invalid")
    )
    result = _run_file(monkeypatch, error)

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.CONNECTION
    assert result.failure.safe_message
    assert not result.failure.safe_message.endswith(":")
    assert "error" not in result.transport


def test_stream_routes_revisions_and_never_emits_error_payload() -> None:
    async def run():
        revisions = []

        async def sink(revision):
            revisions.append(revision)

        session = vercel.VercelAIStreamingSession(
            "task-live", time.time(), revision_sink=sink
        )
        await session._handle_part({"type": "transcript-delta", "delta": "Hello"})
        await session._handle_part(
            {"type": "transcript-partial", "text": "Hello there"}
        )
        with pytest.raises(vercel.VercelAIGatewayProviderError):
            await session._handle_part(
                {
                    "type": "error",
                    "error": {"code": "upstream_failed", "message": "secret"},
                }
            )
        return revisions

    revisions = asyncio.run(run())
    assert [item.text for item in revisions] == ["Hello", "Hello there"]
    assert [item.stability for item in revisions] == [
        RevisionStability.APPEND_ONLY,
        RevisionStability.REVISABLE,
    ]


def test_close_consumes_receiver_exception_even_when_already_done() -> None:
    async def run() -> None:
        session = vercel.VercelAIStreamingSession("task-live", time.time())

        async def fail() -> str:
            raise RuntimeError("receiver failed")

        receiver = asyncio.create_task(fail())
        await asyncio.sleep(0)
        assert receiver.done()
        session._receiver = receiver
        await session.cancel()
        assert receiver.exception() is not None

    asyncio.run(run())
