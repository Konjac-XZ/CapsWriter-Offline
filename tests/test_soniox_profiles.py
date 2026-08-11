from types import MappingProxyType

from src.provider.domain import InputMode, ModelRef, ResolvedModel
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    EndpointingOptions,
    HintStrength,
    HotwordHint,
    MappingKind,
    PreparedRequestExtensions,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TextContextItem,
    TextContextKind,
    TimestampGranularity,
)
from src.transcribe.provider_profiles.soniox import (
    SONIOX_ASYNC_PROFILE_ID,
    SONIOX_PROFILES,
    SONIOX_REALTIME_PROFILE_ID,
    get_soniox_projection_payload,
)
from src.transcribe.soniox.soniox_transcribe_http import build_transcription_body
from src.transcribe.soniox.soniox_transcribe_ws import build_websocket_config


def _resolved(mode: InputMode = InputMode.FILE_UPLOAD) -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef("soniox", "stt"),
        provider_name="Soniox",
        adapter_type="soniox",
        model_name="Soniox STT",
        upstream_model="stt-async-preview",
        input_mode=mode,
        input_modes=frozenset({InputMode.FILE_UPLOAD, InputMode.LIVE_AUDIO}),
        incremental_output=False,
        settings=MappingProxyType({"model": "stt-async-preview"}),
    )


def _target(profile_id: str, endpoint: str = "file_upload") -> BackendTarget:
    return BackendTarget(
        gateway="direct",
        endpoint=endpoint,
        provider_slug="soniox",
        profile_id=profile_id,
    )


def test_async_profile_projects_structured_context_and_marks_lossy_hotwords():
    target = _target(SONIOX_ASYNC_PROFILE_ID)
    profile = SONIOX_PROFILES[SONIOX_ASYNC_PROFILE_ID]
    context = RecognitionContext(
        background="medical consultation",
        text_items=(
            TextContextItem(TextContextKind.DOMAIN, "healthcare"),
            TextContextItem(
                TextContextKind.PRIOR_USER_TRANSCRIPT,
                "The patient mentioned Celebrex.",
                priority=10,
            ),
        ),
        hotwords=(
            HotwordHint("Celebrex", strength=HintStrength.CRITICAL),
            HotwordHint("CapsWriter"),
        ),
        language_hints=("en", "zh"),
    )

    projection = profile.project(
        target,
        _resolved(),
        context,
        RecognitionOptions(
            diarization=True,
            timestamps=TimestampGranularity.WORD,
        ),
    )

    assert dict(projection.payload) == {
        "context": {
            "general": [
                {"key": "background", "value": "medical consultation"},
                {"key": "domain", "value": "healthcare"},
            ],
            "text": ("[prior_user_transcript]\nThe patient mentioned Celebrex."),
            "terms": ["Celebrex", "CapsWriter"],
        },
        "language_hints": ["en", "zh"],
        "enable_speaker_diarization": True,
    }
    assert "hotwords" in projection.report.encoded
    assert "hotwords.strength" in projection.report.conditional
    assert "text_context.priority" in projection.report.conditional
    assert "timestamps.word_or_subword" in projection.report.conditional

    capabilities = profile.capabilities(target, _resolved())
    assert capabilities.background.mapping is MappingKind.NATIVE
    assert capabilities.text_context.mapping is MappingKind.LOSSY
    assert capabilities.hotwords.mapping is MappingKind.LOSSY
    assert capabilities.language_hints.status is SupportStatus.GUARANTEED
    assert capabilities.output_options["timestamps"].status is SupportStatus.CONDITIONAL


def test_realtime_profile_maps_endpointing_but_async_fails_closed():
    options = RecognitionOptions(
        endpointing=EndpointingOptions(
            enabled=True,
            silence_ms=1500,
            sensitivity=0.25,
            semantic=True,
        )
    )
    realtime_target = _target(SONIOX_REALTIME_PROFILE_ID, "live_audio")
    realtime = SONIOX_PROFILES[SONIOX_REALTIME_PROFILE_ID].project(
        realtime_target,
        _resolved(InputMode.LIVE_AUDIO),
        RecognitionContext(),
        options,
    )
    assert dict(realtime.payload) == {
        "enable_speaker_diarization": False,
        "enable_endpoint_detection": True,
        "max_endpoint_delay_ms": 1500,
        "endpoint_sensitivity": 0.25,
    }
    assert "endpointing.silence_ms" in realtime.report.conditional
    assert "endpointing.sensitivity_model" in realtime.report.conditional

    async_target = _target(SONIOX_ASYNC_PROFILE_ID)
    asynchronous = SONIOX_PROFILES[SONIOX_ASYNC_PROFILE_ID].project(
        async_target,
        _resolved(),
        RecognitionContext(),
        options,
    )
    assert "endpointing" in asynchronous.report.unsupported
    assert "enable_endpoint_detection" not in asynchronous.payload


def test_transport_helpers_consume_only_one_exact_soniox_projection(monkeypatch):
    target = _target(SONIOX_ASYNC_PROFILE_ID)
    projection = BackendProjection(
        target=target,
        payload={"language_hints": ["zh"], "context": {"terms": ["扣子"]}},
    )
    extensions = PreparedRequestExtensions(backend_projections=(projection,))

    assert get_soniox_projection_payload(
        extensions,
        expected_profile_id=SONIOX_ASYNC_PROFILE_ID,
    ) == {"language_hints": ["zh"], "context": {"terms": ["扣子"]}}
    assert (
        get_soniox_projection_payload(
            extensions,
            expected_profile_id=SONIOX_REALTIME_PROFILE_ID,
        )
        == {}
    )

    monkeypatch.setattr(
        "src.transcribe.soniox.soniox_transcribe_http.get_model",
        lambda: "stt-async-preview",
    )
    monkeypatch.setattr(
        "src.transcribe.soniox.soniox_transcribe_http.get_enable_diarization",
        lambda: False,
    )
    monkeypatch.setattr(
        "src.transcribe.soniox.soniox_transcribe_http.get_enable_language_identification",
        lambda: False,
    )
    body = build_transcription_body("file-id", "task-id", extensions)
    assert body["language_hints"] == ["zh"]
    assert body["context"] == {"terms": ["扣子"]}

    realtime_config = build_websocket_config(
        api_key="secret",
        model="stt-rt-v5",
        task_id="task-id",
        enable_non_final_tokens=True,
        extensions=extensions,
    )
    assert "language_hints" not in realtime_config
    assert "context" not in realtime_config


def test_duplicate_matching_projections_fail_closed():
    target = _target(SONIOX_ASYNC_PROFILE_ID)
    projection = BackendProjection(target=target, payload={"language_hints": ["zh"]})
    extensions = PreparedRequestExtensions(
        backend_projections=(projection, projection),
    )

    assert (
        get_soniox_projection_payload(
            extensions,
            expected_profile_id=SONIOX_ASYNC_PROFILE_ID,
        )
        == {}
    )
