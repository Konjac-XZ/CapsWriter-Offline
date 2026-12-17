"""Provider-neutral transcription request contracts.

The contracts in this module describe what CapsWriter wants from speech
recognition.  Provider profiles translate these immutable values into concrete
HTTP, SDK, or WebSocket fields.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Mapping


class ContextCaptureStatus(StrEnum):
    DISABLED = "disabled"
    READY = "ready"
    UNAVAILABLE = "unavailable"
    TIMED_OUT = "timed_out"


class TextContextKind(StrEnum):
    BACKGROUND = "background"
    DOMAIN = "domain"
    SCENE = "scene"
    FOREGROUND_TEXT = "foreground_text"
    PRIOR_USER_TRANSCRIPT = "prior_user_transcript"
    PRIOR_ASSISTANT_REPLY = "prior_assistant_reply"


class HintStrength(StrEnum):
    NORMAL = "normal"
    HIGH = "high"
    CRITICAL = "critical"


class SupportStatus(StrEnum):
    GUARANTEED = "guaranteed"
    CONDITIONAL = "conditional"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class MappingKind(StrEnum):
    NATIVE = "native"
    LOSSY = "lossy"
    EMULATED = "emulated"


class RouteDeterminism(StrEnum):
    PINNED = "pinned"
    UNPINNED = "unpinned"
    UNKNOWN = "unknown"


class TimestampGranularity(StrEnum):
    NONE = "none"
    SENTENCE = "sentence"
    WORD = "word"


@dataclass(frozen=True, slots=True)
class TextContextItem:
    kind: TextContextKind
    text: str
    priority: int = 0

    def __post_init__(self) -> None:
        normalized = str(self.text).strip()
        if not normalized:
            raise ValueError("Text context cannot be empty")
        object.__setattr__(self, "text", normalized)


@dataclass(frozen=True, slots=True)
class HotwordHint:
    text: str
    strength: HintStrength = HintStrength.HIGH
    source: str = "user_lexicon"

    def __post_init__(self) -> None:
        normalized = str(self.text).strip()
        if not normalized:
            raise ValueError("Hotword text cannot be empty")
        object.__setattr__(self, "text", normalized)
        object.__setattr__(self, "source", str(self.source).strip() or "unknown")


@dataclass(frozen=True, slots=True)
class RecognitionContext:
    """Immutable semantic hints captured for one logical ASR request.

    ``text_items`` are ordered chronologically from oldest to newest.  Backend
    profiles that require a different wire order must transform that order at
    projection time.
    """

    background: str | None = None
    text_items: tuple[TextContextItem, ...] = ()
    hotwords: tuple[HotwordHint, ...] = ()
    language_hints: tuple[str, ...] = ()
    captured_at: float = field(default_factory=time.time)
    # None means no task snapshot was requested (e.g. standalone SDK use).
    capture_status: ContextCaptureStatus | None = None

    def __post_init__(self) -> None:
        background = str(self.background).strip() if self.background else None
        languages = tuple(
            dict.fromkeys(
                str(value).strip().lower()
                for value in self.language_hints
                if str(value).strip()
            )
        )
        object.__setattr__(self, "background", background)
        object.__setattr__(self, "text_items", tuple(self.text_items))
        object.__setattr__(self, "hotwords", tuple(self.hotwords))
        object.__setattr__(self, "language_hints", languages)

    @property
    def is_empty(self) -> bool:
        return not (
            self.background or self.text_items or self.hotwords or self.language_hints
        )


@dataclass(frozen=True, slots=True)
class EndpointingOptions:
    enabled: bool | None = None
    silence_ms: int | None = None
    sensitivity: float | None = None
    semantic: bool | None = None


@dataclass(frozen=True, slots=True)
class RecognitionOptions:
    punctuation: bool | None = None
    text_normalization: bool | None = None
    disfluency_removal: bool | None = None
    timestamps: TimestampGranularity = TimestampGranularity.NONE
    diarization: bool = False
    audio_events: bool = False
    endpointing: EndpointingOptions | None = None


@dataclass(frozen=True, slots=True)
class BackendTarget:
    gateway: str
    endpoint: str
    provider_slug: str | None
    profile_id: str

    def __post_init__(self) -> None:
        for field_name in ("gateway", "endpoint", "profile_id"):
            value = str(getattr(self, field_name)).strip()
            if not value:
                raise ValueError(f"Backend target {field_name} cannot be empty")
            object.__setattr__(self, field_name, value)
        if self.provider_slug is not None:
            slug = str(self.provider_slug).strip()
            object.__setattr__(self, "provider_slug", slug or None)


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    adapter_type: str
    endpoint: str
    targets: tuple[BackendTarget, ...]
    determinism: RouteDeterminism = RouteDeterminism.PINNED
    unknown_target_possible: bool = False

    def __post_init__(self) -> None:
        targets = tuple(self.targets)
        if not targets:
            raise ValueError("Execution plan requires at least one backend target")
        object.__setattr__(self, "targets", targets)

    @classmethod
    def single(
        cls,
        *,
        adapter_type: str,
        endpoint: str,
        provider_slug: str | None,
        profile_id: str,
    ) -> ExecutionPlan:
        target = BackendTarget(
            gateway="direct",
            endpoint=endpoint,
            provider_slug=provider_slug,
            profile_id=profile_id,
        )
        return cls(adapter_type, endpoint, (target,))


@dataclass(frozen=True, slots=True)
class FeatureSupport:
    status: SupportStatus = SupportStatus.UNSUPPORTED
    mapping: MappingKind | None = None
    target_slugs: tuple[str, ...] = ()
    constraints: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_slugs", tuple(self.target_slugs))
        object.__setattr__(
            self, "constraints", MappingProxyType(dict(self.constraints))
        )


@dataclass(frozen=True, slots=True)
class TranscriptionCapabilities:
    background: FeatureSupport = field(default_factory=FeatureSupport)
    text_context: FeatureSupport = field(default_factory=FeatureSupport)
    hotwords: FeatureSupport = field(default_factory=FeatureSupport)
    language_hints: FeatureSupport = field(default_factory=FeatureSupport)
    output_options: Mapping[str, FeatureSupport] = field(default_factory=dict)
    dynamic_context_update: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "output_options",
            MappingProxyType(dict(self.output_options)),
        )

    @classmethod
    def none(cls) -> TranscriptionCapabilities:
        return cls()


@dataclass(frozen=True, slots=True)
class ProjectionReport:
    encoded: tuple[str, ...] = ()
    omitted: tuple[str, ...] = ()
    truncated: tuple[str, ...] = ()
    conditional: tuple[str, ...] = ()
    unsupported: tuple[str, ...] = ()
    target_slug: str | None = None


@dataclass(frozen=True, slots=True)
class BackendProjection:
    target: BackendTarget
    payload: Mapping[str, Any] = field(default_factory=dict)
    report: ProjectionReport = field(default_factory=ProjectionReport)

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))


@dataclass(frozen=True, slots=True)
class PreparedRequestExtensions:
    common_fields: Mapping[str, Any] = field(default_factory=dict)
    backend_projections: tuple[BackendProjection, ...] = ()
    guarantee: SupportStatus = SupportStatus.UNSUPPORTED

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "common_fields", MappingProxyType(dict(self.common_fields))
        )
        object.__setattr__(self, "backend_projections", tuple(self.backend_projections))

    @classmethod
    def empty(cls) -> PreparedRequestExtensions:
        return cls()
