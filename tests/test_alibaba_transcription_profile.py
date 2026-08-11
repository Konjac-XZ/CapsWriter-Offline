from __future__ import annotations

from types import MappingProxyType

from src.provider.domain import InputMode, ModelRef, ResolvedModel
from src.transcribe.contracts import (
    BackendTarget,
    EndpointingOptions,
    HintStrength,
    HotwordHint,
    MappingKind,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TextContextItem,
    TextContextKind,
)
from src.transcribe.provider_profiles.alibaba import ALIBABA_PROFILES
from src.transcribe.qwen_audio_legacy import settings as legacy_settings


def _model(
    adapter_type: str,
    mode: InputMode,
    upstream_model: str,
    **settings,
) -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef("alibaba", upstream_model),
        provider_name="Alibaba Cloud",
        adapter_type=adapter_type,
        model_name=upstream_model,
        upstream_model=upstream_model,
        input_mode=mode,
        input_modes=frozenset({mode}),
        incremental_output=mode is InputMode.LIVE_AUDIO,
        settings=MappingProxyType({"model": upstream_model, **settings}),
    )


def _target(profile_id: str, mode: InputMode) -> BackendTarget:
    return BackendTarget(
        gateway="direct",
        endpoint=mode.value,
        provider_slug=profile_id,
        profile_id=profile_id,
    )


def test_qwen_audio_3_capabilities_distinguish_file_and_live_modes():
    profile = ALIBABA_PROFILES["qwen-audio"]
    file_model = _model(
        "qwen-audio",
        InputMode.FILE_UPLOAD,
        "qwen-audio-3.0-asr-flash",
    )
    live_model = _model(
        "qwen-audio",
        InputMode.LIVE_AUDIO,
        "qwen-audio-3.0-asr-flash-streaming",
    )

    file_capabilities = profile.capabilities(
        _target("qwen-audio", InputMode.FILE_UPLOAD), file_model
    )
    live_capabilities = profile.capabilities(
        _target("qwen-audio", InputMode.LIVE_AUDIO), live_model
    )

    assert file_capabilities.background.status is SupportStatus.GUARANTEED
    assert file_capabilities.text_context.status is SupportStatus.GUARANTEED
    assert file_capabilities.hotwords.status is SupportStatus.GUARANTEED
    assert file_capabilities.language_hints.constraints["max_items"] == 4
    assert file_capabilities.dynamic_context_update is False
    assert "endpointing" not in file_capabilities.output_options
    assert live_capabilities.dynamic_context_update is True
    assert (
        live_capabilities.output_options["endpointing"].status
        is SupportStatus.GUARANTEED
    )


def test_qwen_audio_3_projects_context_vocabulary_language_and_endpointing():
    profile = ALIBABA_PROFILES["qwen-audio"]
    model = _model(
        "qwen-audio",
        InputMode.LIVE_AUDIO,
        "qwen-audio-3.0-asr-flash-streaming",
        vocabulary={"配置词": 4},
    )
    context = RecognitionContext(
        background="Expected vocabulary: CapsWriter",
        text_items=(
            TextContextItem(
                TextContextKind.PRIOR_USER_TRANSCRIPT,
                "上一轮用户输入",
            ),
            TextContextItem(
                TextContextKind.PRIOR_ASSISTANT_REPLY,
                "上一轮助手回复",
            ),
        ),
        hotwords=(
            HotwordHint("CapsWriter", HintStrength.HIGH),
            HotwordHint("超级词", HintStrength.CRITICAL),
        ),
        language_hints=("ZH", "en", "ja", "ko", "fr"),
    )
    options = RecognitionOptions(
        endpointing=EndpointingOptions(
            enabled=True,
            silence_ms=100,
            sensitivity=2.0,
            semantic=True,
        )
    )

    projection = profile.project(
        _target("qwen-audio", InputMode.LIVE_AUDIO),
        model,
        context,
        options,
    )

    assert projection.payload["input"]["context"] == [
        {
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "Expected vocabulary: CapsWriter",
                }
            ],
        },
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "上一轮用户输入"}],
        },
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "上一轮助手回复"}],
        },
    ]
    parameters = projection.payload["parameters"]
    assert parameters["vocabulary"] == {
        "CapsWriter": 5,
        "超级词": 50,
        "配置词": 4,
    }
    assert parameters["language_hints"] == ["zh", "en", "ja", "ko"]
    assert parameters["semantic_punctuation_enabled"] is True
    assert parameters["max_sentence_silence"] == 200
    assert parameters["speech_noise_threshold"] == 1.0
    assert set(projection.report.encoded) >= {
        "background",
        "text_context",
        "hotwords",
        "language_hints",
        "options.endpointing.semantic",
    }
    assert set(projection.report.truncated) == {
        "language_hints",
        "options.endpointing.silence_ms",
        "options.endpointing.sensitivity",
    }


def test_qwen_audio_3_context_enforces_per_role_and_round_limits():
    profile = ALIBABA_PROFILES["qwen-audio"]
    model = _model(
        "qwen-audio",
        InputMode.FILE_UPLOAD,
        "qwen-audio-3.0-asr-flash",
    )
    text_items = tuple(
        TextContextItem(TextContextKind.PRIOR_USER_TRANSCRIPT, f"第 {index} 条")
        for index in range(6)
    ) + (TextContextItem(TextContextKind.PRIOR_ASSISTANT_REPLY, "答" * 500),)

    projection = profile.project(
        _target("qwen-audio", InputMode.FILE_UPLOAD),
        model,
        RecognitionContext(text_items=text_items),
        RecognitionOptions(),
    )

    messages = projection.payload["input"]["context"]
    assert [message["content"][0]["text"] for message in messages[:5]] == [
        "第 1 条",
        "第 2 条",
        "第 3 条",
        "第 4 条",
        "第 5 条",
    ]
    assert len(messages[-1]["content"][0]["text"]) == 395
    assert "text_context" in projection.report.truncated


def test_qwen_asr_legacy_appends_hotwords_to_lossy_file_context():
    profile = ALIBABA_PROFILES["qwen-audio-legacy"]
    model = _model(
        "qwen-audio-legacy",
        InputMode.FILE_UPLOAD,
        "qwen3-asr-flash",
    )
    context = RecognitionContext(
        background="安全领域",
        text_items=(TextContextItem(TextContextKind.PRIOR_USER_TRANSCRIPT, "上一句"),),
        hotwords=(HotwordHint("CapsWriter"),),
        language_hints=("zh", "en"),
    )

    capabilities = profile.capabilities(
        _target("qwen-audio-legacy", InputMode.FILE_UPLOAD), model
    )
    projection = profile.project(
        _target("qwen-audio-legacy", InputMode.FILE_UPLOAD),
        model,
        context,
        RecognitionOptions(text_normalization=False),
    )

    assert capabilities.background.status is SupportStatus.CONDITIONAL
    assert capabilities.background.constraints["documented"] is False
    assert capabilities.hotwords.status is SupportStatus.CONDITIONAL
    assert capabilities.hotwords.mapping is MappingKind.LOSSY
    assert projection.payload["messages"] == [
        {
            "role": "system",
            "content": [
                {
                    "text": (
                        "安全领域\nuser: 上一句\n\n"
                        "<hot-word>\n\n- CapsWriter\n\n</hot-word>"
                    )
                }
            ],
        }
    ]
    assert projection.payload["asr_options"] == {
        "language": "zh",
        "enable_itn": False,
    }
    assert set(projection.report.conditional) == {
        "background",
        "text_context",
        "hotwords",
    }
    assert "hotwords" in projection.report.encoded
    assert "hotwords" not in projection.report.unsupported
    assert "language_hints" in projection.report.truncated


def test_qwen_asr_legacy_live_projects_single_language_and_vad_controls():
    profile = ALIBABA_PROFILES["qwen-audio-legacy"]
    model = _model(
        "qwen-audio-legacy",
        InputMode.LIVE_AUDIO,
        "qwen3-asr-flash-realtime",
    )
    projection = profile.project(
        _target("qwen-audio-legacy", InputMode.LIVE_AUDIO),
        model,
        RecognitionContext(
            background="领域词表",
            hotwords=(HotwordHint("CapsWriter"), HotwordHint("OpenRouter")),
            language_hints=("zh",),
        ),
        RecognitionOptions(
            endpointing=EndpointingOptions(
                enabled=False,
                silence_ms=900,
                sensitivity=-0.25,
            )
        ),
    )

    assert projection.payload["transcription_params"] == {
        "corpus_text": (
            "领域词表\n\n<hot-word>\n\n- CapsWriter\n- OpenRouter\n\n</hot-word>"
        ),
        "language": "zh",
    }
    assert projection.payload["endpointing"] == {
        "enabled": False,
        "silence_ms": 900,
        "sensitivity": -0.25,
    }
    assert projection.report.conditional == ("background", "hotwords")


def test_qwen_asr_legacy_reserves_prompt_budget_for_hotwords():
    profile = ALIBABA_PROFILES["qwen-audio-legacy"]
    model = _model(
        "qwen-audio-legacy",
        InputMode.FILE_UPLOAD,
        "qwen3-asr-flash",
    )
    projection = profile.project(
        _target("qwen-audio-legacy", InputMode.FILE_UPLOAD),
        model,
        RecognitionContext(
            background="背景" * 7000,
            hotwords=(HotwordHint("CapsWriter"),),
        ),
        RecognitionOptions(),
    )

    text = projection.payload["messages"][0]["content"][0]["text"]
    assert len(text) <= 12000
    assert text.endswith("<hot-word>\n\n- CapsWriter\n\n</hot-word>")
    assert "background" in projection.report.truncated
    assert "hotwords" not in projection.report.truncated


def test_qwen_asr_legacy_request_builder_consumes_projection(monkeypatch):
    monkeypatch.setattr(legacy_settings, "get_model", lambda: "qwen3-asr-flash")
    monkeypatch.setattr(legacy_settings, "get_result_format", lambda: None)
    monkeypatch.setattr(legacy_settings, "get_response_format", lambda: None)
    monkeypatch.setattr(legacy_settings, "get_enable_lid", lambda: False)
    monkeypatch.setattr(
        legacy_settings,
        "get_context_text",
        lambda: (_ for _ in ()).throw(AssertionError("legacy prompt lookup")),
    )
    monkeypatch.setattr(
        legacy_settings,
        "get_language",
        lambda: (_ for _ in ()).throw(AssertionError("legacy language lookup")),
    )

    body = legacy_settings.build_request_body(
        "YWJj",
        "wav",
        {
            "messages": [
                {
                    "role": "system",
                    "content": [{"text": "投影上下文"}],
                }
            ],
            "asr_options": {"language": "zh", "enable_itn": False},
        },
    )

    assert body["messages"][0]["content"] == [{"text": "投影上下文"}]
    assert body["messages"][-1]["content"] == [
        {"audio": {"format": "wav", "data": "YWJj"}}
    ]
    assert body["asr_options"] == {"language": "zh", "enable_itn": False}
