import asyncio
from unittest.mock import AsyncMock
import io
import sys
from types import SimpleNamespace

import httpx

from src.provider.domain import (
    FailureCategory,
    FailureCode,
    TranscriptionOutcome,
)
from src.transcribe.elevenlabs import elevenlabs_transcribe_http as elevenlabs
from src.transcribe.replicate import replicate_transcribe_http as replicate_transport
from src.transcribe.soniox import soniox_transcribe_http as soniox_http
from src.transcribe.soniox import soniox_transcribe_ws as soniox_ws


class _HttpClient:
    def __init__(self, response: httpx.Response | BaseException) -> None:
        self.response = response

    async def post(self, *_args, **_kwargs):
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


def _response(status: int, payload: object) -> httpx.Response:
    return httpx.Response(
        status,
        json=payload,
        request=httpx.Request("POST", "https://provider.invalid/transcribe"),
    )


def test_elevenlabs_empty_message_network_error_is_typed_failure(monkeypatch):
    request = httpx.Request("POST", "https://provider.invalid/transcribe")
    client = _HttpClient(httpx.ReadError("", request=request))
    monkeypatch.setattr(elevenlabs, "get_http_client", lambda: _async_value(client))
    monkeypatch.setattr(elevenlabs, "close_http_client", _async_none)

    result = asyncio.run(
        elevenlabs.transcribe_with_retries(
            io.BytesIO(b"audio"), "audio/mpeg", "task", 1.0, 2.0, 1, 0.0
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.CONNECTION
    assert result.failure.code is FailureCode.CONNECT_FAILED
    assert result.failure.provider_code == "ReadError"


def test_elevenlabs_http_auth_error_is_not_transcript(monkeypatch):
    client = _HttpClient(_response(401, {"detail": "secret upstream detail"}))
    monkeypatch.setattr(elevenlabs, "get_http_client", lambda: _async_value(client))

    result = asyncio.run(
        elevenlabs.transcribe_with_retries(
            io.BytesIO(b"audio"), "audio/mpeg", "task", 1.0, 2.0, 1, 0.0
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.code is FailureCode.AUTHENTICATION_FAILED
    assert result.failure.http_status == 401


def test_elevenlabs_malformed_success_is_response_failure(monkeypatch):
    client = _HttpClient(_response(200, {"unexpected": "not transcript"}))
    monkeypatch.setattr(elevenlabs, "get_http_client", lambda: _async_value(client))

    result = asyncio.run(
        elevenlabs.transcribe_with_retries(
            io.BytesIO(b"audio"), "audio/mpeg", "task", 1.0, 2.0, 1, 0.0
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.code is FailureCode.RESPONSE_PARSE_ERROR


def test_replicate_stream_uses_revision_sink(monkeypatch):
    async def stream():
        yield "hello"
        yield " world"

    monkeypatch.setattr(replicate_transport, "_ensure_token", lambda: None)
    monkeypatch.setattr(replicate_transport, "_replicate_debug", lambda: False)
    monkeypatch.setitem(
        sys.modules,
        "replicate",
        SimpleNamespace(async_stream=AsyncMock(return_value=stream())),
    )
    revisions = []

    async def revision_sink(revision):
        revisions.append(revision)

    result = asyncio.run(
        replicate_transport.transcribe_with_retries(
            io.BytesIO(b"audio"),
            "audio/mpeg",
            "en",
            True,
            "task",
            1.0,
            2.0,
            1,
            0.0,
            revision_sink=revision_sink,
        )
    )

    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "hello world"
    assert revisions
    assert revisions[0].text == "hello"


def test_replicate_error_payload_never_becomes_text(monkeypatch):
    monkeypatch.setattr(replicate_transport, "_ensure_token", lambda: None)
    monkeypatch.setattr(replicate_transport, "_replicate_debug", lambda: False)
    monkeypatch.setitem(
        sys.modules,
        "replicate",
        SimpleNamespace(async_run=AsyncMock(return_value={"error": "upstream detail"})),
    )

    result = asyncio.run(
        replicate_transport.transcribe_with_retries(
            io.BytesIO(b"audio"),
            "audio/mpeg",
            "en",
            False,
            "task",
            1.0,
            2.0,
            1,
            0.0,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.code is FailureCode.RESPONSE_PARSE_ERROR


def test_replicate_http_status_maps_to_stable_failure(monkeypatch):
    class _ReplicateRateLimitError(Exception):
        status = 429

    def raise_rate_limit(*_args, **_kwargs):
        raise _ReplicateRateLimitError("")

    monkeypatch.setattr(replicate_transport, "_ensure_token", lambda: None)
    monkeypatch.setattr(replicate_transport, "_replicate_debug", lambda: False)
    monkeypatch.setitem(
        sys.modules,
        "replicate",
        SimpleNamespace(async_run=AsyncMock(side_effect=raise_rate_limit)),
    )

    result = asyncio.run(
        replicate_transport.transcribe_with_retries(
            io.BytesIO(b"audio"),
            "audio/mpeg",
            "en",
            False,
            "task",
            1.0,
            2.0,
            1,
            0.0,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.code is FailureCode.RATE_LIMITED
    assert result.failure.http_status == 429
    assert result.failure.retryable is True


def test_soniox_rest_job_error_is_typed_failure(monkeypatch):
    monkeypatch.setattr(soniox_http, "get_http_client", lambda: _async_value(object()))
    monkeypatch.setattr(
        soniox_http,
        "_upload_audio_file",
        lambda *_args: _async_value(("file-id", 201)),
    )
    monkeypatch.setattr(
        soniox_http,
        "_create_transcription",
        lambda *_args: _async_value(("transcription-id", 201, "queued")),
    )
    monkeypatch.setattr(
        soniox_http,
        "_get_transcription_status",
        lambda *_args: _async_value(("error", 200, "private provider message")),
    )

    result = asyncio.run(
        soniox_http.transcribe_with_retries(
            io.BytesIO(b"audio"), "audio/mpeg", "task", 1.0, 2.0, 1, 0.0
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.code is FailureCode.PROVIDER_ERROR
    assert result.failure.provider_code == "job_error"


def test_soniox_websocket_error_event_never_reaches_revision_sink(monkeypatch):
    websocket = _FakeWebSocket(
        ['{"error_code":"bad_audio","error_message":"private detail"}']
    )
    monkeypatch.setattr("websockets.connect", lambda *_args, **_kwargs: websocket)
    monkeypatch.setattr(soniox_ws, "_get_api_key", lambda: "secret")
    revisions = []

    async def revision_sink(revision):
        revisions.append(revision)

    result = asyncio.run(
        soniox_ws.transcribe_with_retries(
            io.BytesIO(b"audio"),
            "audio/mpeg",
            True,
            "task",
            1.0,
            2.0,
            1,
            0.0,
            revision_sink=revision_sink,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.code is FailureCode.PROVIDER_ERROR
    assert revisions == []


class _FakeWebSocket:
    def __init__(self, messages: list[str]) -> None:
        self.messages = iter(messages)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def send(self, _value):
        return None

    async def recv(self):
        return next(self.messages)


async def _async_value(value):
    return value


async def _async_none():
    return None
