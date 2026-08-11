"""Capability and projection rules for Xiaomi MiMo ASR."""

from __future__ import annotations

from src.provider.domain import ResolvedModel
from src.transcribe.backend_profiles import BackendProfile
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    FeatureSupport,
    ProjectionReport,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TimestampGranularity,
    TranscriptionCapabilities,
)


_OUTPUT_OPTION_NAMES = (
    "punctuation",
    "text_normalization",
    "disfluency_removal",
    "timestamps.sentence",
    "timestamps.word",
    "diarization",
    "audio_events",
    "endpointing.enabled",
    "endpointing.silence_ms",
    "endpointing.sensitivity",
    "endpointing.semantic",
)


def _requested_output_options(options: RecognitionOptions) -> tuple[str, ...]:
    requested: list[str] = []
    if options.punctuation is not None:
        requested.append("options.punctuation")
    if options.text_normalization is not None:
        requested.append("options.text_normalization")
    if options.disfluency_removal is not None:
        requested.append("options.disfluency_removal")
    if options.timestamps is TimestampGranularity.SENTENCE:
        requested.append("options.timestamps.sentence")
    elif options.timestamps is TimestampGranularity.WORD:
        requested.append("options.timestamps.word")
    if options.diarization:
        requested.append("options.diarization")
    if options.audio_events:
        requested.append("options.audio_events")
    if options.endpointing is not None:
        if options.endpointing.enabled is not None:
            requested.append("options.endpointing.enabled")
        if options.endpointing.silence_ms is not None:
            requested.append("options.endpointing.silence_ms")
        if options.endpointing.sensitivity is not None:
            requested.append("options.endpointing.sensitivity")
        if options.endpointing.semantic is not None:
            requested.append("options.endpointing.semantic")
    return tuple(requested)


class XiaomiBackendProfile:
    """Fail closed because MiMo ASR has no verified generic control fields."""

    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities:
        del target, model
        return TranscriptionCapabilities(
            background=FeatureSupport(status=SupportStatus.UNSUPPORTED),
            text_context=FeatureSupport(status=SupportStatus.UNSUPPORTED),
            hotwords=FeatureSupport(status=SupportStatus.UNSUPPORTED),
            language_hints=FeatureSupport(status=SupportStatus.UNSUPPORTED),
            output_options={
                name: FeatureSupport(status=SupportStatus.UNSUPPORTED)
                for name in _OUTPUT_OPTION_NAMES
            },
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
        omitted: list[str] = []
        if context.background:
            omitted.append("background")
        if context.text_items:
            omitted.append("text_context")
        if context.hotwords:
            omitted.append("hotwords")
        if context.language_hints:
            omitted.append("language_hints")
        omitted.extend(_requested_output_options(options))
        unsupported = tuple(omitted)
        return BackendProjection(
            target=target,
            payload={},
            report=ProjectionReport(
                omitted=unsupported,
                unsupported=unsupported,
                target_slug=target.provider_slug,
            ),
        )


XIAOMI_PROFILES: dict[str, BackendProfile] = {
    "xiaomi": XiaomiBackendProfile(),
}


__all__ = ["XIAOMI_PROFILES", "XiaomiBackendProfile"]
