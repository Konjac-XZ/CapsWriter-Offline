"""Provider/model domain types shared by configuration, GUI, and transports."""

from __future__ import annotations

import io
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Awaitable, Callable, ClassVar, overload

from src.transcribe.contracts import (
    ExecutionPlan,
    PreparedRequestExtensions,
    RecognitionContext,
    RecognitionOptions,
)


class InputMode(StrEnum):
    """How audio reaches the transcription service."""

    FILE_UPLOAD = "file_upload"
    LIVE_AUDIO = "live_audio"


class TranscriptionOutcome(StrEnum):
    SUCCESS = "success"
    EMPTY = "empty"
    FAILURE = "failure"
    CANCELLED = "cancelled"


class FailureCategory(StrEnum):
    CONFIGURATION = "configuration"
    AUTHENTICATION = "authentication"
    AUTHORIZATION = "authorization"
    INPUT = "input"
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    HTTP = "http"
    PROTOCOL = "protocol"
    RESPONSE = "response"
    PROVIDER = "provider"
    UNSUPPORTED = "unsupported"
    INTERNAL = "internal"


class FailureCode(StrEnum):
    MISSING_CREDENTIAL = "missing_credential"
    INVALID_CONFIGURATION = "invalid_configuration"
    INVALID_INPUT = "invalid_input"
    INPUT_TOO_LARGE = "input_too_large"
    UNSUPPORTED_MODE = "unsupported_mode"
    AUTHENTICATION_FAILED = "authentication_failed"
    PERMISSION_DENIED = "permission_denied"
    RATE_LIMITED = "rate_limited"
    CONNECT_FAILED = "connect_failed"
    TIMED_OUT = "timed_out"
    HTTP_ERROR = "http_error"
    UPSTREAM_UNAVAILABLE = "upstream_unavailable"
    PROTOCOL_ERROR = "protocol_error"
    RESPONSE_PARSE_ERROR = "response_parse_error"
    PROVIDER_ERROR = "provider_error"
    INTERNAL_ERROR = "internal_error"


class CancellationReason(StrEnum):
    USER_ABORT = "user_abort"
    NEW_SPEECH_TASK = "new_speech_task"
    CLIENT_SHUTDOWN = "client_shutdown"
    INPUT_CANCELLED = "input_cancelled"
    SUPERSEDED = "superseded"


class RevisionStability(StrEnum):
    APPEND_ONLY = "append_only"
    REVISABLE = "revisable"


@dataclass(frozen=True, slots=True)
class TranscriptionRevision:
    text: str
    stability: RevisionStability
    emitted_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        text = str(self.text).strip()
        if not text:
            raise ValueError("Transcription revision text cannot be empty")
        object.__setattr__(self, "text", text)


RevisionSink = Callable[[TranscriptionRevision], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class TranscriptionTiming:
    started_at: float
    submitted_at: float | None
    completed_at: float

    @classmethod
    def from_wall_clock(
        cls, started_at: float, submitted_at: float | None, completed_at: float
    ) -> TranscriptionTiming:
        """Keep a terminal result usable after a local system clock correction.

        Preserve completion and discard an out-of-order submission. Local
        durations come from the task's monotonic readings, never these repairs.
        """
        start = min(started_at, completed_at)
        if submitted_at is not None and not start <= submitted_at <= completed_at:
            submitted_at = None
        return cls(start, submitted_at, completed_at)

    def __post_init__(self) -> None:
        if self.started_at > self.completed_at:
            raise ValueError("Transcription timing starts after completion")
        if self.submitted_at is not None and not (
            self.started_at <= self.submitted_at <= self.completed_at
        ):
            raise ValueError("Transcription submit time is outside the request")


@dataclass(frozen=True, slots=True)
class TranscriptionFailure:
    event_id: str
    category: FailureCategory
    code: FailureCode
    safe_message: str
    retryable: bool
    http_status: int | None = None
    provider_code: str | None = None
    log_id: str | None = None

    @classmethod
    def create(
        cls,
        category: FailureCategory,
        code: FailureCode,
        safe_message: str,
        *,
        retryable: bool,
        http_status: int | None = None,
        provider_code: str | None = None,
        log_id: str | None = None,
    ) -> TranscriptionFailure:
        return cls(
            event_id=uuid.uuid4().hex,
            category=category,
            code=code,
            safe_message=str(safe_message).strip() or "转录处理失败",
            retryable=bool(retryable),
            http_status=http_status,
            provider_code=_bounded_optional_scalar(provider_code),
            log_id=_bounded_optional_scalar(log_id),
        )


def _bounded_optional_scalar(value: object, limit: int = 256) -> str | None:
    if value is None:
        return None
    normalized = str(value).replace("\r", " ").replace("\n", " ").strip()
    if not normalized:
        return None
    return normalized[:limit]


@dataclass(frozen=True, order=True)
class ModelRef:
    provider_id: str
    model_id: str

    @property
    def key(self) -> str:
        return f"{self.provider_id}/{self.model_id}"

    @classmethod
    def parse(cls, value: str) -> ModelRef:
        provider_id, separator, model_id = str(value).partition("/")
        if not separator or not provider_id.strip() or not model_id.strip():
            raise ValueError(f"Invalid model reference: {value!r}")
        return cls(provider_id.strip(), model_id.strip())


@dataclass(frozen=True)
class ModeConfig:
    settings: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelConfig:
    id: str
    name: str
    upstream_model: str
    settings: Mapping[str, Any]
    modes: Mapping[InputMode, ModeConfig]
    incremental_output: bool = False
    default_mode: InputMode = InputMode.FILE_UPLOAD

    @property
    def input_modes(self) -> frozenset[InputMode]:
        return frozenset(self.modes)


@dataclass
class ProviderConfig:
    """A provider connection and the models available through it."""

    id: str
    name: str
    type: str
    description: str
    settings: dict[str, Any]
    models: dict[str, ModelConfig]
    enabled: bool = False
    hidden: bool = False
    schema_version: int = 2
    legacy: bool = False


@dataclass(frozen=True)
class ResolvedModel:
    ref: ModelRef
    provider_name: str
    adapter_type: str
    model_name: str
    upstream_model: str
    input_mode: InputMode
    input_modes: frozenset[InputMode]
    incremental_output: bool
    settings: Mapping[str, Any]
    final_redecode: bool | None = None

    @classmethod
    def create(
        cls,
        provider: ProviderConfig,
        model: ModelConfig,
        input_mode: InputMode,
    ) -> ResolvedModel:
        if input_mode not in model.modes:
            raise ValueError(
                f"Model {provider.id}/{model.id} does not support {input_mode.value}"
            )
        settings = dict(provider.settings)
        settings.update(model.settings)
        settings.update(model.modes[input_mode].settings)
        settings["model"] = settings.get("model") or model.upstream_model
        return cls(
            ref=ModelRef(provider.id, model.id),
            provider_name=provider.name,
            adapter_type=provider.type,
            model_name=model.name,
            upstream_model=str(settings["model"]),
            input_mode=input_mode,
            input_modes=model.input_modes,
            incremental_output=model.incremental_output,
            settings=MappingProxyType(settings),
        )


@dataclass(frozen=True)
class TranscriptionRequest:
    payload_buf: io.BytesIO
    payload_mime: str
    task_id: str
    time_start: float
    record_stop: float
    max_retries: int
    base_delay: float
    model: ResolvedModel
    context: RecognitionContext = field(default_factory=RecognitionContext)
    options: RecognitionOptions = field(default_factory=RecognitionOptions)
    revision_sink: RevisionSink | None = None
    execution_plan: ExecutionPlan | None = None
    extensions: PreparedRequestExtensions = field(
        default_factory=PreparedRequestExtensions.empty
    )

    def with_prepared_extensions(
        self,
        plan: ExecutionPlan,
        extensions: PreparedRequestExtensions,
    ) -> TranscriptionRequest:
        return TranscriptionRequest(
            payload_buf=self.payload_buf,
            payload_mime=self.payload_mime,
            task_id=self.task_id,
            time_start=self.time_start,
            record_stop=self.record_stop,
            max_retries=self.max_retries,
            base_delay=self.base_delay,
            model=self.model,
            context=self.context,
            options=self.options,
            revision_sink=self.revision_sink,
            execution_plan=plan,
            extensions=extensions,
        )


@dataclass(frozen=True)
class StreamingTranscriptionRequest:
    task_id: str
    time_start: float
    model: ResolvedModel
    context: RecognitionContext = field(default_factory=RecognitionContext)
    options: RecognitionOptions = field(default_factory=RecognitionOptions)
    revision_sink: RevisionSink | None = None
    execution_plan: ExecutionPlan | None = None
    extensions: PreparedRequestExtensions = field(
        default_factory=PreparedRequestExtensions.empty
    )

    def with_prepared_extensions(
        self,
        plan: ExecutionPlan,
        extensions: PreparedRequestExtensions,
    ) -> StreamingTranscriptionRequest:
        return StreamingTranscriptionRequest(
            task_id=self.task_id,
            time_start=self.time_start,
            model=self.model,
            context=self.context,
            options=self.options,
            revision_sink=self.revision_sink,
            execution_plan=plan,
            extensions=extensions,
        )


class _FailureResultFactory:
    """Expose ``failure(...)`` on the type and failure details on an instance."""

    @overload
    def __get__(
        self, instance: None, owner: type[TranscriptionResult]
    ) -> Callable[..., TranscriptionResult]: ...

    @overload
    def __get__(
        self, instance: TranscriptionResult, owner: type[TranscriptionResult]
    ) -> TranscriptionFailure | None: ...

    def __get__(self, instance, owner):
        if instance is not None:
            return instance._failure

        def create(
            failure: TranscriptionFailure,
            timing: TranscriptionTiming,
            *,
            transport: Mapping[str, Any] | None = None,
        ) -> TranscriptionResult:
            return owner(
                TranscriptionOutcome.FAILURE,
                "",
                timing,
                _failure=failure,
                transport=transport or {},
            )

        return create


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    failure: ClassVar[_FailureResultFactory] = _FailureResultFactory()
    outcome: TranscriptionOutcome
    text: str
    timing: TranscriptionTiming
    _failure: TranscriptionFailure | None = None
    cancellation: CancellationReason | None = None
    transport: Mapping[str, Any] = field(default_factory=dict)
    model: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        text = str(self.text).strip()
        object.__setattr__(self, "text", text)
        object.__setattr__(self, "transport", MappingProxyType(dict(self.transport)))
        object.__setattr__(self, "model", MappingProxyType(dict(self.model)))
        if self.outcome is TranscriptionOutcome.SUCCESS:
            if not text or self.failure is not None or self.cancellation is not None:
                raise ValueError(
                    "Successful transcription requires only non-empty text"
                )
        elif self.outcome is TranscriptionOutcome.EMPTY:
            if text or self.failure is not None or self.cancellation is not None:
                raise ValueError("Empty transcription cannot carry text or failure")
        elif self.outcome is TranscriptionOutcome.FAILURE:
            if text or self.failure is None or self.cancellation is not None:
                raise ValueError("Failed transcription requires only failure details")
        elif self.outcome is TranscriptionOutcome.CANCELLED:
            if text or self.failure is not None or self.cancellation is None:
                raise ValueError("Cancelled transcription requires only a reason")

    @classmethod
    def success(
        cls,
        text: str,
        timing: TranscriptionTiming,
        *,
        transport: Mapping[str, Any] | None = None,
    ) -> TranscriptionResult:
        normalized = str(text).strip()
        if not normalized:
            return cls.empty(timing, transport=transport)
        return cls(
            TranscriptionOutcome.SUCCESS,
            normalized,
            timing,
            transport=transport or {},
        )

    @classmethod
    def empty(
        cls,
        timing: TranscriptionTiming,
        *,
        transport: Mapping[str, Any] | None = None,
    ) -> TranscriptionResult:
        return cls(
            TranscriptionOutcome.EMPTY,
            "",
            timing,
            transport=transport or {},
        )

    @classmethod
    def cancelled(
        cls,
        reason: CancellationReason,
        timing: TranscriptionTiming,
        *,
        transport: Mapping[str, Any] | None = None,
    ) -> TranscriptionResult:
        return cls(
            TranscriptionOutcome.CANCELLED,
            "",
            timing,
            cancellation=reason,
            transport=transport or {},
        )

    def with_model_metadata(
        self, model: ResolvedModel, *, fell_back: bool = False
    ) -> TranscriptionResult:
        metadata = dict(self.model)
        metadata.update(
            {
                "provider_id": model.ref.provider_id,
                "model_id": model.ref.model_id,
                "upstream_model": model.upstream_model,
                "requested_input_mode": model.input_mode.value,
                "completed_input_mode": model.input_mode.value,
                "fell_back": fell_back,
                "fallback_attempted": fell_back,
            }
        )
        return TranscriptionResult(
            self.outcome,
            self.text,
            self.timing,
            _failure=self.failure,
            cancellation=self.cancellation,
            transport=self.transport,
            model=metadata,
        )
