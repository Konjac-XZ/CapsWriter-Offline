import asyncio
import base64
import json
from types import MappingProxyType
from typing import Any, cast

import httpx

from src.infra.cosmic import Cosmic
from src.provider.domain import InputMode, ModelRef, ResolvedModel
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

    assert xiaomi._extract_text(DummyResponse()) == "hello world"


def test_extract_stream_text_reads_openai_chat_delta():
    text, is_delta = xiaomi._extract_stream_text(
        {"choices": [{"delta": {"content": "hello"}}]}
    )

    assert text == "hello"
    assert is_delta is True


def test_stream_transcribe_joins_deltas_and_emits_cumulative_text(monkeypatch):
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

    async def capture_delta(*args):
        emitted.append(args[1])

    monkeypatch.setattr(xiaomi, "_emit_transcript_delta", capture_delta)
    timestamps = iter([10.0, 10.0, 10.1, 10.2, 10.3])
    monkeypatch.setattr(xiaomi.time, "time", lambda: next(timestamps))

    async def run_case():
        async with httpx.AsyncClient(transport=transport) as client:
            return await xiaomi.stream_transcribe(
                client,
                "https://example.test/v1/chat/completions",
                {},
                {"stream": True},
                "task-1",
                1.0,
                2.0,
            )

    text, status, t_submit, t_complete, _ = asyncio.run(run_case())

    assert text == "hello world"
    assert status == 200
    assert t_submit == 10.0
    assert t_complete == 10.3
    assert emitted == ["hello", "hello world"]


def test_xiaomi_cumulative_delta_is_marked_as_full_text_revision():
    messages = []

    class Queue:
        async def put(self, message):
            messages.append(message)

    missing = object()
    original_queue = getattr(Cosmic, "queue_out", missing)
    Cosmic.queue_out = cast(Any, Queue())
    try:
        asyncio.run(xiaomi._emit_transcript_delta("task-1", "累计全文", 1.0, 2.0, 3.0))
    finally:
        if original_queue is missing:
            delattr(Cosmic, "queue_out")
        else:
            Cosmic.queue_out = cast(Any, original_queue)

    assert messages[0]["transcript_revision_mode"] == "full_text"
