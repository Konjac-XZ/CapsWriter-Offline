"""Tencent Hy-ASR backend profile."""

from __future__ import annotations

from src.provider.domain import ResolvedModel
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    FeatureSupport,
    HintStrength,
    MappingKind,
    ProjectionReport,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TextContextKind,
    TimestampGranularity,
    TranscriptionCapabilities,
)

_TARGET_SLUGS = ("tencent",)
_PREVIEW_MODEL = "hy-asr-3.0-preview"
_MAX_HOTWORDS = 128
_HOTWORD_WEIGHTS = {
    HintStrength.NORMAL: 5,
    HintStrength.HIGH: 10,
    HintStrength.CRITICAL: 11,
}


def _hotword_list(context: RecognitionContext) -> tuple[str, bool]:
    words: dict[str, int] = {}
    omitted = False
    for hint in context.hotwords:
        word = hint.text.strip()
        if (
            len(word) > 30
            or sum("\u4e00" <= char <= "\u9fff" for char in word) > 10
            or any(char.isspace() or char in ",|" for char in word)
        ):
            omitted = True
            continue
        if word not in words and len(words) >= _MAX_HOTWORDS:
            omitted = True
            continue
        words[word] = max(words.get(word, 0), _HOTWORD_WEIGHTS[hint.strength])
    return ",".join(f"{word}|{weight}" for word, weight in words.items()), omitted


def _context_prompt(context: RecognitionContext) -> list[dict[str, object]]:
    prompts: list[dict[str, object]] = []
    if context.background:
        prompts.append(
            {"context_type": "scene", "context_data": [{"text": context.background}]}
        )
    for item in context.text_items:
        prompt_type = "domain" if item.kind is TextContextKind.DOMAIN else "scene"
        prompts.append(
            {"context_type": prompt_type, "context_data": [{"text": item.text}]}
        )
    return prompts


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


class TencentHyAsrPreviewProfile:
    """Capabilities and request projection for Tencent's preview stream model."""

    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities:
        del target
        is_preview = model.upstream_model.strip().casefold() == _PREVIEW_MODEL
        if not is_preview:
            return TranscriptionCapabilities.none()

        return TranscriptionCapabilities(
            background=_support(
                SupportStatus.GUARANTEED,
                MappingKind.LOSSY,
                upstream_field="prompt[].context_data[].text",
            ),
            text_context=_support(
                SupportStatus.GUARANTEED,
                MappingKind.LOSSY,
                upstream_field="prompt[].context_data[].text",
            ),
            hotwords=_support(
                SupportStatus.CONDITIONAL,
                MappingKind.LOSSY,
                upstream_field="hotword_list",
                max_words=_MAX_HOTWORDS,
                max_chars_per_word=30,
            ),
            language_hints=_support(
                SupportStatus.UNSUPPORTED,
                reason=(
                    "Language coverage is selected by engine_model_type; the "
                    "request has no per-utterance language hint field"
                ),
                model=model.upstream_model,
            ),
            output_options={
                "punctuation": _support(
                    SupportStatus.CONDITIONAL,
                    MappingKind.LOSSY,
                    upstream_field="filter_punc",
                    false_means="filter sentence-final period only",
                    documented_for="Mandarin engines",
                ),
                "text_normalization": _support(
                    SupportStatus.CONDITIONAL,
                    MappingKind.LOSSY,
                    upstream_field="convert_num_mode",
                    scope="Chinese-to-Arabic numeral conversion only",
                    documented_for="Mandarin engines",
                ),
                "disfluency_removal": _support(
                    SupportStatus.CONDITIONAL,
                    MappingKind.LOSSY,
                    upstream_field="filter_modal",
                    true_value="partial filler-word filtering",
                    documented_for="Mandarin engines",
                ),
                "timestamps.sentence": _support(
                    SupportStatus.GUARANTEED,
                    MappingKind.NATIVE,
                    response_fields=("result.start_time", "result.end_time"),
                ),
                "timestamps.word": _support(
                    SupportStatus.UNSUPPORTED,
                    reason=(
                        "Hy-ASR-3.0-preview is absent from the documented "
                        "word_info engine allowlist"
                    ),
                ),
                "diarization": _support(
                    SupportStatus.UNSUPPORTED,
                    reason="The realtime endpoint has no speaker diarization control",
                ),
                "audio_events": _support(SupportStatus.UNSUPPORTED),
                "endpointing.enabled": _support(
                    SupportStatus.UNSUPPORTED,
                    reason="Hy-ASR-3.0-preview documentation excludes VAD",
                ),
                "endpointing.silence_ms": _support(
                    SupportStatus.UNSUPPORTED,
                    reason=(
                        "Hy-ASR-3.0-preview is absent from the documented "
                        "vad_silence_time engine allowlist"
                    ),
                ),
                "endpointing.sensitivity": _support(
                    SupportStatus.UNSUPPORTED,
                    reason="noise_threshold is not a VAD sensitivity contract",
                ),
                "endpointing.semantic": _support(SupportStatus.UNSUPPORTED),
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
        payload: dict[str, object] = {}
        encoded: list[str] = []
        conditional: list[str] = []
        omitted: list[str] = []
        unsupported: list[str] = []

        is_preview = model.upstream_model.strip().casefold() == _PREVIEW_MODEL
        if not is_preview:
            unsupported.append(f"model:{model.upstream_model}")
            return BackendProjection(
                target=target,
                report=ProjectionReport(
                    unsupported=tuple(unsupported),
                    target_slug=target.provider_slug,
                ),
            )

        content: dict[str, object] = {"context_type": "context"}
        prompt = _context_prompt(context)
        if prompt:
            content["prompt"] = prompt
            if context.background:
                encoded.append("background")
            if context.text_items:
                encoded.append("text_context")
            conditional.append("text_context:types mapped to scene or domain")
        hotwords, hotwords_omitted = _hotword_list(context)
        if hotwords:
            content["hotword_list"] = hotwords
            encoded.append("hotwords")
            conditional.append("hotwords:strength mapped to Tencent weights")
        if hotwords_omitted:
            omitted.append("hotwords")
        if len(content) > 1:
            payload["context_message"] = content
        if context.language_hints:
            unsupported.append("language_hints")

        if options.punctuation is not None:
            payload["filter_punc"] = 0 if options.punctuation else 1
            encoded.append("options.punctuation")
            conditional.append("options.punctuation:Mandarin engines only")
            if not options.punctuation:
                conditional.append(
                    "options.punctuation:false filters sentence-final period only"
                )

        if options.text_normalization is not None:
            payload["convert_num_mode"] = 1 if options.text_normalization else 0
            encoded.append("options.text_normalization")
            conditional.append(
                "options.text_normalization:numeral conversion on Mandarin engines only"
            )

        if options.disfluency_removal is not None:
            payload["filter_modal"] = 1 if options.disfluency_removal else 0
            encoded.append("options.disfluency_removal")
            conditional.append("options.disfluency_removal:Mandarin engines only")

        if options.timestamps is TimestampGranularity.SENTENCE:
            conditional.append("options.timestamps:returned in result metadata")
        elif options.timestamps is TimestampGranularity.WORD:
            unsupported.append("options.timestamps.word")

        if options.diarization:
            unsupported.append("options.diarization")
        if options.audio_events:
            unsupported.append("options.audio_events")

        endpointing = options.endpointing
        if endpointing is not None:
            if endpointing.enabled is not None:
                unsupported.append("options.endpointing.enabled")
            if endpointing.silence_ms is not None:
                unsupported.append("options.endpointing.silence_ms")
            if endpointing.sensitivity is not None:
                unsupported.append("options.endpointing.sensitivity")
            if endpointing.semantic:
                unsupported.append("options.endpointing.semantic")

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


_TENCENT_HY_ASR_PREVIEW_PROFILE = TencentHyAsrPreviewProfile()

# The generic key preserves the base provider's current direct-plan contract;
# the explicit key lets the provider move to model-specific profile ids without
# changing the profile implementation.
TENCENT_PROFILES = {
    "tencent": _TENCENT_HY_ASR_PREVIEW_PROFILE,
    "tencent.hy-asr-3.0-preview": _TENCENT_HY_ASR_PREVIEW_PROFILE,
}
