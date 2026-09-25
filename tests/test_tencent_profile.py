from __future__ import annotations

from src.provider.domain import (
    InputMode,
    ModelRef,
    ResolvedModel,
    StreamingTranscriptionRequest,
)
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    EndpointingOptions,
    HintStrength,
    HotwordHint,
    PreparedRequestExtensions,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TextContextItem,
    TextContextKind,
    TimestampGranularity,
)
from src.transcribe.provider_profiles.tencent import TENCENT_PROFILES
from src.transcribe.tencent import tencent_transcribe_ws as tencent


def _model(upstream_model: str = "Hy-ASR-3.0-preview") -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef("tencent", "hy-asr-3.0-preview"),
        provider_name="Tencent Cloud",
        adapter_type="tencent",
        model_name="hy-asr-3.0-preview",
        upstream_model=upstream_model,
        input_mode=InputMode.LIVE_AUDIO,
        input_modes=frozenset({InputMode.LIVE_AUDIO}),
        incremental_output=True,
        settings={"model": upstream_model},
    )


def _target() -> BackendTarget:
    return BackendTarget(
        gateway="direct",
        endpoint="live_audio",
        provider_slug="tencent",
        profile_id="tencent.hy-asr-3.0-preview",
    )


def test_preview_capabilities_include_context_and_hotwords():
    profile = TENCENT_PROFILES["tencent.hy-asr-3.0-preview"]

    capabilities = profile.capabilities(_target(), _model())

    assert capabilities.background.status is SupportStatus.GUARANTEED
    assert capabilities.text_context.status is SupportStatus.GUARANTEED
    assert capabilities.hotwords.status is SupportStatus.CONDITIONAL
    assert capabilities.language_hints.status is SupportStatus.UNSUPPORTED
    assert (
        capabilities.output_options["timestamps.sentence"].status
        is SupportStatus.GUARANTEED
    )
    assert (
        capabilities.output_options["timestamps.word"].status
        is SupportStatus.UNSUPPORTED
    )
    assert (
        capabilities.output_options["diarization"].status is SupportStatus.UNSUPPORTED
    )
    assert (
        capabilities.output_options["endpointing.enabled"].status
        is SupportStatus.UNSUPPORTED
    )
    assert (
        capabilities.output_options["endpointing.silence_ms"].status
        is SupportStatus.UNSUPPORTED
    )


def test_preview_projection_encodes_context_and_hotwords():
    profile = TENCENT_PROFILES["tencent"]
    context = RecognitionContext(
        background="medical consultation",
        text_items=(TextContextItem(TextContextKind.FOREGROUND_TEXT, "existing note"),),
        hotwords=(HotwordHint("CapsWriter", HintStrength.CRITICAL),),
        language_hints=("zh-CN",),
    )
    options = RecognitionOptions(
        punctuation=False,
        text_normalization=True,
        disfluency_removal=True,
        timestamps=TimestampGranularity.WORD,
        diarization=True,
        audio_events=True,
        endpointing=EndpointingOptions(
            enabled=True,
            silence_ms=800,
            sensitivity=0.4,
            semantic=True,
        ),
    )

    projection = profile.project(_target(), _model(), context, options)

    assert dict(projection.payload) == {
        "context_message": {
            "context_type": "context",
            "hotword_list": "CapsWriter|11",
            "prompt": [
                {
                    "context_type": "scene",
                    "context_data": [{"text": "medical consultation"}],
                },
                {
                    "context_type": "scene",
                    "context_data": [{"text": "existing note"}],
                },
            ],
        },
        "filter_punc": 1,
        "convert_num_mode": 1,
        "filter_modal": 1,
    }
    assert set(projection.report.encoded) == {
        "background",
        "text_context",
        "hotwords",
        "options.punctuation",
        "options.text_normalization",
        "options.disfluency_removal",
    }
    assert set(projection.report.unsupported) == {
        "language_hints",
        "options.endpointing.enabled",
        "options.timestamps.word",
        "options.diarization",
        "options.audio_events",
        "options.endpointing.silence_ms",
        "options.endpointing.sensitivity",
        "options.endpointing.semantic",
    }
    assert (
        tencent.context_message_from_extensions(
            PreparedRequestExtensions(backend_projections=(projection,))
        )
        == projection.payload["context_message"]
    )
    assert "hotword_id" not in projection.payload
    assert "vad_silence_time" not in projection.payload
    assert "word_info" not in projection.payload


def test_unknown_tencent_model_fails_closed():
    profile = TENCENT_PROFILES["tencent"]

    capabilities = profile.capabilities(_target(), _model("future-model"))
    projection = profile.project(
        _target(),
        _model("future-model"),
        RecognitionContext(hotwords=(HotwordHint("CapsWriter"),)),
        RecognitionOptions(punctuation=True),
    )

    assert capabilities == type(capabilities).none()
    assert dict(projection.payload) == {}
    assert projection.report.unsupported == ("model:future-model",)


def test_transport_consumes_allowlisted_tencent_projection(monkeypatch):
    monkeypatch.setattr(
        tencent, "ps_get_int", lambda _key, **kwargs: kwargs.get("default")
    )
    extensions = PreparedRequestExtensions(
        backend_projections=(
            BackendProjection(
                target=_target(),
                payload={
                    "filter_punc": 1,
                    "filter_modal": 1,
                    "convert_num_mode": 0,
                    "needvad": 1,
                    "hotword_list": "must-not-leak|11",
                    "vad_silence_time": 800,
                },
            ),
        )
    )

    params = tencent.build_query_params(
        "voice-test",
        timestamp=1_700_000_000,
        nonce=123456,
        extensions=extensions,
    )

    assert params["filter_punc"] == 1
    assert params["filter_modal"] == 1
    assert params["convert_num_mode"] == 0
    assert params["needvad"] == 1
    assert "hotword_list" not in params
    assert "vad_silence_time" not in params


def test_streaming_session_can_be_built_from_typed_request():
    extensions = PreparedRequestExtensions(
        backend_projections=(
            BackendProjection(target=_target(), payload={"needvad": 1}),
        )
    )
    request = StreamingTranscriptionRequest(
        task_id="task",
        time_start=1.0,
        model=_model(),
        extensions=extensions,
    )

    session = tencent.TencentStreamingSession.from_request(request)

    assert tencent.query_options_from_extensions(session._extensions) == {"needvad": 1}
