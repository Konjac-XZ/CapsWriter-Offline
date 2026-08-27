from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.provider.domain import ResolvedModel
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    FeatureSupport,
    MappingKind,
    ProjectionReport,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TranscriptionCapabilities,
)

_PROMPT_MAX_CHARS = 1_024


def _support(mapping: MappingKind, **constraints: Any) -> FeatureSupport:
    return FeatureSupport(
        status=SupportStatus.GUARANTEED,
        mapping=mapping,
        constraints=constraints,
    )


def _prompt(context: RecognitionContext) -> tuple[str, bool]:
    parts: list[str] = []
    if context.background:
        parts.append(context.background)
    parts.extend(item.text for item in context.text_items)
    prompt = "\n".join(parts).strip()
    return prompt[:_PROMPT_MAX_CHARS], len(prompt) > _PROMPT_MAX_CHARS


def _valid_keyword(value: str) -> bool:
    normalized = value.strip()
    return bool(normalized) and not any(char in normalized for char in "<>\r\n\0")


@dataclass(frozen=True, slots=True)
class OAIProProfile:
    """Semantic projection for OAIPro transcription-intent sessions."""

    def capabilities(
        self, target: BackendTarget, model: ResolvedModel
    ) -> TranscriptionCapabilities:
        del target, model
        prompt = _support(
            MappingKind.LOSSY,
            field="prompt",
            max_prompt_chars=_PROMPT_MAX_CHARS,
        )
        return TranscriptionCapabilities(
            background=prompt,
            text_context=prompt,
            hotwords=_support(MappingKind.NATIVE, field="keywords"),
            language_hints=_support(
                MappingKind.NATIVE,
                field="languages",
                format="regional zh locale or ISO language code",
            ),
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
        truncated: list[str] = []

        prompt, prompt_truncated = _prompt(context)
        if prompt:
            payload["prompt"] = prompt
            if context.background:
                encoded.append("background")
            if context.text_items:
                encoded.append("text_context")
            if prompt_truncated:
                truncated.extend(
                    feature
                    for feature in ("background", "text_context")
                    if feature in encoded
                )

        keywords = [
            hint.text.strip() for hint in context.hotwords if _valid_keyword(hint.text)
        ]
        keywords = list(dict.fromkeys(keywords))
        if keywords:
            payload["keywords"] = keywords
            encoded.append("hotwords")
        if len(keywords) != len(context.hotwords):
            omitted.append("hotwords")

        languages = [
            language
            for language in dict.fromkeys(context.language_hints)
            if language in {"zh-cn", "en"}
        ]
        if languages:
            payload["languages"] = languages
            encoded.append("language_hints")
        if len(languages) != len(context.language_hints):
            omitted.append("language_hints")

        unsupported: list[str] = []
        if options.timestamps.value != "none":
            unsupported.append("timestamps")
        if options.diarization:
            unsupported.append("diarization")

        return BackendProjection(
            target=target,
            payload=payload,
            report=ProjectionReport(
                encoded=tuple(encoded),
                omitted=tuple(dict.fromkeys(omitted)),
                truncated=tuple(truncated),
                unsupported=tuple(unsupported),
                target_slug="oaipro",
            ),
        )


OAIPRO_PROFILES = {"oaipro": OAIProProfile()}
