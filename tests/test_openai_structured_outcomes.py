from __future__ import annotations

import asyncio
import io
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from src.provider.domain import (
    FailureCategory,
    FailureCode,
    RevisionStability,
    TranscriptionOutcome,
    TranscriptionRevision,
)
from src.transcribe.openai import openai_transcribe_http as openai_http


class _StreamResponse:
    def __init__(self, status: int, lines: list[str]) -> None:
        self.status_code = status
        self.request = httpx.Request(
            "POST", "https://api.openai.test/v1/audio/transcriptions"
        )
        self._lines = lines

    async def __aenter__(self) -> _StreamResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._lines:
            yield line


class _Client:
    def __init__(
        self,
        *,
        response: httpx.Response | None = None,
        stream: _StreamResponse | None = None,
    ) -> None:
        self.response = response
        self.stream_response = stream

    async def post(self, *args: object, **kwargs: object) -> httpx.Response:
        del args, kwargs
        assert self.response is not None
        return self.response

    def stream(self, *args: object, **kwargs: object) -> _StreamResponse:
        del args, kwargs
        assert self.stream_response is not None
        return self.stream_response

    async def aclose(self) -> None:
        return None


def _response(status: int, text: str) -> httpx.Response:
    request = httpx.Request("POST", "https://api.openai.test/v1/audio/transcriptions")
    return httpx.Response(status, text=text, request=request)


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    client: _Client,
    *,
    incremental: bool = False,
    revision_sink: Any = None,
):
    async def get_client() -> Any:
        return client

    async def close_client(reason: str = "manual") -> None:
        del reason

    monkeypatch.setattr(openai_http, "get_http_client", get_client)
    monkeypatch.setattr(openai_http, "close_http_client", close_client)
    monkeypatch.setattr(openai_http, "should_reuse_http_client", lambda: True)
    return await openai_http.transcribe_with_retries(
        io.BytesIO(b"audio"),
        "audio/wav",
        {"model": "gpt-transcribe"},
        "https://api.openai.test/v1/audio/transcriptions",
        incremental,
        "task-1",
        1.0,
        1.5,
        1,
        0.0,
        revision_sink=revision_sink,
    )


@pytest.mark.parametrize(
    ("status", "category", "code", "retryable"),
    [
        (401, FailureCategory.AUTHENTICATION, FailureCode.AUTHENTICATION_FAILED, False),
        (403, FailureCategory.AUTHORIZATION, FailureCode.PERMISSION_DENIED, False),
        (408, FailureCategory.TIMEOUT, FailureCode.TIMED_OUT, True),
        (429, FailureCategory.RATE_LIMIT, FailureCode.RATE_LIMITED, True),
        (500, FailureCategory.HTTP, FailureCode.UPSTREAM_UNAVAILABLE, True),
        (400, FailureCategory.HTTP, FailureCode.HTTP_ERROR, False),
    ],
)
def test_file_transport_maps_http_failures(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    category: FailureCategory,
    code: FailureCode,
    retryable: bool,
) -> None:
    result = asyncio.run(
        _run(monkeypatch, _Client(response=_response(status, "secret")))
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is category
    assert result.failure.code is code
    assert result.failure.retryable is retryable
    assert result.failure.http_status == status
    assert "secret" not in result.failure.safe_message


def test_file_transport_preserves_empty_network_exception_type_as_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_client() -> Any:
        raise httpx.ReadError("")

    monkeypatch.setattr(openai_http, "get_http_client", fail_client)
    monkeypatch.setattr(openai_http, "should_reuse_http_client", lambda: True)
    result = asyncio.run(
        openai_http.transcribe_with_retries(
            io.BytesIO(b"audio"),
            "audio/wav",
            {"model": "gpt-transcribe"},
            "https://api.openai.test/v1/audio/transcriptions",
            False,
            "task-1",
            1.0,
            1.5,
            1,
            0.0,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.CONNECTION
    assert result.failure.code is FailureCode.CONNECT_FAILED
    assert result.failure.safe_message


def test_file_transport_distinguishes_success_empty_and_malformed_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    success = asyncio.run(
        _run(monkeypatch, _Client(response=_response(200, '{"text":"hello"}')))
    )
    empty = asyncio.run(
        _run(monkeypatch, _Client(response=_response(200, '{"text":""}')))
    )
    malformed = asyncio.run(
        _run(monkeypatch, _Client(response=_response(200, '{"duration":1.0}')))
    )

    assert success.outcome is TranscriptionOutcome.SUCCESS
    assert success.text == "hello"
    assert empty.outcome is TranscriptionOutcome.EMPTY
    assert malformed.outcome is TranscriptionOutcome.FAILURE
    assert malformed.failure is not None
    assert malformed.failure.code is FailureCode.RESPONSE_PARSE_ERROR


def test_sse_error_is_failure_and_never_a_transcript_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revisions: list[TranscriptionRevision] = []

    async def revision_sink(revision: TranscriptionRevision) -> None:
        revisions.append(revision)

    error_event = json.dumps(
        {
            "type": "error",
            "error": {"code": "invalid_request", "message": "sensitive detail"},
        }
    )
    result = asyncio.run(
        _run(
            monkeypatch,
            _Client(stream=_StreamResponse(200, [f"data: {error_event}"])),
            incremental=True,
            revision_sink=revision_sink,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert revisions == []
    assert result.failure is not None
    assert result.failure.category is FailureCategory.PROVIDER
    assert result.failure.code is FailureCode.PROVIDER_ERROR
    assert result.failure.provider_code == "invalid_request"
    assert "sensitive detail" not in result.failure.safe_message


def test_sse_emits_typed_full_text_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revisions: list[TranscriptionRevision] = []

    async def revision_sink(revision: TranscriptionRevision) -> None:
        revisions.append(revision)

    lines = [
        'data: {"delta":"hel"}',
        'data: {"delta":"lo"}',
        "data: [DONE]",
    ]
    result = asyncio.run(
        _run(
            monkeypatch,
            _Client(stream=_StreamResponse(200, lines)),
            incremental=True,
            revision_sink=revision_sink,
        )
    )

    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "hello"
    assert revisions
    assert revisions[0].text == "hel"
    assert revisions[0].stability is RevisionStability.APPEND_ONLY
