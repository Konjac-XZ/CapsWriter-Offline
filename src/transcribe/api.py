import io
import inspect
from typing import Any

from src.provider.domain import (
    InputMode,
    ModelRef,
    ResolvedModel,
    RevisionSink,
    TranscriptionRequest,
    TranscriptionResult,
)
from src.infra.runtime_logging import bind_diagnostic_context
from src.transcribe.contracts import RecognitionContext, RecognitionOptions
from src.transcribe.context_builder import (
    build_recognition_context,
    build_recognition_options,
)
from src.transcribe.openai.openai_transcribe_http import (
    is_incremental_results_enabled as _get_incremental_results_flag,
)
from src.transcribe.providers import make_provider
from src.transcribe.providers import TranscriptionProvider

# Import provider manager for dynamic configuration
try:
    from src.provider.provider_config import provider_manager

    PROVIDER_MANAGER_AVAILABLE = True
except ImportError:
    provider_manager: Any | None = None
    PROVIDER_MANAGER_AVAILABLE = False


def get_incremental_results_flag() -> bool:
    """Whether providers should request incremental transcript responses."""
    return _get_incremental_results_flag()


def get_stream_flag() -> bool:
    """Backward-compatible alias for incremental transcript responses."""
    return get_incremental_results_flag()


def initialize_providers() -> None:
    """Initialize provider configurations on startup."""
    if provider_manager is not None:
        provider_manager.load_providers()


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
        manager = provider_manager
        if manager is None:
            raise RuntimeError("Transcription provider catalog is unavailable")
        model = manager.resolve_model()
    if model is None:
        raise RuntimeError("Transcription provider catalog has no active model")
    key = _runtime_key(model)
    if _PREPARED_PROVIDER is not None and _PREPARED_RUNTIME_KEY == key:
        return _PREPARED_PROVIDER
    provider = make_provider(model.adapter_type)
    prepare = getattr(provider, "prepare_runtime", None)
    if callable(prepare):
        prepare(model)
    _PREPARED_PROVIDER = provider
    _PREPARED_RUNTIME_KEY = key
    return provider


async def close_provider_runtime() -> None:
    global _PREPARED_PROVIDER, _PREPARED_RUNTIME_KEY
    provider = _PREPARED_PROVIDER
    _PREPARED_PROVIDER = None
    _PREPARED_RUNTIME_KEY = None
    if provider is not None:
        close = getattr(provider, "close_runtime", None)
        if callable(close):
            result = close()
            if inspect.isawaitable(result):
                await result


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
        manager = provider_manager
        if manager is None:
            raise RuntimeError("Transcription provider catalog is unavailable")
        model = manager.resolve_model()
    provider = prepare_provider_runtime(model)
    resolved_context = context or build_recognition_context(model)
    resolved_options = options or build_recognition_options(model)
    request = TranscriptionRequest(
        payload_buf=payload_buf,
        payload_mime=payload_mime,
        task_id=task_id,
        time_start=time_start,
        record_stop=record_stop,
        max_retries=max_retries,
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
        return await provider.transcribe_request(request)
