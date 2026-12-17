import io
import logging
import time

import httpx

from src.infra.runtime_logging import bind_diagnostic_context, log_exception
from src.provider.domain import (
    InputMode,
    ModelRef,
    ResolvedModel,
    RevisionSink,
    TranscriptionRequest,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.provider.provider_config import provider_manager
from src.transcribe.context_builder import (
    build_recognition_context,
    build_recognition_options,
)
from src.transcribe.contracts import RecognitionContext, RecognitionOptions
from src.transcribe.failures import transport_failure
from src.transcribe.providers import TranscriptionProvider, make_provider
from src.transcribe.retry import attempt_limit

_LOGGER = logging.getLogger("capswriter.transcribe.api")

_PREPARED_RUNTIME_KEY: tuple[ModelRef, str, InputMode] | None = None
_PREPARED_PROVIDER: TranscriptionProvider | None = None


def _runtime_key(model: ResolvedModel) -> tuple[ModelRef, str, InputMode]:
    # A catalog reload can keep the public model name but change its adapter.
    return model.ref, model.adapter_type, model.input_mode


def prepare_provider_runtime(
    model: ResolvedModel | None = None,
) -> TranscriptionProvider:
    """Prepare the active adapter locally without performing network I/O."""
    global _PREPARED_PROVIDER, _PREPARED_RUNTIME_KEY
    if model is None:
        model = provider_manager.resolve_model()
    if model is None:
        raise RuntimeError("Transcription provider catalog has no active model")
    key = _runtime_key(model)
    if _PREPARED_PROVIDER is not None and _PREPARED_RUNTIME_KEY == key:
        return _PREPARED_PROVIDER
    provider = make_provider(model.adapter_type)
    provider.prepare_runtime(model)
    _PREPARED_PROVIDER = provider
    _PREPARED_RUNTIME_KEY = key
    return provider


async def close_provider_runtime() -> None:
    global _PREPARED_PROVIDER, _PREPARED_RUNTIME_KEY
    provider = _PREPARED_PROVIDER
    _PREPARED_PROVIDER = None
    _PREPARED_RUNTIME_KEY = None
    if provider is not None:
        await provider.close_runtime()


async def transcribe_audio(
    payload_buf,
    payload_mime: str,
    task_id: str,
    time_start: float,
    record_stop: float,
    max_retries: int,
    base_delay: float,
    context: RecognitionContext | None = None,
    options: RecognitionOptions | None = None,
    resolved_model: ResolvedModel | None = None,
    revision_sink: RevisionSink | None = None,
) -> TranscriptionResult:
    """Provider-agnostic transcription entry point.

    Success, confirmed empty, failure, and cancellation are mutually exclusive.
    """
    # Normalize payload buffer: accept bytes/bytearray/memoryview or file-like with read/seek
    if isinstance(payload_buf, (bytes, bytearray, memoryview)):
        payload_buf = io.BytesIO(bytes(payload_buf))

    model = resolved_model
    if model is None:
        model = provider_manager.resolve_model()
    provider = prepare_provider_runtime(model)
    resolved_context = context or build_recognition_context(model)
    resolved_options = options or build_recognition_options(model)
    request = TranscriptionRequest(
        payload_buf=payload_buf,
        payload_mime=payload_mime,
        task_id=task_id,
        time_start=time_start,
        record_stop=record_stop,
        max_retries=attempt_limit(max_retries),
        base_delay=base_delay,
        model=model,
        context=resolved_context,
        options=resolved_options,
        revision_sink=revision_sink,
    )
    with bind_diagnostic_context(
        task_id=task_id,
        request_id=task_id,
        provider_id=model.ref.provider_id,
        model_id=model.ref.model_id,
    ):
        # The adapter owns retries. An escaped transport error still needs
        # a typed terminal event, never another round of uploads.
        submitted = time.time()
        try:
            return await provider.transcribe_request(request)
        except (
            httpx.TransportError,
            httpx.HTTPStatusError,
            TimeoutError,
            ConnectionError,
        ) as exc:
            completed = time.time()
            failure = transport_failure(exc)
            log_exception(
                _LOGGER,
                "WARNING",
                "transcription.transport_failed",
                "转录传输失败",
                exc,
                task_id=task_id,
                code=failure.code.value,
            )
            return TranscriptionResult.failure(
                failure,
                TranscriptionTiming.from_wall_clock(
                    time_start,
                    submitted,
                    completed,
                ),
            ).with_model_metadata(model)
