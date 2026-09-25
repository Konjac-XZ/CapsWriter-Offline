"""Gemini ``generateContent`` projection for audio transcription.

Gemini consumes audio and text as a multimodal generation request.  The text
part can condition a transcript, but it is not an ASR-native hotword, language,
or decoding-control interface.  Keep those semantics visible as conditional,
lossy prompt mappings rather than claiming native support.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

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

if TYPE_CHECKING:
    from src.provider.domain import ResolvedModel


_PROMPT_CHAR_BUDGET = 16_000


def _conditional_prompt_support(
    target: BackendTarget,
    *,
    constraint: str,
) -> FeatureSupport:
    slugs = (target.provider_slug,) if target.provider_slug else ()
    return FeatureSupport(
        status=SupportStatus.CONDITIONAL,
        mapping=MappingKind.LOSSY,
        target_slugs=slugs,
        constraints={
            "transport_field": "contents[].parts[].text",
            "native_asr_control": False,
            "limitation": constraint,
        },
    )


class GeminiGenerateContentProfile:
    """Project semantic ASR hints into one bounded generation prompt."""

    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities:
        del model
        prompt_conditioning = _conditional_prompt_support(
            target,
            constraint="Model adherence is probabilistic and not transport-validated",
        )
        vocabulary_conditioning = _conditional_prompt_support(
            target,
            constraint=(
                "Vocabulary is described in the prompt; weights and exact spelling "
                "are not guaranteed"
            ),
        )
        language_conditioning = _conditional_prompt_support(
            target,
            constraint=(
                "Languages are natural-language instructions, not decoder language IDs"
            ),
        )
        generated_text_option = _conditional_prompt_support(
            target,
            constraint="Requested as a text-generation instruction only",
        )
        unsupported = FeatureSupport(
            status=SupportStatus.UNSUPPORTED,
            constraints={
                "response_contract": "plain_text",
                "limitation": "The current transport does not parse structured ASR output",
            },
        )
        return TranscriptionCapabilities(
            background=prompt_conditioning,
            text_context=prompt_conditioning,
            hotwords=vocabulary_conditioning,
            language_hints=language_conditioning,
            output_options={
                "punctuation": generated_text_option,
                "text_normalization": generated_text_option,
                "disfluency_removal": generated_text_option,
                "timestamps": unsupported,
                "diarization": unsupported,
                "audio_events": unsupported,
                "endpointing": unsupported,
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
        sections: list[str] = [
            "Transcribe the supplied audio accurately.",
            "Return only the transcript as plain text; do not add commentary.",
        ]
        encoded: list[str] = []
        omitted: list[str] = []
        truncated: list[str] = []

        def append_section(feature: str, title: str, content: str) -> None:
            block = f"\n\n{title}:\n{content.strip()}"
            used = sum(len(section) for section in sections)
            available = _PROMPT_CHAR_BUDGET - used
            if available <= 0:
                omitted.append(feature)
                truncated.append(feature)
                return
            if len(block) > available:
                block = block[:available].rstrip()
                truncated.append(feature)
            sections.append(block)
            encoded.append(feature)

        if context.background:
            append_section("background", "Background", context.background)

        if context.text_items:
            context_lines = [
                f"- [{item.kind.value}] {item.text}"
                for item in sorted(
                    context.text_items,
                    key=lambda item: item.priority,
                    reverse=True,
                )
            ]
            append_section(
                "text_context", "Relevant text context", "\n".join(context_lines)
            )

        if context.hotwords:
            hotword_lines = [f"- {hint.text}" for hint in context.hotwords]
            append_section(
                "hotwords",
                "Expected vocabulary (spelling hints, not mandatory output)",
                "\n".join(hotword_lines),
            )

        if context.language_hints:
            append_section(
                "language_hints",
                "Likely spoken languages",
                ", ".join(context.language_hints),
            )

        output_instructions: list[str] = []
        if options.punctuation is True:
            output_instructions.append("Use natural punctuation.")
            encoded.append("punctuation")
        elif options.punctuation is False:
            output_instructions.append("Do not add punctuation.")
            encoded.append("punctuation")

        if options.text_normalization is True:
            output_instructions.append("Normalize numbers and common written forms.")
            encoded.append("text_normalization")
        elif options.text_normalization is False:
            output_instructions.append(
                "Preserve spoken forms without text normalization."
            )
            encoded.append("text_normalization")

        if options.disfluency_removal is True:
            output_instructions.append("Remove filler words and speech disfluencies.")
            encoded.append("disfluency_removal")
        elif options.disfluency_removal is False:
            output_instructions.append("Retain filler words and speech disfluencies.")
            encoded.append("disfluency_removal")

        if output_instructions:
            # These short instructions are added last but still obey the common
            # prompt budget.  If the context exhausted it, report the affected
            # output controls as omitted instead of implying they were sent.
            output_features = [
                feature
                for feature in (
                    "punctuation",
                    "text_normalization",
                    "disfluency_removal",
                )
                if feature in encoded
            ]
            for feature in output_features:
                encoded.remove(feature)
            append_section(
                "output_options",
                "Transcript formatting",
                " ".join(output_instructions),
            )
            for report_values in (encoded, omitted, truncated):
                if "output_options" in report_values:
                    report_values.remove("output_options")
                    report_values.extend(output_features)

        unsupported: list[str] = []
        if options.timestamps is not TimestampGranularity.NONE:
            unsupported.append("timestamps")
        if options.diarization:
            unsupported.append("diarization")
        if options.audio_events:
            unsupported.append("audio_events")
        if options.endpointing is not None:
            unsupported.append("endpointing")

        # Every encoded semantic is conditional because Gemini may disregard a
        # generation instruction.  This is a projection report, not an
        # assertion that the upstream model accepted or obeyed it.
        prompt = "".join(sections)
        return BackendProjection(
            target=target,
            payload={
                "prompt": prompt,
                "response_contract": "plain_text",
                "mapping": "generate_content_prompt",
            },
            report=ProjectionReport(
                encoded=tuple(dict.fromkeys(encoded)),
                omitted=tuple(dict.fromkeys(omitted)),
                truncated=tuple(dict.fromkeys(truncated)),
                conditional=tuple(dict.fromkeys(encoded)),
                unsupported=tuple(unsupported),
                target_slug=target.provider_slug,
            ),
        )


_LANGUAGE_ALIASES = {
    "en": "en-US",
    "zh": "cmn-Hans-CN",
    "zh-cn": "cmn-Hans-CN",
    "cmn-hans-cn": "cmn-Hans-CN",
    "yue": "yue-Hant-HK",
    "yue-hant-hk": "yue-Hant-HK",
}


def _language_code(hint: str) -> str | None:
    normalized = hint.strip().replace("_", "-").lower()
    if normalized in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[normalized]
    parts = normalized.split("-")
    if len(parts) < 2 or not all(part.isalnum() for part in parts):
        return None
    return "-".join(
        part.title() if len(part) == 4 else part.upper() if len(part) == 2 else part
        for part in parts
    )


class GeminiTranscribeProfile:
    """Map semantic ASR controls to Gemini 3.5 transcription fields."""

    def capabilities(
        self, target: BackendTarget, model: ResolvedModel
    ) -> TranscriptionCapabilities:
        del model
        native = FeatureSupport(
            status=SupportStatus.CONDITIONAL,
            mapping=MappingKind.NATIVE,
            target_slugs=(target.provider_slug,) if target.provider_slug else (),
        )
        unsupported = FeatureSupport(status=SupportStatus.UNSUPPORTED)
        return TranscriptionCapabilities(
            hotwords=native,
            language_hints=native,
            output_options={
                "punctuation": unsupported,
                "text_normalization": native,
                "disfluency_removal": native,
                "timestamps": native,
                "diarization": native,
                "audio_events": unsupported,
                "endpointing": unsupported,
            },
        )

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        config: dict[str, Any] = {}
        encoded: list[str] = []
        omitted: list[str] = []
        truncated: list[str] = []
        unsupported: list[str] = []

        languages = tuple(
            dict.fromkeys(
                code
                for hint in context.language_hints
                if (code := _language_code(hint)) is not None
            )
        )
        if languages:
            config["language_codes"] = list(languages)
            encoded.append("language_hints")
        if len(languages) < len(context.language_hints):
            omitted.append("language_hints")

        has_word_timestamps = options.timestamps is TimestampGranularity.WORD
        if options.timestamps not in (
            TimestampGranularity.NONE,
            TimestampGranularity.WORD,
        ):
            unsupported.append("timestamps")
        if has_word_timestamps or options.diarization:
            mode: dict[str, Any] = {"type": "verbatim"}
            if has_word_timestamps:
                mode["timestamp_granularities"] = ["word"]
                encoded.append("timestamps")
            if options.diarization:
                mode["diarization_mode"] = "speaker"
                encoded.append("diarization")
            config["mode"] = mode
            if options.disfluency_removal is True:
                unsupported.append("disfluency_removal")
            if options.text_normalization is True:
                unsupported.append("text_normalization")
        else:
            preferred_mode = str(
                model.settings.get("transcription_mode", "smart")
            ).lower()
            smart = preferred_mode == "smart"
            if options.disfluency_removal is not None:
                smart = options.disfluency_removal
            if (
                options.text_normalization is not None
                and options.disfluency_removal is None
            ):
                smart = options.text_normalization
            config["mode"] = "smart" if smart else {"type": "verbatim"}
            if options.disfluency_removal is not None:
                encoded.append("disfluency_removal")
            if options.text_normalization is not None:
                if options.text_normalization == smart:
                    encoded.append("text_normalization")
                else:
                    unsupported.append("text_normalization")

        if context.hotwords:
            if has_word_timestamps or options.diarization:
                omitted.append("hotwords")
            else:
                try:
                    configured_limit = int(
                        model.settings.get("custom_vocabulary_limit", 100)
                    )
                except (TypeError, ValueError):
                    configured_limit = 100
                limit = min(1000, max(0, configured_limit))
                words = list(dict.fromkeys(hint.text for hint in context.hotwords))
                if limit:
                    config["custom_vocabulary"] = words[:limit]
                    encoded.append("hotwords")
                else:
                    omitted.append("hotwords")
                if len(words) > limit:
                    truncated.append("hotwords")

        if context.background:
            unsupported.append("background")
        if context.text_items:
            unsupported.append("text_context")
        if options.punctuation is not None:
            unsupported.append("punctuation")
        if options.audio_events:
            unsupported.append("audio_events")
        if options.endpointing is not None:
            unsupported.append("endpointing")

        return BackendProjection(
            target=target,
            payload={"transcription_config": config},
            report=ProjectionReport(
                encoded=tuple(dict.fromkeys(encoded)),
                omitted=tuple(dict.fromkeys(omitted)),
                truncated=tuple(dict.fromkeys(truncated)),
                unsupported=tuple(dict.fromkeys(unsupported)),
                target_slug=target.provider_slug,
            ),
        )


GEMINI_PROFILES: dict[str, GeminiGenerateContentProfile | GeminiTranscribeProfile] = {
    "gemini": GeminiGenerateContentProfile(),
    "gemini_transcribe": GeminiTranscribeProfile(),
}
