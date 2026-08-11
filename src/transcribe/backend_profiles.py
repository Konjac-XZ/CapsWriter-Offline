"""Registry and protocol for concrete ASR backend profiles."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    ProjectionReport,
    RecognitionContext,
    RecognitionOptions,
    TranscriptionCapabilities,
)

if TYPE_CHECKING:
    from src.provider.domain import ResolvedModel


class BackendProfile(Protocol):
    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities: ...

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection: ...


class UnsupportedBackendProfile:
    """Fail-closed profile used until a backend has an explicit adapter."""

    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities:
        del target, model
        return TranscriptionCapabilities.none()

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        del model, options
        unsupported: list[str] = []
        if context.background:
            unsupported.append("background")
        if context.text_items:
            unsupported.append("text_context")
        if context.hotwords:
            unsupported.append("hotwords")
        if context.language_hints:
            unsupported.append("language_hints")
        return BackendProjection(
            target=target,
            report=ProjectionReport(
                unsupported=tuple(unsupported),
                target_slug=target.provider_slug,
            ),
        )


_UNSUPPORTED_PROFILE = UnsupportedBackendProfile()
_PROFILES: dict[str, BackendProfile] = {}
_BUILTINS_LOADED = False


def register_backend_profile(profile_id: str, profile: BackendProfile) -> None:
    normalized = str(profile_id).strip().lower()
    if not normalized:
        raise ValueError("Backend profile id cannot be empty")
    if normalized in _PROFILES:
        raise ValueError(f"Backend profile already registered: {normalized}")
    _PROFILES[normalized] = profile


def load_builtin_backend_profiles() -> None:
    """Register bundled profiles once, after the registry is initialized."""
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    from src.transcribe.provider_profiles import BUILTIN_BACKEND_PROFILES

    for profile_id, profile in BUILTIN_BACKEND_PROFILES.items():
        register_backend_profile(profile_id, profile)
    _BUILTINS_LOADED = True


def get_backend_profile(profile_id: str) -> BackendProfile:
    load_builtin_backend_profiles()
    return _PROFILES.get(str(profile_id).strip().lower(), _UNSUPPORTED_PROFILE)
