"""Backend profiles and route planning for OpenRouter transcription.

OpenRouter's transcription endpoint does not expose a stable, cross-provider
prompt contract.  Semantic context is therefore projected only for explicitly
known backend profiles and is always placed below ``provider.options[slug]``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from src.provider.domain import ResolvedModel
from src.transcribe.backend_profiles import BackendProfile
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    ExecutionPlan,
    FeatureSupport,
    MappingKind,
    ProjectionReport,
    RecognitionContext,
    RecognitionOptions,
    RouteDeterminism,
    SupportStatus,
    TranscriptionCapabilities,
)

_DEFAULT_PROMPT_LIMIT = 4_000
_UNKNOWN_PROFILE_ID = "openrouter.unknown"


def _normalized_slugs(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = value.split(",")
    elif isinstance(value, Sequence):
        values = value
    else:
        return ()
    return tuple(
        dict.fromkeys(slug for item in values if (slug := str(item).strip().lower()))
    )


def _routing_settings(settings: Mapping[str, Any]) -> Mapping[str, Any]:
    routing = settings.get("routing")
    if isinstance(routing, Mapping):
        return routing
    provider = settings.get("provider")
    if isinstance(provider, Mapping):
        return provider
    return {}


def _options_slugs(settings: Mapping[str, Any]) -> tuple[str, ...]:
    candidates: list[str] = []
    provider = settings.get("provider")
    if isinstance(provider, Mapping):
        options = provider.get("options")
        if isinstance(options, Mapping):
            candidates.extend(str(slug) for slug in options)
    options = settings.get("provider_options")
    if isinstance(options, Mapping):
        candidates.extend(str(slug) for slug in options)
    legacy_slug = settings.get("prompt_provider_slug")
    if legacy_slug:
        candidates.append(str(legacy_slug))
    return _normalized_slugs(candidates)


def profile_id_for_backend(
    provider_slug: str,
    settings: Mapping[str, Any],
) -> str:
    """Resolve a profile from the actual backend slug and explicit settings.

    The upstream model name is intentionally not an input.  A name such as
    ``openai/whisper-large-v3`` identifies an OpenRouter model, not the backend
    that will execute the request.
    """

    slug = provider_slug.strip().lower()
    overrides = settings.get("backend_profiles")
    if isinstance(overrides, Mapping):
        override = str(overrides.get(slug) or "").strip().lower()
        if override:
            return override

    # Model identity may refine the option shape only after routing has already
    # established the actual backend slug.  It must never establish that slug.
    model = str(settings.get("model") or "").strip().lower()
    option_shape = str(settings.get("prompt_option_shape") or "auto").strip().lower()
    if slug == "openai" and (
        model == "openai/gpt-transcribe" or option_shape == "gpt_transcribe_context"
    ):
        return "openrouter.openai-gpt-transcribe"

    return {
        "groq": "openrouter.groq",
        "openai": "openrouter.openai",
        "google-vertex": "openrouter.google-vertex",
    }.get(slug, _UNKNOWN_PROFILE_ID)


def resolve_openrouter_execution_plan(
    settings: Mapping[str, Any],
    *,
    endpoint: str = "file_upload",
) -> ExecutionPlan:
    """Turn OpenRouter routing settings into an honest execution plan.

    Only an exclusive one-provider route is ``PINNED``.  An ordered/allowed
    provider list is ``UNPINNED`` because any listed backend can execute the
    request.  Options without a route selector remain ``UNKNOWN``: attaching
    options to a slug does not force OpenRouter to select that backend.
    """

    routing = _routing_settings(settings)
    only = _normalized_slugs(routing.get("only"))
    order = _normalized_slugs(routing.get("order"))
    routed_slugs = only or order
    allow_fallbacks = routing.get("allow_fallbacks")

    if routed_slugs:
        unknown_target_possible = allow_fallbacks is not False
        determinism = (
            RouteDeterminism.PINNED
            if len(routed_slugs) == 1 and allow_fallbacks is False
            else RouteDeterminism.UNPINNED
        )
        slugs = routed_slugs
    else:
        slugs = _options_slugs(settings)
        determinism = RouteDeterminism.UNKNOWN
        unknown_target_possible = True

    if slugs:
        targets = tuple(
            BackendTarget(
                gateway="openrouter",
                endpoint=endpoint,
                provider_slug=slug,
                profile_id=profile_id_for_backend(slug, settings),
            )
            for slug in slugs
        )
    else:
        targets = (
            BackendTarget(
                gateway="openrouter",
                endpoint=endpoint,
                provider_slug=None,
                profile_id=_UNKNOWN_PROFILE_ID,
            ),
        )

    return ExecutionPlan(
        adapter_type="openrouter",
        endpoint=endpoint,
        targets=targets,
        determinism=determinism,
        unknown_target_possible=unknown_target_possible,
    )


def _prompt_parts(
    context: RecognitionContext,
) -> tuple[list[tuple[str, str]], list[str]]:
    parts: list[tuple[str, str]] = []
    fields: list[str] = []
    if context.background:
        parts.append(("background", f"Context: {context.background}"))
        fields.append("background")
    if context.text_items:
        joined = "\n".join(item.text for item in context.text_items)
        parts.append(("text_context", f"Relevant text:\n{joined}"))
        fields.append("text_context")
    if context.hotwords:
        words = ", ".join(hint.text for hint in context.hotwords)
        parts.append(("hotwords", f"Expected vocabulary: {words}"))
        fields.append("hotwords")
    return parts, fields


def _bounded_prompt(
    context: RecognitionContext,
    limit: int,
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    parts, fields = _prompt_parts(context)
    prompt = "\n\n".join(text for _, text in parts)
    if len(prompt) <= limit:
        return prompt, tuple(fields), ()

    bounded = prompt[:limit].rstrip()
    truncated = tuple(field_name for field_name, text in parts if text not in bounded)
    return bounded, tuple(fields), truncated or tuple(fields[-1:])


@dataclass(frozen=True, slots=True)
class _PromptProfile(BackendProfile):
    shape: str
    prompt_limit: int = _DEFAULT_PROMPT_LIMIT

    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities:
        del model
        slugs = (target.provider_slug,) if target.provider_slug else ()
        lossy = FeatureSupport(
            status=SupportStatus.CONDITIONAL,
            mapping=MappingKind.LOSSY,
            target_slugs=slugs,
            constraints={"max_prompt_chars": self.prompt_limit},
        )
        return TranscriptionCapabilities(
            background=lossy,
            text_context=lossy,
            hotwords=lossy,
        )

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        del model, options
        prompt, encoded, truncated = _bounded_prompt(context, self.prompt_limit)
        unsupported = ("language_hints",) if context.language_hints else ()
        payload: dict[str, Any] = {}
        if prompt:
            if self.shape == "google_speech_v2":
                payload = {
                    "config": {
                        "features": {"customPromptConfig": {"customPrompt": prompt}}
                    }
                }
            else:
                payload = {"prompt": prompt}
        return BackendProjection(
            target=target,
            payload=payload,
            report=ProjectionReport(
                encoded=encoded,
                truncated=truncated,
                conditional=encoded,
                unsupported=unsupported,
                target_slug=target.provider_slug,
            ),
        )


@dataclass(frozen=True, slots=True)
class _OpenAIGptTranscribeProfile(BackendProfile):
    prompt_limit: int = _DEFAULT_PROMPT_LIMIT

    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities:
        del model
        slugs = (target.provider_slug,) if target.provider_slug else ()
        prompt_support = FeatureSupport(
            status=SupportStatus.CONDITIONAL,
            mapping=MappingKind.LOSSY,
            target_slugs=slugs,
            constraints={"max_prompt_chars": self.prompt_limit},
        )
        native_list = FeatureSupport(
            status=SupportStatus.CONDITIONAL,
            mapping=MappingKind.NATIVE,
            target_slugs=slugs,
        )
        return TranscriptionCapabilities(
            background=prompt_support,
            text_context=prompt_support,
            hotwords=native_list,
            language_hints=native_list,
        )

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        del model, options
        prompt_context = RecognitionContext(
            background=context.background,
            text_items=context.text_items,
            captured_at=context.captured_at,
        )
        prompt, prompt_fields, truncated = _bounded_prompt(
            prompt_context,
            self.prompt_limit,
        )
        payload: dict[str, Any] = {}
        encoded = list(prompt_fields)
        if prompt:
            payload["prompt"] = prompt
        if context.hotwords:
            payload["keywords"] = [hint.text for hint in context.hotwords]
            encoded.append("hotwords")
        if context.language_hints:
            payload["languages"] = list(context.language_hints)
            encoded.append("language_hints")
        return BackendProjection(
            target=target,
            payload=payload,
            report=ProjectionReport(
                encoded=tuple(encoded),
                truncated=truncated,
                conditional=tuple(encoded),
                target_slug=target.provider_slug,
            ),
        )


OPENROUTER_PROFILES: dict[str, BackendProfile] = {
    "openrouter.groq": _PromptProfile("flat"),
    "openrouter.openai": _PromptProfile("flat"),
    "openrouter.openai-gpt-transcribe": _OpenAIGptTranscribeProfile(),
    "openrouter.google-vertex": _PromptProfile("google_speech_v2"),
}
