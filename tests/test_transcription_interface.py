import asyncio
import io
from types import MappingProxyType

import pytest

from src.provider.domain import (
    InputMode,
    ModelRef,
    ResolvedModel,
    TranscriptionRequest,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.provider.provider_settings import get_str
from src.transcribe.backend_profiles import register_backend_profile
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    ExecutionPlan,
    FeatureSupport,
    HotwordHint,
    MappingKind,
    ProjectionReport,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TranscriptionCapabilities,
)
from src.transcribe.providers import TranscriptionProvider, make_provider


def _resolved(mode=InputMode.FILE_UPLOAD) -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef("alpha", "shared"),
        provider_name="Alpha",
        adapter_type="openai",
        model_name="Shared ASR",
        upstream_model="upstream-model",
        input_mode=mode,
        input_modes=frozenset({InputMode.FILE_UPLOAD, InputMode.LIVE_AUDIO}),
        incremental_output=False,
        settings=MappingProxyType({"model": "upstream-model", "marker": "bound"}),
    )


class _Adapter(TranscriptionProvider):
    def name(self) -> str:
        return "openai"

    async def _transcribe_prepared(self, request):
        assert get_str("marker") == "bound"
        return TranscriptionResult.success(
            "text",
            TranscriptionTiming(request.time_start, 1.0, 2.0),
            transport={"transport": "fake"},
        )


class _PromptProfile:
    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities:
        del target, model
        return TranscriptionCapabilities(
            hotwords=FeatureSupport(SupportStatus.GUARANTEED, MappingKind.NATIVE)
        )

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        del model, options
        values = [hint.text for hint in context.hotwords]
        return BackendProjection(
            target=target,
            payload={"hotwords": values},
            report=ProjectionReport(encoded=("hotwords",)),
        )


class _LossyPromptProfile(_PromptProfile):
    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        projection = super().project(target, model, context, options)
        return BackendProjection(
            target=target,
            payload=projection.payload,
            report=ProjectionReport(
                encoded=("hotwords",),
                conditional=("hotwords",),
            ),
        )


class _PreparedAdapter(_Adapter):
    received_request: TranscriptionRequest | None = None

    def resolve_execution_plan(self, model: ResolvedModel) -> ExecutionPlan:
        del model
        return ExecutionPlan.single(
            adapter_type=self.name(),
            endpoint="file_upload",
            provider_slug="prepared-test",
            profile_id="prepared-test",
        )

    async def _transcribe_prepared(self, request: TranscriptionRequest):
        self.received_request = request
        return TranscriptionResult.success(
            "text", TranscriptionTiming(request.time_start, 1.0, 2.0)
        )


def test_unified_request_binds_settings_and_normalizes_result_metadata():
    model = _resolved()
    request = TranscriptionRequest(
        payload_buf=io.BytesIO(b"audio"),
        payload_mime="audio/wav",
        task_id="task",
        time_start=0.0,
        record_stop=1.0,
        max_retries=1,
        base_delay=0.0,
        model=model,
    )

    result = asyncio.run(_Adapter().transcribe_request(request))

    assert result.text == "text"
    assert result.transport == {"transport": "fake"}
    assert result.model == {
        "provider_id": "alpha",
        "model_id": "shared",
        "upstream_model": "upstream-model",
        "fell_back": False,
        "fallback_attempted": False,
        "requested_input_mode": "file_upload",
        "completed_input_mode": "file_upload",
    }


def test_unknown_adapter_is_an_explicit_error():
    with pytest.raises(ValueError, match="Unknown transcription provider adapter"):
        make_provider("not-a-provider")


def test_request_is_projected_once_before_the_transport_receives_it():
    register_backend_profile("prepared-test", _PromptProfile())
    adapter = _PreparedAdapter()
    request = TranscriptionRequest(
        payload_buf=io.BytesIO(b"audio"),
        payload_mime="audio/wav",
        task_id="task",
        time_start=0.0,
        record_stop=1.0,
        max_retries=1,
        base_delay=0.0,
        model=_resolved(),
        context=RecognitionContext(hotwords=(HotwordHint("CapsWriter"),)),
    )

    asyncio.run(adapter.transcribe_request(request))

    prepared = adapter.received_request
    assert prepared is not None
    assert prepared.execution_plan is not None
    assert prepared.extensions.guarantee is SupportStatus.GUARANTEED
    assert dict(prepared.extensions.backend_projections[0].payload) == {
        "hotwords": ["CapsWriter"]
    }


def test_conditional_projection_never_becomes_a_guaranteed_request():
    register_backend_profile("lossy-prompt-test", _LossyPromptProfile())

    class LossyAdapter(_PreparedAdapter):
        def resolve_execution_plan(self, model: ResolvedModel) -> ExecutionPlan:
            del model
            return ExecutionPlan.single(
                adapter_type=self.name(),
                endpoint="file_upload",
                provider_slug="lossy-prompt-test",
                profile_id="lossy-prompt-test",
            )

    adapter = LossyAdapter()
    request = TranscriptionRequest(
        payload_buf=io.BytesIO(b"audio"),
        payload_mime="audio/wav",
        task_id="task",
        time_start=0.0,
        record_stop=1.0,
        max_retries=1,
        base_delay=0.0,
        model=_resolved(),
        context=RecognitionContext(hotwords=(HotwordHint("CapsWriter"),)),
    )

    asyncio.run(adapter.transcribe_request(request))

    assert adapter.received_request is not None
    assert adapter.received_request.extensions.guarantee is SupportStatus.CONDITIONAL
