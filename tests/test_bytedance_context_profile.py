from __future__ import annotations

import json
from types import MappingProxyType

from src.provider.domain import InputMode, ModelRef, ResolvedModel
from src.transcribe.bytedance import bytedance_transcribe_http as bytedance_http
from src.transcribe.bytedance import bytedance_transcribe_ws as bytedance_ws
from src.transcribe.contracts import (
    BackendTarget,
    EndpointingOptions,
    HotwordHint,
    MappingKind,
    PreparedRequestExtensions,
    RecognitionContext,
    RecognitionOptions,
    TextContextItem,
    TextContextKind,
    TimestampGranularity,
)
from src.transcribe.provider_profiles.bytedance import (
    BYTEDANCE_PROFILES,
    ByteDanceBackendProfile,
)


def _model(mode: InputMode) -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef("bytedance", "doubao-seed-asr-2.0"),
        provider_name="ByteDance Volcengine",
        adapter_type="bytedance",
        model_name="doubao-seed-asr-2.0",
        upstream_model="default",
        input_mode=mode,
        input_modes=frozenset({InputMode.FILE_UPLOAD, InputMode.LIVE_AUDIO}),
        incremental_output=False,
        settings=MappingProxyType({"model": "default"}),
    )


def _target(profile_id: str, mode: InputMode) -> BackendTarget:
    return BackendTarget(
        gateway="direct",
        endpoint=mode.value,
        provider_slug="bytedance",
        profile_id=profile_id,
    )


def _extensions(profile_id: str, mode: InputMode) -> PreparedRequestExtensions:
    profile = BYTEDANCE_PROFILES[profile_id]
    target = _target(profile_id, mode)
    projection = profile.project(
        target,
        _model(mode),
        RecognitionContext(
            background="技术会议，讨论 CapsWriter",
            text_items=(
                TextContextItem(
                    TextContextKind.PRIOR_USER_TRANSCRIPT,
                    "最近一轮用户提问",
                ),
                TextContextItem(
                    TextContextKind.PRIOR_ASSISTANT_REPLY,
                    "最近一轮助手回答",
                ),
            ),
            hotwords=(HotwordHint("CapsWriter"), HotwordHint("豆包")),
            language_hints=("zh-cn",),
        ),
        RecognitionOptions(punctuation=False),
    )
    return PreparedRequestExtensions(backend_projections=(projection,))


def test_capabilities_distinguish_direct_hotwords_from_boosting_tables():
    profile = ByteDanceBackendProfile(streaming=True)
    capabilities = profile.capabilities(
        _target("bytedance.streaming", InputMode.LIVE_AUDIO),
        _model(InputMode.LIVE_AUDIO),
    )

    assert capabilities.hotwords.mapping is MappingKind.LOSSY
    assert capabilities.hotwords.constraints["upstream_field"] == (
        "request.corpus.context.hotwords[].word"
    )
    assert capabilities.hotwords.constraints["precreated_resource_required"] is False
    assert "100 tokens" in str(capabilities.hotwords.constraints["limit"])
    assert capabilities.text_context.constraints["max_tokens"] == 800
    assert capabilities.text_context.constraints["max_turns"] == 20


def test_profile_serializes_hotwords_and_dialogue_into_corpus_context():
    profile = BYTEDANCE_PROFILES["bytedance.streaming"]
    target = _target("bytedance.streaming", InputMode.LIVE_AUDIO)
    projection = profile.project(
        target,
        _model(InputMode.LIVE_AUDIO),
        RecognitionContext(
            background="当前是编程口述场景",
            text_items=(
                TextContextItem(TextContextKind.FOREGROUND_TEXT, "当前编辑器内容"),
            ),
            hotwords=(HotwordHint("OpenRouter"), HotwordHint("CapsWriter")),
        ),
        RecognitionOptions(),
    )

    corpus = projection.payload["request"]["corpus"]
    assert set(corpus) == {"context"}
    context = json.loads(corpus["context"])
    assert context == {
        "hotwords": [{"word": "OpenRouter"}, {"word": "CapsWriter"}],
        "context_type": "dialog_ctx",
        "context_data": [
            {"text": "当前编辑器内容"},
            {"text": "当前是编程口述场景"},
        ],
    }
    assert "hotwords" in projection.report.encoded
    assert "text_context" in projection.report.encoded
    assert "background" in projection.report.encoded
    assert not any("prompt" in item for item in projection.report.encoded)
    assert not any(key.startswith("boosting_table") for key in corpus)


def test_profile_caps_dialogue_at_twenty_entries_and_reports_truncation():
    profile = BYTEDANCE_PROFILES["bytedance.nonstream"]
    target = _target("bytedance.nonstream", InputMode.FILE_UPLOAD)
    projection = profile.project(
        target,
        _model(InputMode.FILE_UPLOAD),
        RecognitionContext(
            background="older background",
            text_items=tuple(
                TextContextItem(TextContextKind.PRIOR_USER_TRANSCRIPT, f"turn {index}")
                for index in range(21)
            ),
        ),
        RecognitionOptions(),
    )

    context_json = projection.payload["request"]["corpus"]["context"]
    context_data = json.loads(context_json)["context_data"]
    assert len(context_data) == 20
    assert context_data[0] == {"text": "turn 20"}
    assert context_data[-1] == {"text": "turn 1"}
    assert set(projection.report.truncated) == {"background", "text_context"}
    assert projection.report.omitted == ("background",)


def test_profile_projects_language_output_and_endpointing_controls():
    profile = BYTEDANCE_PROFILES["bytedance.nonstream"]
    target = _target("bytedance.nonstream", InputMode.FILE_UPLOAD)
    projection = profile.project(
        target,
        _model(InputMode.FILE_UPLOAD),
        RecognitionContext(language_hints=("en", "zh-cn")),
        RecognitionOptions(
            punctuation=False,
            text_normalization=True,
            disfluency_removal=True,
            timestamps=TimestampGranularity.WORD,
            diarization=True,
            endpointing=EndpointingOptions(
                enabled=True,
                silence_ms=50,
                semantic=True,
                sensitivity=0.5,
            ),
        ),
    )

    assert projection.payload["audio"] == {"language": "en-US"}
    assert projection.payload["request"] == {
        "enable_punc": False,
        "enable_itn": True,
        "enable_ddc": True,
        "show_utterances": True,
        "vad_segment": True,
        "end_window_size": 300,
    }
    assert "language_hints" in projection.report.truncated
    assert "options.endpointing.silence_ms" in projection.report.truncated
    assert "options.diarization" in projection.report.unsupported
    assert "options.endpointing.sensitivity" in projection.report.unsupported


def test_http_transport_consumes_nonstream_projection_delta(monkeypatch):
    monkeypatch.setattr(bytedance_http, "ps_get_str", lambda *args, **kwargs: None)
    body = bytedance_http.build_request_body(
        b"wav-audio",
        "audio/wav",
        request_id="request-test",
        extensions=_extensions("bytedance.nonstream", InputMode.FILE_UPLOAD),
    )

    assert body["audio"]["language"] == "zh-CN"
    assert body["request"]["enable_punc"] is False
    context = json.loads(body["request"]["corpus"]["context"])
    assert context["hotwords"] == [{"word": "CapsWriter"}, {"word": "豆包"}]


def test_websocket_transport_consumes_streaming_projection_delta(monkeypatch):
    monkeypatch.setattr(bytedance_ws, "ps_get_str", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        bytedance_ws,
        "ps_get_int",
        lambda name, *args, **kwargs: 16000 if name == "sample_rate" else 800,
    )
    payload = bytedance_ws.build_request_payload(
        extensions=_extensions("bytedance.streaming", InputMode.LIVE_AUDIO)
    )

    assert payload["audio"]["language"] == "zh-CN"
    assert payload["request"]["enable_punc"] is False
    context = json.loads(payload["request"]["corpus"]["context"])
    assert context["context_type"] == "dialog_ctx"
    assert context["context_data"][0] == {"text": "最近一轮助手回答"}
