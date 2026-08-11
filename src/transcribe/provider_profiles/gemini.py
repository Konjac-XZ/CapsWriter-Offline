"""Gemini ``generateContent`` projection for audio transcription.

Gemini consumes audio and text as a multimodal generation request.  The text
part can condition a transcript, but it is not an ASR-native hotword, language,
or decoding-control interface.  Keep those semantics visible as conditional,
lossy prompt mappings rather than claiming native support.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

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


GEMINI_PROFILES = {"gemini": GeminiGenerateContentProfile()}
