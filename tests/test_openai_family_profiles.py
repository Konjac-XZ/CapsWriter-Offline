from __future__ import annotations

from types import MappingProxyType

from src.provider.domain import InputMode, ModelRef, ResolvedModel
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    HotwordHint,
    PreparedRequestExtensions,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TextContextItem,
    TextContextKind,
    TimestampGranularity,
)
from src.transcribe.elevenlabs import elevenlabs_transcribe_http as elevenlabs_http
from src.transcribe.openai.openai_transcribe_http import apply_request_extensions
from src.transcribe.provider_profiles.openai_family import OPENAI_FAMILY_PROFILES
from src.transcribe.replicate import replicate_transcribe_http as replicate_http


def _model(adapter: str, upstream_model: str) -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef(adapter, "test"),
        provider_name=adapter,
        adapter_type=adapter,
        model_name=upstream_model,
        upstream_model=upstream_model,
        input_mode=InputMode.FILE_UPLOAD,
        input_modes=frozenset({InputMode.FILE_UPLOAD}),
        incremental_output=False,
        settings=MappingProxyType({"model": upstream_model}),
    )


def _target(profile_id: str) -> BackendTarget:
    return BackendTarget(
        gateway="direct",
        endpoint="file_upload",
        provider_slug=profile_id,
        profile_id=profile_id,
    )


def _extensions(projection: BackendProjection) -> PreparedRequestExtensions:
    return PreparedRequestExtensions(
        backend_projections=(projection,), guarantee=SupportStatus.CONDITIONAL
    )


def test_openai_profile_encodes_context_hotwords_and_word_timestamps() -> None:
    profile = OPENAI_FAMILY_PROFILES["openai"]
    target = _target("openai")
    projection = profile.project(
        target,
        _model("openai", "whisper-1"),
        RecognitionContext(
            background="A security engineering discussion.",
            text_items=(
                TextContextItem(TextContextKind.PRIOR_USER_TRANSCRIPT, "Use passkeys"),
            ),
            hotwords=(HotwordHint("WebAuthn"), HotwordHint("FIDO2")),
            language_hints=("en", "zh"),
        ),
        RecognitionOptions(timestamps=TimestampGranularity.WORD),
    )

    assert projection.payload == {
        "prompt": (
            "A security engineering discussion.\n"
            "Use passkeys\nExpected vocabulary: WebAuthn, FIDO2"
        ),
        "language": "en",
        "response_format": "verbose_json",
        "timestamp_granularities": ["word"],
    }
    assert projection.report.encoded == (
        "background",
        "text_context",
        "hotwords",
        "language_hints",
        "timestamps",
    )
    assert projection.report.truncated == ("language_hints",)
    assert {"background", "text_context", "hotwords"} <= set(
        projection.report.conditional
    )

    form = apply_request_extensions(
        {"model": "whisper-1", "prompt": "legacy"},
        _extensions(projection),
    )
    assert form["prompt"] == projection.payload["prompt"]
    assert form["timestamp_granularities"] == ["word"]


def test_openai_gpt_transcribe_does_not_claim_whisper_timestamps() -> None:
    profile = OPENAI_FAMILY_PROFILES["openai"]
    model = _model("openai", "gpt-4o-transcribe")
    projection = profile.project(
        _target("openai"),
        model,
        RecognitionContext(),
        RecognitionOptions(timestamps=TimestampGranularity.WORD),
    )

    assert projection.payload == {}
    assert projection.report.unsupported == ("timestamps",)
    assert (
        profile.capabilities(_target("openai"), model)
        .output_options["timestamps"]
        .status
        is SupportStatus.UNSUPPORTED
    )


def test_current_openai_transcribe_models_use_prompt_keywords_and_languages() -> None:
    profile = OPENAI_FAMILY_PROFILES["openai"]
    model = _model("openai", "gpt-transcribe")
    projection = profile.project(
        _target("openai"),
        model,
        RecognitionContext(
            background="A bilingual dictation.",
            text_items=(
                TextContextItem(TextContextKind.FOREGROUND_TEXT, "Existing text"),
            ),
            hotwords=(
                HotwordHint("CapsWriter"),
                HotwordHint("invalid<keyword"),
            ),
            language_hints=("zh-cn", "en"),
        ),
        RecognitionOptions(),
    )

    assert projection.payload == {
        "prompt": "A bilingual dictation.\nExisting text",
        "keywords": ["CapsWriter"],
        "languages": ["zh-cn", "en"],
    }
    assert projection.report.encoded == (
        "background",
        "text_context",
        "hotwords",
        "language_hints",
    )
    assert projection.report.omitted == ("hotwords",)
    assert "language" not in projection.payload
    assert (
        profile.capabilities(_target("openai"), model).hotwords.status
        is SupportStatus.GUARANTEED
    )


def test_gateway_qualified_current_model_uses_current_context_schema() -> None:
    profile = OPENAI_FAMILY_PROFILES["openai"]
    model = _model("vercel-ai-gateway", "openai/gpt-transcribe")
    projection = profile.project(
        _target("openai"),
        model,
        RecognitionContext(
            hotwords=(HotwordHint("CapsWriter"),),
            language_hints=("zh-cn", "en"),
        ),
        RecognitionOptions(),
    )

    assert projection.payload == {
        "keywords": ["CapsWriter"],
        "languages": ["zh-cn", "en"],
    }
    assert "language" not in projection.payload


def test_openai_diarize_model_does_not_send_unsupported_prompt() -> None:
    profile = OPENAI_FAMILY_PROFILES["openai"]
    model = _model("openai", "gpt-4o-transcribe-diarize")
    projection = profile.project(
        _target("openai"),
        model,
        RecognitionContext(
            background="Meeting",
            hotwords=(HotwordHint("CapsWriter"),),
        ),
        RecognitionOptions(diarization=True),
    )

    assert projection.payload == {"response_format": "diarized_json"}
    assert projection.report.unsupported == ("background", "hotwords")
    assert projection.report.encoded == ("diarization",)
    capabilities = profile.capabilities(_target("openai"), model)
    assert capabilities.background.status is SupportStatus.UNSUPPORTED
    assert capabilities.output_options["diarization"].status is SupportStatus.GUARANTEED


def test_replicate_profile_fails_closed_for_unknown_model_schema() -> None:
    profile = OPENAI_FAMILY_PROFILES["replicate"]
    model = _model("replicate", "acme/custom-asr")
    projection = profile.project(
        _target("replicate"),
        model,
        RecognitionContext(
            background="Meeting",
            hotwords=(HotwordHint("CapsWriter"),),
            language_hints=("zh",),
        ),
        RecognitionOptions(),
    )

    assert projection.payload == {}
    assert projection.report.unsupported == (
        "background",
        "hotwords",
        "language_hints",
    )
    assert (
        profile.capabilities(_target("replicate"), model).hotwords.status
        is SupportStatus.UNKNOWN
    )


def test_replicate_whisper_uses_schema_specific_initial_prompt(monkeypatch) -> None:
    profile = OPENAI_FAMILY_PROFILES["replicate"]
    projection = profile.project(
        _target("replicate"),
        _model("replicate", "openai/whisper:version"),
        RecognitionContext(
            background="Prior window",
            hotwords=(HotwordHint("WebAuthn"),),
            language_hints=("en",),
        ),
        RecognitionOptions(),
    )
    monkeypatch.setattr(replicate_http, "_get_input_key", lambda: "audio")

    inputs = replicate_http.build_transcription_inputs(
        b"audio",
        "auto",
        prompt="legacy prompt",
        temperature=0.0,
        extensions=_extensions(projection),
    )

    assert inputs == {
        "audio": b"audio",
        "language": "en",
        "initial_prompt": "Prior window\nExpected vocabulary: WebAuthn",
        "temperature": 0.0,
    }
    assert "prompt" not in inputs
    assert projection.report.conditional == (
        "background",
        "hotwords",
        "language_hints",
    )


def test_elevenlabs_v2_maps_valid_hotwords_and_output_options(monkeypatch) -> None:
    profile = OPENAI_FAMILY_PROFILES["elevenlabs"]
    projection = profile.project(
        _target("elevenlabs"),
        _model("elevenlabs", "scribe_v2"),
        RecognitionContext(
            hotwords=(
                HotwordHint("CapsWriter"),
                HotwordHint("invalid <term>"),
            ),
            language_hints=("zh", "en"),
        ),
        RecognitionOptions(
            timestamps=TimestampGranularity.WORD,
            diarization=True,
            audio_events=True,
        ),
    )

    assert projection.payload == {
        "keyterms": ["CapsWriter"],
        "language_code": "zh",
        "timestamps_granularity": "word",
        "diarize": True,
        "tag_audio_events": True,
    }
    assert projection.report.omitted == ("hotwords",)
    assert projection.report.truncated == ("language_hints",)

    monkeypatch.setattr(elevenlabs_http, "get_model", lambda: "scribe_v2")
    monkeypatch.setattr(elevenlabs_http, "get_language_code", lambda: None)
    monkeypatch.setattr(elevenlabs_http, "get_diarize", lambda: False)
    monkeypatch.setattr(elevenlabs_http, "get_tag_audio_events", lambda: False)
    monkeypatch.setattr(elevenlabs_http, "get_temperature", lambda: None)
    monkeypatch.setattr(elevenlabs_http, "get_num_speakers", lambda: None)
    form = elevenlabs_http.build_transcription_form(_extensions(projection))
    assert form["keyterms"] == ["CapsWriter"]
    assert form["diarize"] == "true"
    assert form["tag_audio_events"] == "true"


def test_elevenlabs_v1_does_not_send_v2_keyterms() -> None:
    profile = OPENAI_FAMILY_PROFILES["elevenlabs"]
    model = _model("elevenlabs", "scribe_v1")
    projection = profile.project(
        _target("elevenlabs"),
        model,
        RecognitionContext(hotwords=(HotwordHint("CapsWriter"),)),
        RecognitionOptions(),
    )

    assert projection.payload == {}
    assert projection.report.unsupported == ("hotwords",)
    assert (
        profile.capabilities(_target("elevenlabs"), model).hotwords.status
        is SupportStatus.UNSUPPORTED
    )
