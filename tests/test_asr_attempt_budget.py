import asyncio
import io
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.provider.domain import TranscriptionOutcome
from src.transcribe.qwen_audio import qwen_audio_transcribe_http as qwen
from src.transcribe.qwen_audio_legacy import qwen_audio_legacy_transcribe_http as legacy
from src.transcribe.replicate import replicate_transcribe_http as replicate


@pytest.mark.parametrize(
    ("status", "limit", "expected"),
    [
        (401, 3, ["stream"]),
        (429, 1, ["stream"]),
        (429, 2, ["stream", "batch"]),
        (429, 0, ["stream"]),
    ],
)
def test_replicate_stream_and_batch_share_attempts(
    monkeypatch, status, limit, expected
):
    calls = []

    class Error(Exception):
        status: int

    def reject(*args, **kwargs):
        calls.append("stream")
        exc = Error()
        exc.status = status
        raise exc

    def finish(*args, **kwargs):
        calls.append("batch")
        return "ok"

    monkeypatch.setattr(replicate, "_ensure_token", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "replicate",
        SimpleNamespace(
            stream=reject,
            run=finish,
            async_stream=AsyncMock(side_effect=reject),
            async_run=AsyncMock(side_effect=finish),
        ),
    )
    result = asyncio.run(
        replicate.transcribe_with_retries(
            io.BytesIO(b"audio"), "audio/mpeg", "en", True, "task", 1, 2, limit, 0
        )
    )
    assert calls == expected
    assert result.outcome is (
        TranscriptionOutcome.SUCCESS
        if "batch" in expected
        else TranscriptionOutcome.FAILURE
    )


@pytest.mark.parametrize(
    "status", [401, 403, 408, 409, 429, 499, 500, 501, 502, 503, 504]
)
def test_qwen_retries_agree_with_public_failure(status):
    result = qwen._http_failure_result(status, 0, 1, 2, {})
    assert result.failure is not None
    assert result.failure.retryable == qwen._should_retry(status)
    assert legacy._failure_from_status(status).retryable == legacy._should_retry(status)


def test_qwen_sdk_fallback_closes_nonreusable_client(monkeypatch):
    from src.transcribe.qwen_audio_legacy.sdk_transport import TransportAttempt

    client = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr(
        legacy, "time", SimpleNamespace(time=lambda: 2.0, monotonic=lambda: 1.0)
    )
    monkeypatch.setattr(legacy, "get_api_key", lambda: "test")
    monkeypatch.setattr(legacy, "use_sdk", lambda: True)
    monkeypatch.setattr(
        legacy,
        "send_with_sdk",
        AsyncMock(
            return_value=TransportAttempt(
                "",
                503,
                3.0,
                {"qwen_audio_legacy_sdk_import_error": "missing"},
                "missing",
            )
        ),
    )
    monkeypatch.setattr(legacy, "get_http_client", AsyncMock(return_value=client))
    monkeypatch.setattr(legacy, "should_reuse_http_client", lambda: False)
    monkeypatch.setattr(
        legacy,
        "_send_once",
        AsyncMock(return_value=TransportAttempt("ok", 200, 4.0, {}, None)),
    )
    result = asyncio.run(
        legacy.transcribe_with_retries(
            io.BytesIO(b"audio"), "audio/wav", "task", 1, 2, 1, 0
        )
    )
    assert result.text == "ok"
    client.aclose.assert_awaited_once()


def test_replicate_cancellation_stops_before_batch_retry(monkeypatch):
    async def run():
        entered = asyncio.Event()

        async def stream(*args, **kwargs):
            entered.set()
            await asyncio.Future()

        batch = AsyncMock()
        monkeypatch.setattr(replicate, "_ensure_token", lambda: None)
        monkeypatch.setitem(
            sys.modules,
            "replicate",
            SimpleNamespace(async_stream=stream, async_run=batch),
        )
        task = asyncio.create_task(
            replicate.transcribe_with_retries(
                io.BytesIO(b"audio"), "audio/mpeg", "en", True, "task", 1, 2, 3, 0
            )
        )
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        result = await task
        assert result.outcome is TranscriptionOutcome.CANCELLED
        batch.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("status", [401, 503])
def test_qwen_sdk_rejects_text_on_non_success_even_without_error_field(
    monkeypatch, status
):
    import time

    from src.transcribe.qwen_audio_legacy.sdk_transport import TransportAttempt

    monkeypatch.setattr(legacy, "get_api_key", lambda: "fake")
    monkeypatch.setattr(legacy, "use_sdk", lambda: True)
    monkeypatch.setattr(legacy, "close_http_client", AsyncMock())
    send = AsyncMock(
        side_effect=[
            TransportAttempt("error body", status, time.time() + 1, {}, None),
            TransportAttempt("transcript", 200, time.time() + 2, {}, None),
        ]
    )
    monkeypatch.setattr(legacy, "send_with_sdk", send)
    result = asyncio.run(
        legacy.transcribe_with_retries(
            io.BytesIO(b"audio"), "audio/wav", "task", 1, 2, 2, 0
        )
    )
    if status == 401:
        assert result.failure is not None and not result.failure.retryable
        assert not result.text
        send.assert_awaited_once()
    else:
        assert send.await_count == 2
        assert result.text == "transcript"
