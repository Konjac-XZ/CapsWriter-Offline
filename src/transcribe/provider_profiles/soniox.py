"""Soniox backend profiles and projection helpers.

Soniox accepts structured recognition context.  These profiles keep the
provider-specific shape out of the provider-neutral request contracts and
make the async/realtime capability difference explicit.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    FeatureSupport,
    MappingKind,
    PreparedRequestExtensions,
    ProjectionReport,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TextContextKind,
    TimestampGranularity,
    TranscriptionCapabilities,
)

if TYPE_CHECKING:
    from src.provider.domain import ResolvedModel


SONIOX_ASYNC_PROFILE_ID = "soniox.async"
SONIOX_REALTIME_PROFILE_ID = "soniox.realtime"
_SONIOX_PROVIDER_SLUG = "soniox"


def _support(
    status: SupportStatus,
    mapping: MappingKind,
    **constraints: Any,
) -> FeatureSupport:
    return FeatureSupport(
        status=status,
        mapping=mapping,
        target_slugs=(_SONIOX_PROVIDER_SLUG,),
        constraints=constraints,
    )


def _output_capabilities(*, realtime: bool) -> dict[str, FeatureSupport]:
    unsupported = FeatureSupport()
    output: dict[str, FeatureSupport] = {
        "punctuation": unsupported,
        "text_normalization": unsupported,
        "disfluency_removal": unsupported,
        "timestamps": _support(
            SupportStatus.CONDITIONAL,
            MappingKind.LOSSY,
            backend_always_returns_token_timestamps=True,
            granularity="token_or_subword",
            current_transport_returns_text_only=True,
        ),
        "diarization": _support(
            SupportStatus.GUARANTEED,
            MappingKind.NATIVE,
            maximum_speakers=15,
        ),
        "audio_events": unsupported,
        "endpointing": unsupported,
    }
    if realtime:
        output["endpointing"] = _support(
            SupportStatus.CONDITIONAL,
            MappingKind.LOSSY,
            semantic_native=True,
            max_endpoint_delay_ms=(500, 3000),
            sensitivity=(-1.0, 1.0),
            sensitivity_model="Soniox v5 only",
        )
    return output


def _structured_context(context: RecognitionContext) -> dict[str, Any]:
    general: list[dict[str, str]] = []
    text_sections: list[str] = []

    if context.background:
        general.append({"key": "background", "value": context.background})

    for item in context.text_items:
        if item.kind in (TextContextKind.DOMAIN, TextContextKind.SCENE):
            general.append({"key": item.kind.value, "value": item.text})
        else:
            text_sections.append(f"[{item.kind.value}]\n{item.text}")

    result: dict[str, Any] = {}
    if general:
        result["general"] = general
    if text_sections:
        result["text"] = "\n\n".join(text_sections)
    if context.hotwords:
        result["terms"] = list(dict.fromkeys(hint.text for hint in context.hotwords))
    return result


class SonioxProfile:
    def __init__(self, *, realtime: bool) -> None:
        self._realtime = realtime

    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities:
        del target, model
        return TranscriptionCapabilities(
            background=_support(SupportStatus.GUARANTEED, MappingKind.NATIVE),
            text_context=_support(SupportStatus.GUARANTEED, MappingKind.LOSSY),
            hotwords=_support(
                SupportStatus.GUARANTEED,
                MappingKind.LOSSY,
                preserves_strength=False,
                preserves_source=False,
            ),
            language_hints=_support(
                SupportStatus.GUARANTEED,
                MappingKind.NATIVE,
                restrictive=False,
            ),
            output_options=_output_capabilities(realtime=self._realtime),
            dynamic_context_update=False,
        )

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        del model
        payload: dict[str, Any] = {}
        encoded: list[str] = []
        omitted: list[str] = []
        conditional: list[str] = []
        unsupported: list[str] = []

        structured_context = _structured_context(context)
        if structured_context:
            payload["context"] = structured_context
        if context.background:
            encoded.append("background")
        if context.text_items:
            encoded.append("text_context")
            if any(item.priority for item in context.text_items):
                conditional.append("text_context.priority")
        if context.hotwords:
            encoded.append("hotwords")
            conditional.extend(("hotwords.strength", "hotwords.source"))
        if context.language_hints:
            payload["language_hints"] = list(context.language_hints)
            encoded.append("language_hints")

        payload["enable_speaker_diarization"] = options.diarization
        if options.diarization:
            encoded.append("diarization")

        if options.punctuation is not None:
            unsupported.append("punctuation")
        if options.text_normalization is not None:
            unsupported.append("text_normalization")
        if options.disfluency_removal is not None:
            unsupported.append("disfluency_removal")
        if options.audio_events:
            unsupported.append("audio_events")

        if options.timestamps is TimestampGranularity.WORD:
            conditional.append("timestamps.word_or_subword")
        elif options.timestamps is not TimestampGranularity.NONE:
            unsupported.append("timestamps")

        endpointing = options.endpointing
        if endpointing is not None:
            if not self._realtime:
                unsupported.append("endpointing")
            else:
                if endpointing.enabled is not None:
                    payload["enable_endpoint_detection"] = endpointing.enabled
                    encoded.append("endpointing.enabled")
                if endpointing.silence_ms is not None:
                    if 500 <= endpointing.silence_ms <= 3000:
                        payload["max_endpoint_delay_ms"] = endpointing.silence_ms
                        encoded.append("endpointing.silence_ms")
                        conditional.append("endpointing.silence_ms")
                    else:
                        omitted.append("endpointing.silence_ms")
                if endpointing.sensitivity is not None:
                    if -1.0 <= endpointing.sensitivity <= 1.0:
                        payload["endpoint_sensitivity"] = endpointing.sensitivity
                        encoded.append("endpointing.sensitivity")
                        conditional.append("endpointing.sensitivity_model")
                    else:
                        omitted.append("endpointing.sensitivity")
                if endpointing.semantic is False:
                    unsupported.append("endpointing.semantic_false")
                elif endpointing.semantic is True and endpointing.enabled is None:
                    payload["enable_endpoint_detection"] = True
                    encoded.append("endpointing.semantic")

        return BackendProjection(
            target=target,
            payload=payload,
            report=ProjectionReport(
                encoded=tuple(encoded),
                omitted=tuple(omitted),
                conditional=tuple(conditional),
                unsupported=tuple(unsupported),
                target_slug=target.provider_slug,
            ),
        )


SONIOX_PROFILES = {
    SONIOX_ASYNC_PROFILE_ID: SonioxProfile(realtime=False),
    SONIOX_REALTIME_PROFILE_ID: SonioxProfile(realtime=True),
}


def get_soniox_projection_payload(
    extensions: PreparedRequestExtensions | None,
    *,
    expected_profile_id: str,
) -> dict[str, Any]:
    """Return one matching direct Soniox projection, otherwise fail closed."""

    if extensions is None:
        return {}
    if expected_profile_id not in SONIOX_PROFILES:
        return {}
    matches = [
        projection
        for projection in extensions.backend_projections
        if projection.target.profile_id == expected_profile_id
        and projection.target.gateway == "direct"
        and projection.target.provider_slug == _SONIOX_PROVIDER_SLUG
    ]
    if len(matches) != 1:
        return {}
    return dict(matches[0].payload)
