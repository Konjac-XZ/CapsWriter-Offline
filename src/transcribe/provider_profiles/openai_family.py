"""Backend profiles for multipart file-transcription providers.

The three adapters share a Python call shape, but not a stable wire schema.
In particular, Replicate inputs belong to the selected model version rather
than to Replicate itself, so that profile deliberately fails closed unless it
recognises the published ``openai/whisper`` model.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.provider.domain import ResolvedModel
from src.transcribe.openai.model_names import (
    is_current_transcription_model,
    openai_model_slug,
)
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    FeatureSupport,
    MappingKind,
    ProjectionReport,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TimestampGranularity,
    TranscriptionCapabilities,
)


def _support(
    status: SupportStatus,
    mapping: MappingKind | None = None,
    **constraints: Any,
) -> FeatureSupport:
    return FeatureSupport(status=status, mapping=mapping, constraints=constraints)


def _semantic_prompt(context: RecognitionContext, *, hotwords: bool) -> str:
    parts: list[str] = []
    if context.background:
        parts.append(context.background)
    parts.extend(item.text for item in context.text_items)
    if hotwords and context.hotwords:
        vocabulary = ", ".join(word.text for word in context.hotwords)
        parts.append(f"Expected vocabulary: {vocabulary}")
    return "\n".join(parts)


def _first_language(
    context: RecognitionContext,
    payload: dict[str, Any],
    encoded: list[str],
    truncated: list[str],
    *,
    field_name: str,
) -> None:
    if not context.language_hints:
        return
    payload[field_name] = context.language_hints[0]
    encoded.append("language_hints")
    if len(context.language_hints) > 1:
        truncated.append("language_hints")


def _context_feature_names(context: RecognitionContext) -> list[str]:
    names: list[str] = []
    if context.background:
        names.append("background")
    if context.text_items:
        names.append("text_context")
    if context.hotwords:
        names.append("hotwords")
    return names


def _is_current_transcribe_model(model: ResolvedModel) -> bool:
    return is_current_transcription_model(model.upstream_model)


def _valid_openai_keyword(value: str) -> bool:
    return not any(char in value for char in "<>\r\n")


@dataclass(frozen=True, slots=True)
class OpenAIFileProfile:
    """Projection for OpenAI's ``/v1/audio/transcriptions`` endpoint."""

    def capabilities(
        self, target: BackendTarget, model: ResolvedModel
    ) -> TranscriptionCapabilities:
        del target
        if _is_current_transcribe_model(model):
            prompt = _support(
                SupportStatus.GUARANTEED,
                MappingKind.LOSSY,
                field="prompt",
            )
            native_list = _support(
                SupportStatus.GUARANTEED,
                MappingKind.NATIVE,
            )
            return TranscriptionCapabilities(
                background=prompt,
                text_context=prompt,
                hotwords=native_list,
                language_hints=_support(
                    SupportStatus.GUARANTEED,
                    MappingKind.NATIVE,
                    format="ISO-639-1, selected ISO-639-3, or regional zh locale",
                ),
                output_options={
                    "timestamps": _support(SupportStatus.UNSUPPORTED),
                    "diarization": _support(SupportStatus.UNSUPPORTED),
                },
                dynamic_context_update=(
                    model.input_mode.value == "live_audio"
                    and openai_model_slug(model.upstream_model)
                    in {"gpt-live-transcribe", "gpt-realtime-whisper"}
                ),
            )
        diarize_model = model.upstream_model.strip().lower() == (
            "gpt-4o-transcribe-diarize"
        )
        whisper_model = model.upstream_model.strip().lower() == "whisper-1"
        prompt = (
            _support(SupportStatus.UNSUPPORTED)
            if diarize_model
            else _support(
                SupportStatus.CONDITIONAL,
                MappingKind.LOSSY,
                field="prompt",
                model_dependent=True,
            )
        )
        return TranscriptionCapabilities(
            background=prompt,
            text_context=prompt,
            hotwords=prompt,
            language_hints=_support(
                SupportStatus.CONDITIONAL,
                MappingKind.NATIVE,
                maximum=1,
                format="ISO-639-1",
            ),
            output_options={
                "timestamps": _support(
                    SupportStatus.CONDITIONAL
                    if whisper_model
                    else SupportStatus.UNSUPPORTED,
                    MappingKind.NATIVE if whisper_model else None,
                    requires_response_format="verbose_json",
                    required_model="whisper-1",
                ),
                "diarization": _support(
                    SupportStatus.GUARANTEED
                    if diarize_model
                    else SupportStatus.UNSUPPORTED,
                    MappingKind.NATIVE if diarize_model else None,
                    required_model="gpt-4o-transcribe-diarize",
                ),
            },
        )

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        payload: dict[str, Any] = {}
        encoded: list[str] = []
        omitted: list[str] = []
        unsupported: list[str] = []
        truncated: list[str] = []
        conditional: list[str] = []
        current_transcribe_model = _is_current_transcribe_model(model)
        diarize_model = model.upstream_model.strip().lower() == (
            "gpt-4o-transcribe-diarize"
        )
        whisper_model = model.upstream_model.strip().lower() == "whisper-1"

        if current_transcribe_model:
            prompt_features: list[str] = []
            if context.background:
                prompt_features.append("background")
            if context.text_items:
                prompt_features.append("text_context")
            prompt = _semantic_prompt(context, hotwords=False)
            if prompt:
                payload["prompt"] = prompt
                encoded.extend(prompt_features)
            if context.hotwords:
                keywords = [
                    hint.text
                    for hint in context.hotwords
                    if _valid_openai_keyword(hint.text)
                ]
                if keywords:
                    payload["keywords"] = keywords
                    encoded.append("hotwords")
                if len(keywords) != len(context.hotwords):
                    omitted.append("hotwords")
            if context.language_hints:
                payload["languages"] = list(context.language_hints)
                encoded.append("language_hints")
        else:
            prompt_features = _context_feature_names(context)
            if prompt_features:
                if diarize_model:
                    unsupported.extend(prompt_features)
                else:
                    payload["prompt"] = _semantic_prompt(context, hotwords=True)
                    encoded.extend(prompt_features)
                    conditional.extend(prompt_features)

            _first_language(
                context,
                payload,
                encoded,
                truncated,
                field_name="language",
            )

        if options.timestamps is not TimestampGranularity.NONE:
            if not whisper_model:
                unsupported.append("timestamps")
            else:
                granularity = (
                    "word"
                    if options.timestamps is TimestampGranularity.WORD
                    else "segment"
                )
                payload["response_format"] = "verbose_json"
                payload["timestamp_granularities"] = [granularity]
                encoded.append("timestamps")
                conditional.append("timestamps")

        if options.diarization:
            if diarize_model:
                payload["response_format"] = "diarized_json"
                encoded.append("diarization")
            else:
                unsupported.append("diarization")

        return BackendProjection(
            target=target,
            payload=payload,
            report=ProjectionReport(
                encoded=tuple(dict.fromkeys(encoded)),
                omitted=tuple(dict.fromkeys(omitted)),
                truncated=tuple(dict.fromkeys(truncated)),
                conditional=tuple(dict.fromkeys(conditional)),
                unsupported=tuple(dict.fromkeys(unsupported)),
                target_slug=target.provider_slug,
            ),
        )


def _is_published_replicate_whisper(model: ResolvedModel) -> bool:
    value = model.upstream_model.strip().lower()
    return value == "openai/whisper" or value.startswith("openai/whisper:")


@dataclass(frozen=True, slots=True)
class ReplicateWhisperProfile:
    """Projection for Replicate's published ``openai/whisper`` schema only."""

    def capabilities(
        self, target: BackendTarget, model: ResolvedModel
    ) -> TranscriptionCapabilities:
        del target
        known = _is_published_replicate_whisper(model)
        status = SupportStatus.CONDITIONAL if known else SupportStatus.UNKNOWN
        mapping = MappingKind.LOSSY if known else None
        return TranscriptionCapabilities(
            background=_support(
                status, mapping, schema="openai/whisper", field="initial_prompt"
            ),
            text_context=_support(
                status, mapping, schema="openai/whisper", field="initial_prompt"
            ),
            hotwords=_support(
                status, mapping, schema="openai/whisper", field="initial_prompt"
            ),
            language_hints=_support(
                status,
                MappingKind.NATIVE if known else None,
                schema="openai/whisper",
                maximum=1,
            ),
        )

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        del options
        if not _is_published_replicate_whisper(model):
            unsupported = _context_feature_names(context)
            if context.language_hints:
                unsupported.append("language_hints")
            return BackendProjection(
                target=target,
                report=ProjectionReport(
                    unsupported=tuple(unsupported), target_slug=target.provider_slug
                ),
            )

        payload: dict[str, Any] = {}
        encoded = _context_feature_names(context)
        conditional = list(encoded)
        truncated: list[str] = []
        prompt = _semantic_prompt(context, hotwords=True)
        if prompt:
            payload["initial_prompt"] = prompt
        _first_language(
            context,
            payload,
            encoded,
            truncated,
            field_name="language",
        )
        if context.language_hints:
            conditional.append("language_hints")
        return BackendProjection(
            target=target,
            payload=payload,
            report=ProjectionReport(
                encoded=tuple(dict.fromkeys(encoded)),
                truncated=tuple(dict.fromkeys(truncated)),
                conditional=tuple(dict.fromkeys(conditional)),
                target_slug=target.provider_slug,
            ),
        )


_KEYTERM_FORBIDDEN = frozenset("<>{}[]\\")


def _valid_elevenlabs_keyterm(value: str) -> bool:
    return (
        len(value) < 50
        and len(value.split()) <= 5
        and not any(char in value for char in _KEYTERM_FORBIDDEN)
    )


@dataclass(frozen=True, slots=True)
class ElevenLabsFileProfile:
    """Projection for ElevenLabs Scribe batch transcription."""

    def capabilities(
        self, target: BackendTarget, model: ResolvedModel
    ) -> TranscriptionCapabilities:
        del target
        scribe_v2 = model.upstream_model.strip().lower().startswith("scribe_v2")
        return TranscriptionCapabilities(
            hotwords=_support(
                SupportStatus.GUARANTEED if scribe_v2 else SupportStatus.UNSUPPORTED,
                MappingKind.NATIVE if scribe_v2 else None,
                maximum=1000,
                maximum_characters=49,
                maximum_words=5,
                model="scribe_v2",
            ),
            language_hints=_support(
                SupportStatus.GUARANTEED,
                MappingKind.NATIVE,
                maximum=1,
                format="ISO-639-1 or ISO-639-3",
            ),
            output_options={
                "timestamps": _support(
                    SupportStatus.GUARANTEED,
                    MappingKind.NATIVE,
                    supported=("none", "word"),
                ),
                "diarization": _support(SupportStatus.GUARANTEED, MappingKind.NATIVE),
                "audio_events": _support(SupportStatus.GUARANTEED, MappingKind.NATIVE),
            },
        )

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        payload: dict[str, Any] = {}
        encoded: list[str] = []
        unsupported: list[str] = []
        omitted: list[str] = []
        truncated: list[str] = []

        if context.background:
            unsupported.append("background")
        if context.text_items:
            unsupported.append("text_context")

        if context.hotwords:
            if model.upstream_model.strip().lower().startswith("scribe_v2"):
                valid = [
                    hint.text
                    for hint in context.hotwords
                    if _valid_elevenlabs_keyterm(hint.text)
                ]
                if len(valid) != len(context.hotwords):
                    omitted.append("hotwords")
                if len(valid) > 1000:
                    valid = valid[:1000]
                    truncated.append("hotwords")
                if valid:
                    payload["keyterms"] = valid
                    encoded.append("hotwords")
            else:
                unsupported.append("hotwords")

        _first_language(
            context,
            payload,
            encoded,
            truncated,
            field_name="language_code",
        )

        if options.timestamps is TimestampGranularity.WORD:
            payload["timestamps_granularity"] = "word"
            encoded.append("timestamps")
        elif options.timestamps is TimestampGranularity.SENTENCE:
            unsupported.append("timestamps")
        if options.diarization:
            payload["diarize"] = True
            encoded.append("diarization")
        if options.audio_events:
            payload["tag_audio_events"] = True
            encoded.append("audio_events")

        return BackendProjection(
            target=target,
            payload=payload,
            report=ProjectionReport(
                encoded=tuple(dict.fromkeys(encoded)),
                omitted=tuple(dict.fromkeys(omitted)),
                truncated=tuple(dict.fromkeys(truncated)),
                unsupported=tuple(dict.fromkeys(unsupported)),
                target_slug=target.provider_slug,
            ),
        )


OPENAI_FAMILY_PROFILES = {
    "openai": OpenAIFileProfile(),
    "replicate": ReplicateWhisperProfile(),
    "elevenlabs": ElevenLabsFileProfile(),
}
