"""Capability and projection rules for ByteDance Doubao ASR.

ByteDance uses one native ``request.corpus.context`` JSON string for both
direct hotwords and dialogue context.  Direct hotwords do not require a
pre-created boosting table; ``boosting_table_id`` and ``boosting_table_name``
are separate, optional console-managed resources.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from src.provider.domain import InputMode, ResolvedModel
from src.transcribe.backend_profiles import BackendProfile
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

_TARGET_SLUGS = ("bytedance",)
_MAX_CONTEXT_TURNS = 20


def _support(
    status: SupportStatus,
    mapping: MappingKind | None = None,
    **constraints: object,
) -> FeatureSupport:
    return FeatureSupport(
        status=status,
        mapping=mapping,
        target_slugs=_TARGET_SLUGS,
        constraints=constraints,
    )


def _canonical_language(value: str) -> str:
    normalized = value.strip().replace("_", "-").casefold()
    aliases = {
        "zh": "zh-CN",
        "zh-cn": "zh-CN",
        "en": "en-US",
        "en-us": "en-US",
        "ja": "ja-JP",
        "ja-jp": "ja-JP",
        "ko": "ko-KR",
        "ko-kr": "ko-KR",
    }
    return aliases.get(normalized, value.strip())


def _context_payload(
    context: RecognitionContext,
) -> tuple[str | None, bool, bool]:
    body: dict[str, object] = {}
    if context.hotwords:
        body["hotwords"] = [{"word": hint.text} for hint in context.hotwords]

    # The API requires newest-to-oldest ordering.  RecognitionContext preserves
    # capture order, so do not sort by kind or priority at the provider seam.
    context_data = [{"text": item.text} for item in context.text_items]
    if context.background:
        context_data.append({"text": context.background})
    truncated = len(context_data) > _MAX_CONTEXT_TURNS
    context_data = context_data[:_MAX_CONTEXT_TURNS]
    background_included = bool(
        context.background and len(context.text_items) < _MAX_CONTEXT_TURNS
    )
    if context_data:
        body["context_type"] = "dialog_ctx"
        body["context_data"] = context_data

    if not body:
        return None, truncated, background_included
    return (
        json.dumps(body, ensure_ascii=False, separators=(",", ":")),
        truncated,
        background_included,
    )


@dataclass(frozen=True, slots=True)
class ByteDanceBackendProfile:
    """Project common ASR semantics into a Doubao request delta."""

    streaming: bool | None = None

    def _is_streaming(self, target: BackendTarget, model: ResolvedModel) -> bool:
        if self.streaming is not None:
            return self.streaming
        if target.profile_id.casefold().endswith(".streaming"):
            return True
        if target.profile_id.casefold().endswith(".nonstream"):
            return False
        return model.input_mode is InputMode.LIVE_AUDIO

    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities:
        streaming = self._is_streaming(target, model)
        hotword_limit = (
            "100 tokens for bidirectional streaming; 5000 words for nostream input"
            if streaming
            else "not stated on the Flash API page; upstream nostream limit applies"
        )
        return TranscriptionCapabilities(
            background=_support(
                SupportStatus.GUARANTEED,
                MappingKind.LOSSY,
                upstream_field="request.corpus.context.context_data[].text",
                context_type="dialog_ctx",
                max_tokens=800,
                max_turns=_MAX_CONTEXT_TURNS,
                loss="background role is not preserved",
            ),
            text_context=_support(
                SupportStatus.GUARANTEED,
                MappingKind.LOSSY,
                upstream_field="request.corpus.context.context_data[].text",
                serialized_as="JSON string",
                order="newest to oldest",
                max_tokens=800,
                max_turns=_MAX_CONTEXT_TURNS,
                loss="text kind, role, and priority are not preserved",
            ),
            hotwords=_support(
                SupportStatus.GUARANTEED,
                MappingKind.LOSSY,
                upstream_field="request.corpus.context.hotwords[].word",
                serialized_as="JSON string",
                precreated_resource_required=False,
                limit=hotword_limit,
                loss="hint strength and source are not representable",
            ),
            language_hints=_support(
                SupportStatus.CONDITIONAL,
                MappingKind.LOSSY,
                upstream_field="audio.language",
                max_items=1,
                condition="language must be in the resource model's allowlist",
            ),
            output_options={
                "punctuation": _support(
                    SupportStatus.GUARANTEED,
                    MappingKind.NATIVE,
                    upstream_field="request.enable_punc",
                ),
                "text_normalization": _support(
                    SupportStatus.GUARANTEED,
                    MappingKind.NATIVE,
                    upstream_field="request.enable_itn",
                ),
                "disfluency_removal": _support(
                    SupportStatus.GUARANTEED,
                    MappingKind.NATIVE,
                    upstream_field="request.enable_ddc",
                ),
                "timestamps.sentence": _support(
                    SupportStatus.GUARANTEED,
                    MappingKind.NATIVE,
                    upstream_field="request.show_utterances",
                    response_fields=("utterances.start_time", "utterances.end_time"),
                ),
                "timestamps.word": _support(
                    SupportStatus.GUARANTEED,
                    MappingKind.NATIVE,
                    upstream_field="request.show_utterances",
                    response_fields=(
                        "utterances.words.start_time",
                        "utterances.words.end_time",
                    ),
                ),
                "diarization": _support(
                    SupportStatus.CONDITIONAL,
                    MappingKind.NATIVE,
                    upstream_field="request.enable_speaker_info",
                    conditions=(
                        "language omitted or zh-CN",
                        "streaming requires enable_nonstream=true",
                        "ssd_version=200 recommended for ASR 2.0",
                    ),
                ),
                "audio_events": _support(SupportStatus.UNSUPPORTED),
                "endpointing.enabled": _support(
                    SupportStatus.UNSUPPORTED
                    if streaming
                    else SupportStatus.GUARANTEED,
                    None if streaming else MappingKind.NATIVE,
                    upstream_field=None if streaming else "request.vad_segment",
                    reason=(
                        "streaming has no dedicated endpointing enable switch; "
                        "enable_nonstream controls second-pass recognition"
                        if streaming
                        else None
                    ),
                ),
                "endpointing.silence_ms": _support(
                    SupportStatus.GUARANTEED,
                    MappingKind.NATIVE,
                    upstream_field="request.end_window_size",
                    min_ms=200 if streaming else 300,
                    max_ms=None if streaming else 5000,
                ),
                "endpointing.sensitivity": _support(SupportStatus.UNSUPPORTED),
                "endpointing.semantic": _support(
                    SupportStatus.CONDITIONAL,
                    MappingKind.NATIVE,
                    upstream_field="request.vad_segment",
                    conflict="end_window_size disables semantic segmentation",
                ),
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
        streaming = self._is_streaming(target, model)
        audio: dict[str, object] = {}
        request: dict[str, object] = {}
        encoded: list[str] = []
        truncated: list[str] = []
        omitted: list[str] = []
        conditional: list[str] = []
        unsupported: list[str] = []

        corpus_context, context_truncated, background_included = _context_payload(
            context
        )
        if corpus_context is not None:
            request["corpus"] = {"context": corpus_context}
        if context.background:
            if background_included:
                encoded.append("background")
                conditional.append(
                    "background:part of the 800-token/20-turn context limit"
                )
            else:
                omitted.append("background")
                truncated.append("background")
        if context.text_items:
            encoded.append("text_context")
            conditional.append("text_context:max 800 tokens and 20 turns")
            if context_truncated:
                truncated.append("text_context")
        if context.hotwords:
            encoded.append("hotwords")
            conditional.append(
                "hotwords:direct corpus.context hotwords, no boosting table required"
            )
            conditional.append(
                "hotwords:100-token bidirectional-streaming limit"
                if streaming
                else "hotwords:Flash API page does not state a numeric direct-hotword limit"
            )

        if context.language_hints:
            audio["language"] = _canonical_language(context.language_hints[0])
            encoded.append("language_hints")
            conditional.append("language_hints:resource-model allowlist applies")
            if len(context.language_hints) > 1:
                truncated.append("language_hints")

        if options.punctuation is not None:
            request["enable_punc"] = options.punctuation
            encoded.append("options.punctuation")
        if options.text_normalization is not None:
            request["enable_itn"] = options.text_normalization
            encoded.append("options.text_normalization")
        if options.disfluency_removal is not None:
            request["enable_ddc"] = options.disfluency_removal
            encoded.append("options.disfluency_removal")
        if options.timestamps is not TimestampGranularity.NONE:
            request["show_utterances"] = True
            encoded.append(f"options.timestamps.{options.timestamps.value}")

        if options.diarization:
            language = str(audio.get("language") or "")
            if language and language.casefold() != "zh-cn":
                unsupported.append("options.diarization")
                conditional.append(
                    "options.diarization:requires omitted language or zh-CN"
                )
            else:
                request["enable_speaker_info"] = True
                request["ssd_version"] = "200"
                if streaming:
                    request["enable_nonstream"] = True
                encoded.append("options.diarization")
                conditional.append(
                    "options.diarization:streaming requires nonstream second pass"
                )
        if options.audio_events:
            unsupported.append("options.audio_events")

        endpointing = options.endpointing
        if endpointing is not None:
            if endpointing.enabled is not None:
                if streaming:
                    unsupported.append("options.endpointing.enabled")
                else:
                    request["vad_segment"] = endpointing.enabled
                    encoded.append("options.endpointing.enabled")
            if endpointing.silence_ms is not None:
                minimum = 200 if streaming else 300
                maximum = endpointing.silence_ms if streaming else 5000
                clamped = max(minimum, min(maximum, endpointing.silence_ms))
                request["end_window_size"] = clamped
                encoded.append("options.endpointing.silence_ms")
                if clamped != endpointing.silence_ms:
                    truncated.append("options.endpointing.silence_ms")
            if endpointing.sensitivity is not None:
                unsupported.append("options.endpointing.sensitivity")
            if endpointing.semantic is not None:
                if streaming:
                    unsupported.append("options.endpointing.semantic")
                    conditional.append(
                        "options.endpointing.semantic:no explicit streaming toggle; "
                        "end_window_size disables semantic segmentation"
                    )
                else:
                    request["vad_segment"] = endpointing.semantic
                    encoded.append("options.endpointing.semantic")

        payload: dict[str, object] = {}
        if audio:
            payload["audio"] = audio
        if request:
            payload["request"] = request
        return BackendProjection(
            target=target,
            payload=payload,
            report=ProjectionReport(
                encoded=tuple(encoded),
                omitted=tuple(omitted),
                truncated=tuple(truncated),
                conditional=tuple(conditional),
                unsupported=tuple(unsupported),
                target_slug=target.provider_slug,
            ),
        )


_GENERIC_PROFILE = ByteDanceBackendProfile()
_NONSTREAM_PROFILE = ByteDanceBackendProfile(streaming=False)
_STREAMING_PROFILE = ByteDanceBackendProfile(streaming=True)

BYTEDANCE_PROFILES: dict[str, BackendProfile] = {
    "bytedance": _GENERIC_PROFILE,
    "bytedance.nonstream": _NONSTREAM_PROFILE,
    "bytedance.streaming": _STREAMING_PROFILE,
}


__all__ = ["BYTEDANCE_PROFILES", "ByteDanceBackendProfile"]
