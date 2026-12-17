import asyncio
import base64
import io
import json
from types import MappingProxyType, SimpleNamespace

import httpx
import pytest

from src.provider.domain import (
    FailureCategory,
    FailureCode,
    InputMode,
    ModelRef,
    ResolvedModel,
    RevisionStability,
    TranscriptionOutcome,
)
from src.transcribe.contracts import (
    BackendTarget,
    EndpointingOptions,
    HotwordHint,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TextContextItem,
    TextContextKind,
    TimestampGranularity,
)
from src.transcribe.provider_profiles.xiaomi import (
    XIAOMI_PROFILES,
    XiaomiBackendProfile,
)
from src.transcribe.providers import XiaomiProvider, make_provider
from src.transcribe.xiaomi import xiaomi_transcribe_http as xiaomi


def _resolved_model() -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef("xiaomi", "mimo-v2.5-asr"),
        provider_name="Xiaomi MiMo",
        adapter_type="xiaomi",
        model_name="MiMo V2.5 ASR",
        upstream_model="mimo-v2.5-asr",
        input_mode=InputMode.FILE_UPLOAD,
        input_modes=frozenset({InputMode.FILE_UPLOAD}),
        incremental_output=False,
        settings=MappingProxyType({"model": "mimo-v2.5-asr"}),
    )


def _target() -> BackendTarget:
    return BackendTarget(
        gateway="direct",
        endpoint="file_upload",
        provider_slug="xiaomi",
        profile_id="xiaomi",
    )


def test_make_provider_supports_xiaomi():
    assert isinstance(make_provider("xiaomi"), XiaomiProvider)
    assert isinstance(make_provider("mimo"), XiaomiProvider)
    assert isinstance(make_provider("xiaomi-mimo"), XiaomiProvider)


def test_build_chat_completions_url_accepts_openai_style_base_url():
    assert (
        xiaomi.build_chat_completions_url("https://api.xiaomimimo.com/v1")
        == "https://api.xiaomimimo.com/v1/chat/completions"
    )
    assert (
        xiaomi.build_chat_completions_url("https://api.xiaomimimo.com")
        == "https://api.xiaomimimo.com/v1/chat/completions"
    )


def test_infer_audio_format_from_mime():
    assert xiaomi.infer_audio_format("audio/wav") == "wav"
    assert xiaomi.infer_audio_format("audio/x-wav") == "wav"
    assert xiaomi.infer_audio_format("audio/mpeg") == "mp3"
    assert xiaomi.infer_audio_format("application/octet-stream") == "wav"


def test_build_audio_data_url_uses_mime_and_base64():
    audio_b64 = base64.b64encode(b"audio").decode("ascii")

    assert (
        xiaomi.build_audio_data_url("audio/mpeg", audio_b64)
        == f"data:audio/mpeg;base64,{audio_b64}"
    )


def test_build_request_body_includes_xiaomi_chat_audio_shape(monkeypatch):
    monkeypatch.setattr(xiaomi, "get_model", lambda: "mimo-v2.5-asr")
    monkeypatch.setattr(xiaomi, "get_language", lambda: "auto")
    monkeypatch.setattr(xiaomi, "is_streaming_enabled", lambda: True)

    audio_b64 = base64.b64encode(b"audio").decode("ascii")
    body = xiaomi.build_request_body("audio/mpeg", audio_b64)

    assert body == {
        "model": "mimo-v2.5-asr",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": f"data:audio/mpeg;base64,{audio_b64}",
                        },
                    },
                ],
            }
        ],
        "asr_options": {
            "language": "auto",
        },
        "stream": True,
    }


def test_build_request_body_does_not_send_legacy_prompt_setting(monkeypatch):
    monkeypatch.setattr(xiaomi, "get_model", lambda: "mimo-v2.5-asr")
    monkeypatch.setattr(xiaomi, "get_language", lambda: "zh")
    monkeypatch.setattr(
        xiaomi,
        "ps_get_str",
        lambda key, **kwargs: (
            "true" if key == "send_prompt" else "Use this vocabulary: CapsWriter."
        ),
    )

    audio_b64 = base64.b64encode(b"audio").decode("ascii")
    body = xiaomi.build_request_body("audio/wav", audio_b64)

    assert body["messages"][0]["content"] == [
        {
            "type": "input_audio",
            "input_audio": {
                "data": f"data:audio/wav;base64,{audio_b64}",
            },
        }
    ]
    assert body["asr_options"] == {"language": "zh"}


def test_xiaomi_profile_declares_generic_controls_unsupported():
    profile = XiaomiBackendProfile()

    capabilities = profile.capabilities(_target(), _resolved_model())

    assert capabilities.background.status is SupportStatus.UNSUPPORTED
    assert capabilities.text_context.status is SupportStatus.UNSUPPORTED
    assert capabilities.hotwords.status is SupportStatus.UNSUPPORTED
    assert capabilities.language_hints.status is SupportStatus.UNSUPPORTED
    assert all(
        feature.status is SupportStatus.UNSUPPORTED
        for feature in capabilities.output_options.values()
    )
    assert capabilities.dynamic_context_update is False
    assert tuple(XIAOMI_PROFILES) == ("xiaomi",)
    assert isinstance(XIAOMI_PROFILES["xiaomi"], XiaomiBackendProfile)


def test_xiaomi_profile_omits_context_and_output_options_from_projection():
    profile = XiaomiBackendProfile()
    context = RecognitionContext(
        background="Technical dictation",
        text_items=(
            TextContextItem(TextContextKind.FOREGROUND_TEXT, "CapsWriter settings"),
        ),
        hotwords=(HotwordHint("CapsWriter"),),
        language_hints=("zh", "en"),
    )
    options = RecognitionOptions(
        punctuation=True,
        text_normalization=True,
        disfluency_removal=True,
        timestamps=TimestampGranularity.WORD,
        diarization=True,
        audio_events=True,
        endpointing=EndpointingOptions(enabled=True, silence_ms=500),
    )

    projection = profile.project(_target(), _resolved_model(), context, options)

    assert dict(projection.payload) == {}
    assert projection.report.encoded == ()
    assert projection.report.omitted == (
        "background",
        "text_context",
        "hotwords",
        "language_hints",
        "options.punctuation",
        "options.text_normalization",
        "options.disfluency_removal",
        "options.timestamps.word",
        "options.diarization",
        "options.audio_events",
        "options.endpointing.enabled",
        "options.endpointing.silence_ms",
    )
    assert projection.report.unsupported == projection.report.omitted
    assert projection.report.target_slug == "xiaomi"


def test_get_language_falls_back_to_auto(monkeypatch):
    monkeypatch.setattr(xiaomi, "ps_get_str", lambda *args, **kwargs: "ja")

    assert xiaomi.get_language() == "auto"


def test_build_headers_defaults_to_api_key(monkeypatch):
    monkeypatch.setattr(xiaomi, "get_auth_header_mode", lambda: "api-key")

    headers = xiaomi.build_headers("sk-test")

    assert headers["api-key"] == "sk-test"
    assert "Authorization" not in headers
    assert headers["Content-Type"] == "application/json"


def test_build_headers_requests_sse_for_streaming(monkeypatch):
    monkeypatch.setattr(xiaomi, "get_auth_header_mode", lambda: "api-key")

    headers = xiaomi.build_headers("sk-test", stream=True)

    assert headers["Accept"] == "text/event-stream"


def test_build_headers_supports_bearer(monkeypatch):
    monkeypatch.setattr(xiaomi, "get_auth_header_mode", lambda: "bearer")

    headers = xiaomi.build_headers("sk-test")

    assert headers["Authorization"] == "Bearer sk-test"
    assert "api-key" not in headers


def test_auth_header_defaults_to_bearer(monkeypatch):
    monkeypatch.setattr(xiaomi, "ps_get_str", lambda *args, **kwargs: None)

    assert xiaomi.get_auth_header_mode() == "bearer"


def test_get_api_key_accepts_mimo_environment_name(monkeypatch):
    monkeypatch.setattr(xiaomi, "ps_get_str", lambda *args, **kwargs: "")
    monkeypatch.setenv("MIMO_API_KEY", "mimo-test")
    monkeypatch.delenv("XIAOMI_API_KEY", raising=False)

    assert xiaomi.get_api_key() == "mimo-test"


def test_extract_text_reads_chat_completion_message():
    class DummyResponse:
        text = '{"choices":[{"message":{"content":"hello world"}}]}'

        def json(self):
            return {"choices": [{"message": {"content": "hello world"}}]}

    assert xiaomi._extract_text(DummyResponse()) == (True, "hello world")


def test_extract_stream_text_reads_openai_chat_delta():
    text, is_delta = xiaomi._extract_stream_text(
        {"choices": [{"delta": {"content": "hello"}}]}
    )

    assert text == "hello"
    assert is_delta is True


@pytest.mark.parametrize(
    "interval,expected", [(0.1, ["hello", "hello world"]), (0.01, ["hello"])]
)
def test_stream_transcribe_joins_deltas_and_emits_cumulative_text(
    monkeypatch, interval, expected
):
    events = [
        {"choices": [{"delta": {"content": "hello"}}]},
        {"choices": [{"delta": {"content": " world"}}]},
    ]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    body += "data: [DONE]\n\n"
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=body,
            request=request,
        )
    )
    emitted = []

    async def capture_revision(revision):
        emitted.append(revision)

    timestamps = iter([10.0, 10.0, 10.1, 10.2, 10.3])
    ticks = iter([1.0, 1.0 + interval])
    monkeypatch.setattr(
        xiaomi,
        "time",
        SimpleNamespace(
            time=lambda: next(timestamps, 10.3), monotonic=lambda: next(ticks)
        ),
    )

    async def run_case():
        async with httpx.AsyncClient(transport=transport) as client:
            return await xiaomi.stream_transcribe(
                client,
                "https://example.test/v1/chat/completions",
                {},
                {"stream": True},
                1.0,
                attempt=1,
                revision_sink=capture_revision,
            )

    result = asyncio.run(run_case())

    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "hello world"
    assert result.timing.submitted_at == 10.0
    assert result.timing.completed_at >= 10.1
    assert [revision.text for revision in emitted] == expected
    assert all(revision.emitted_at >= 10 for revision in emitted)
    assert all(
        revision.stability is RevisionStability.REVISABLE for revision in emitted
    )


def test_stream_provider_error_never_reaches_revision_sink():
    body = (
        'data: {"type":"error","error":{"code":"rate_limited",'
        '"message":"private upstream detail"}}\n\n'
        "data: [DONE]\n\n"
    )
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=body, request=request)
    )
    revisions = []

    async def capture_revision(revision):
        revisions.append(revision)

    async def run_case():
        async with httpx.AsyncClient(transport=transport) as client:
            return await xiaomi.stream_transcribe(
                client,
                "https://example.test/v1/chat/completions",
                {},
                {"stream": True},
                1.0,
                attempt=1,
                revision_sink=capture_revision,
            )

    result = asyncio.run(run_case())

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.PROVIDER
    assert result.failure.code is FailureCode.PROVIDER_ERROR
    assert result.failure.provider_code == "rate_limited"
    assert "private upstream detail" not in result.failure.safe_message
    assert revisions == []


def test_stream_without_completion_is_failure_even_after_partial():
    body = 'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=body, request=request)
    )
    revisions = []

    async def capture_revision(revision):
        revisions.append(revision)

    async def run_case():
        async with httpx.AsyncClient(transport=transport) as client:
            return await xiaomi.stream_transcribe(
                client,
                "https://example.test/v1/chat/completions",
                {},
                {"stream": True},
                1.0,
                attempt=1,
                revision_sink=capture_revision,
            )

    result = asyncio.run(run_case())

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.PROTOCOL
    assert [revision.text for revision in revisions] == ["partial"]


def test_stream_done_without_text_is_confirmed_empty():
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text="data: [DONE]\n\n", request=request)
    )

    async def run_case():
        async with httpx.AsyncClient(transport=transport) as client:
            return await xiaomi.stream_transcribe(
                client,
                "https://example.test/v1/chat/completions",
                {},
                {"stream": True},
                1.0,
                attempt=1,
            )

    result = asyncio.run(run_case())

    assert result.outcome is TranscriptionOutcome.EMPTY
    assert result.text == ""


def test_missing_api_key_is_structured_failure(monkeypatch):
    monkeypatch.setattr(xiaomi, "get_api_key", lambda: "")

    result = asyncio.run(
        xiaomi.transcribe_with_retries(
            io.BytesIO(b"audio"), "audio/wav", "task-1", 1.0, 2.0, 1, 0.0
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.timing.submitted_at is None
    assert result.failure is not None
    assert result.failure.category is FailureCategory.CONFIGURATION
    assert result.failure.code is FailureCode.MISSING_CREDENTIAL
    assert result.failure.retryable is False


def test_empty_audio_is_invalid_input_before_submit(monkeypatch):
    monkeypatch.setattr(xiaomi, "get_api_key", lambda: "test-key")

    result = asyncio.run(
        xiaomi.transcribe_with_retries(
            io.BytesIO(), "audio/wav", "task-1", 1.0, 2.0, 1, 0.0
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.timing.submitted_at is None
    assert result.failure is not None
    assert result.failure.category is FailureCategory.INPUT
    assert result.failure.code is FailureCode.INVALID_INPUT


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
def test_http_status_failure_mapping(status, category, code, retryable):
    failure = xiaomi._failure_for_status(status)

    assert failure.category is category
    assert failure.code is code
    assert failure.retryable is retryable
    assert failure.http_status == status


def test_nonstream_empty_transcript_is_empty_outcome(monkeypatch):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={"choices": [{"message": {"content": "  "}}]},
            request=request,
        )
    )
    monkeypatch.setattr(xiaomi, "get_api_key", lambda: "test-key")
    monkeypatch.setattr(xiaomi, "is_streaming_enabled", lambda: False)

    async def run_case():
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(xiaomi, "get_http_client", lambda: client)
            return await xiaomi.transcribe_with_retries(
                io.BytesIO(b"audio"),
                "audio/wav",
                "task-1",
                1.0,
                2.0,
                1,
                0.0,
            )

    result = asyncio.run(run_case())

    assert result.outcome is TranscriptionOutcome.EMPTY
    assert result.text == ""


def test_nonstream_missing_transcript_is_response_failure(monkeypatch):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"usage": {}}, request=request)
    )
    monkeypatch.setattr(xiaomi, "get_api_key", lambda: "test-key")
    monkeypatch.setattr(xiaomi, "is_streaming_enabled", lambda: False)

    async def run_case():
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(xiaomi, "get_http_client", lambda: client)
            return await xiaomi.transcribe_with_retries(
                io.BytesIO(b"audio"),
                "audio/wav",
                "task-1",
                1.0,
                2.0,
                1,
                0.0,
            )

    result = asyncio.run(run_case())

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.RESPONSE
    assert result.failure.code is FailureCode.RESPONSE_PARSE_ERROR


@pytest.mark.parametrize(
    ("exception", "category", "code"),
    [
        (httpx.ReadError(""), FailureCategory.CONNECTION, FailureCode.CONNECT_FAILED),
        (httpx.ReadTimeout(""), FailureCategory.TIMEOUT, FailureCode.TIMED_OUT),
        (
            httpx.RemoteProtocolError(""),
            FailureCategory.PROTOCOL,
            FailureCode.PROTOCOL_ERROR,
        ),
    ],
)
def test_empty_message_network_exception_has_safe_failure(
    monkeypatch, caplog, exception, category, code
):
    class FailingClient:
        async def post(self, *args, **kwargs):
            raise exception

    monkeypatch.setattr(xiaomi, "get_api_key", lambda: "test-key")
    monkeypatch.setattr(xiaomi, "is_streaming_enabled", lambda: False)
    monkeypatch.setattr(xiaomi, "get_http_client", FailingClient)
    monkeypatch.setattr(xiaomi, "close_http_client", lambda: asyncio.sleep(0))

    with caplog.at_level("ERROR", logger="capswriter.transcribe.xiaomi"):
        result = asyncio.run(
            xiaomi.transcribe_with_retries(
                io.BytesIO(b"audio"),
                "audio/wav",
                "task-1",
                1.0,
                2.0,
                1,
                0.0,
            )
        )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is category
    assert result.failure.code is code
    assert result.failure.safe_message.strip()
    assert type(exception).__name__ in caplog.text
