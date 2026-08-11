from types import MappingProxyType

from src.provider.domain import InputMode, ModelRef, ResolvedModel
from src.transcribe.contracts import (
    BackendTarget,
    EndpointingOptions,
    HotwordHint,
    MappingKind,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TextContextItem,
    TextContextKind,
    TimestampGranularity,
)
from src.transcribe.gemini.gemini_transcribe_http import (
    build_request_body_from_projection,
)
from src.transcribe.provider_profiles.gemini import GEMINI_PROFILES


def _resolved_model() -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef("gemini", "default"),
        provider_name="Google Gemini",
        adapter_type="gemini",
        model_name="Gemini 3 Flash",
        upstream_model="gemini-3-flash-preview",
        input_mode=InputMode.FILE_UPLOAD,
        input_modes=frozenset({InputMode.FILE_UPLOAD}),
        incremental_output=False,
        settings=MappingProxyType({"model": "gemini-3-flash-preview"}),
    )


def _target() -> BackendTarget:
    return BackendTarget(
        gateway="direct",
        endpoint="file_upload",
        provider_slug="gemini",
        profile_id="gemini",
    )


def test_gemini_capabilities_do_not_claim_native_asr_controls() -> None:
    profile = GEMINI_PROFILES["gemini"]
    capabilities = profile.capabilities(_target(), _resolved_model())

    for support in (
        capabilities.background,
        capabilities.text_context,
        capabilities.hotwords,
        capabilities.language_hints,
    ):
        assert support.status is SupportStatus.CONDITIONAL
        assert support.mapping is MappingKind.LOSSY
        assert support.constraints["native_asr_control"] is False

    assert (
        capabilities.output_options["punctuation"].status is SupportStatus.CONDITIONAL
    )
    assert capabilities.output_options["timestamps"].status is SupportStatus.UNSUPPORTED
    assert (
        capabilities.output_options["diarization"].constraints["response_contract"]
        == "plain_text"
    )


def test_gemini_projects_context_into_one_lossy_bounded_prompt() -> None:
    profile = GEMINI_PROFILES["gemini"]
    context = RecognitionContext(
        background="The meeting is about the CapsWriter architecture.",
        text_items=(
            TextContextItem(
                TextContextKind.PRIOR_USER_TRANSCRIPT,
                "ByteDance ASR needs a provider profile.",
                priority=10,
            ),
            TextContextItem(
                TextContextKind.FOREGROUND_TEXT,
                "RecognitionContext",
                priority=20,
            ),
        ),
        hotwords=(HotwordHint("OpenRouter"), HotwordHint("CapsWriter")),
        language_hints=("zh-CN", "en"),
    )
    options = RecognitionOptions(
        punctuation=True,
        text_normalization=False,
        disfluency_removal=True,
        timestamps=TimestampGranularity.WORD,
        diarization=True,
        audio_events=True,
        endpointing=EndpointingOptions(enabled=True),
    )

    projection = profile.project(_target(), _resolved_model(), context, options)
    prompt = projection.payload["prompt"]

    assert isinstance(prompt, str)
    assert "CapsWriter architecture" in prompt
    assert prompt.index("RecognitionContext") < prompt.index("ByteDance ASR")
    assert "Expected vocabulary" in prompt
    assert "OpenRouter" in prompt
    assert "zh-cn, en" in prompt
    assert "Use natural punctuation" in prompt
    assert "Preserve spoken forms" in prompt
    assert projection.payload["response_contract"] == "plain_text"
    assert set(projection.report.encoded) == {
        "background",
        "text_context",
        "hotwords",
        "language_hints",
        "punctuation",
        "text_normalization",
        "disfluency_removal",
    }
    assert projection.report.conditional == projection.report.encoded
    assert set(projection.report.unsupported) == {
        "timestamps",
        "diarization",
        "audio_events",
        "endpointing",
    }


def test_gemini_projection_reports_prompt_budget_loss() -> None:
    profile = GEMINI_PROFILES["gemini"]
    context = RecognitionContext(
        background="x" * 20_000,
        hotwords=(HotwordHint("late-hotword"),),
    )

    projection = profile.project(
        _target(),
        _resolved_model(),
        context,
        RecognitionOptions(),
    )

    assert len(projection.payload["prompt"]) <= 16_000
    assert "background" in projection.report.truncated
    assert "hotwords" in projection.report.truncated
    assert "hotwords" in projection.report.omitted
    assert "hotwords" not in projection.report.encoded


def test_gemini_transport_consumes_only_projected_prompt() -> None:
    profile = GEMINI_PROFILES["gemini"]
    projection = profile.project(
        _target(),
        _resolved_model(),
        RecognitionContext(hotwords=(HotwordHint("OpenRouter"),)),
        RecognitionOptions(),
    )

    body = build_request_body_from_projection(
        "audio/wav",
        "UklGRg==",
        "gemini-3-flash-preview",
        projection,
    )

    parts = body["contents"][0]["parts"]
    assert parts[0] == {"text": projection.payload["prompt"]}
    assert parts[1] == {"inlineData": {"mimeType": "audio/wav", "data": "UklGRg=="}}
    assert "mapping" not in body
    assert "response_contract" not in body
