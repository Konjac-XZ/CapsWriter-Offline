from __future__ import annotations

import base64
from abc import ABC, abstractmethod
from typing import Any, Type

from src.provider.domain import (
    InputMode,
    ResolvedModel,
    RevisionSink,
    StreamingTranscriptionRequest,
    TranscriptionRequest,
    TranscriptionResult,
)
from src.transcribe.backend_profiles import get_backend_profile
from src.transcribe.contracts import (
    ExecutionPlan,
    PreparedRequestExtensions,
    RecognitionContext,
    RecognitionOptions,
    RouteDeterminism,
    SupportStatus,
    TranscriptionCapabilities,
)
from src.transcribe.context_builder import (
    build_recognition_context,
    build_recognition_options,
)
from src.transcribe.context_capture import AsrContextCapturePolicy
from src.provider.provider_settings import (
    get_bool as ps_get_bool,
    get_str as ps_get_str,
    use_resolved_model,
)
from src.transcribe.streaming import (
    BoundStreamingTranscriptionSession,
    StreamingTranscriptionSession,
)
from src.transcribe.request_dump import (
    dump_streaming_session_request,
    dump_transcription_request,
    should_dump_request_json,
)
from src.transcribe.openai.model_names import is_current_transcription_model
from src.infra.transport_warmup import TransportWarmupResult


class TranscriptionProvider(ABC):
    """Abstract interface for a transcription provider."""

    @abstractmethod
    def name(self) -> str:
        """Human-friendly provider name."""

    def supports_streaming_input(self) -> bool:
        return False

    async def warm_transport(self, model: ResolvedModel) -> TransportWarmupResult:
        """Warm a reusable transport without sending audio or credentials."""
        del model
        return TransportWarmupResult.unsupported()

    def prepare_runtime(self, model: ResolvedModel) -> None:
        """Perform local-only imports and client construction."""
        del model

    async def close_runtime(self) -> None:
        return None

    def create_streaming_session(
        self,
        task_id: str,
        time_start: float,
    ) -> StreamingTranscriptionSession:
        raise NotImplementedError(f"{self.name()} does not support streaming input")

    def supported_input_modes(self) -> frozenset[InputMode]:
        modes = {InputMode.FILE_UPLOAD}
        if (
            type(self).create_streaming_session
            is not TranscriptionProvider.create_streaming_session
        ):
            modes.add(InputMode.LIVE_AUDIO)
        return frozenset(modes)

    def context_capture_policy(
        self, model: ResolvedModel
    ) -> AsrContextCapturePolicy | None:
        """Describe whether shared ASR context should be captured for this model."""
        del model
        return None

    def resolve_execution_plan(self, model: ResolvedModel) -> ExecutionPlan:
        """Resolve the concrete backend profile for one immutable model."""
        return ExecutionPlan.single(
            adapter_type=self.name(),
            endpoint=model.input_mode.value,
            provider_slug=self.name(),
            profile_id=self.name(),
        )

    def capabilities(
        self,
        model: ResolvedModel,
        plan: ExecutionPlan | None = None,
    ) -> TranscriptionCapabilities:
        """Describe semantic controls supported by the resolved execution."""
        resolved_plan = plan or self.resolve_execution_plan(model)
        if len(resolved_plan.targets) != 1:
            # Routers must aggregate target-specific capabilities explicitly;
            # treating a union as guaranteed would overstate support.
            return TranscriptionCapabilities.none()
        target = resolved_plan.targets[0]
        return get_backend_profile(target.profile_id).capabilities(target, model)

    def prepare_request_extensions(
        self,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
        plan: ExecutionPlan | None = None,
    ) -> PreparedRequestExtensions:
        """Project provider-neutral semantics into backend-specific fields."""
        resolved_plan = plan or self.resolve_execution_plan(model)
        projections = tuple(
            get_backend_profile(target.profile_id).project(
                target,
                model,
                context,
                options,
            )
            for target in resolved_plan.targets
        )
        has_encoded = any(projection.report.encoded for projection in projections)
        has_unsupported = any(
            projection.report.unsupported for projection in projections
        )
        has_conditional = any(
            projection.report.conditional for projection in projections
        )
        if resolved_plan.unknown_target_possible:
            guarantee = SupportStatus.UNKNOWN
        elif resolved_plan.determinism is not RouteDeterminism.PINNED:
            guarantee = (
                SupportStatus.CONDITIONAL if has_encoded else SupportStatus.UNSUPPORTED
            )
        elif has_unsupported:
            guarantee = (
                SupportStatus.CONDITIONAL if has_encoded else SupportStatus.UNSUPPORTED
            )
        elif has_conditional:
            guarantee = SupportStatus.CONDITIONAL
        else:
            guarantee = SupportStatus.GUARANTEED
        return PreparedRequestExtensions(
            backend_projections=projections,
            guarantee=guarantee,
        )

    def build_request_dump_body(self, request: TranscriptionRequest) -> Any | None:
        """Return a transport-specific JSON body, or use the shared logical body."""
        return None

    async def transcribe_request(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        if canonical_provider_type(request.model.adapter_type) != self.name():
            raise ValueError(
                f"Resolved model requires adapter {request.model.adapter_type!r}, "
                f"not {self.name()!r}"
            )
        if InputMode.FILE_UPLOAD not in request.model.input_modes:
            raise ValueError(
                f"Model {request.model.ref.key} does not support file upload"
            )
        plan = self.resolve_execution_plan(request.model)
        extensions = self.prepare_request_extensions(
            request.model,
            request.context,
            request.options,
            plan,
        )
        prepared_request = request.with_prepared_extensions(plan, extensions)
        with use_resolved_model(request.model):
            if should_dump_request_json():
                dump_transcription_request(
                    prepared_request,
                    self.build_request_dump_body(prepared_request),
                )
            result = await self._transcribe_prepared(prepared_request)
        if not isinstance(result, TranscriptionResult):
            raise TypeError(
                f"Provider {self.name()} returned {type(result).__name__}; "
                "TranscriptionResult is required"
            )
        return result.with_model_metadata(request.model)

    @abstractmethod
    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        """Execute one fully prepared file-upload request."""

    def create_bound_streaming_session(
        self,
        model: ResolvedModel,
        task_id: str,
        time_start: float,
        *,
        context: RecognitionContext | None = None,
        options: RecognitionOptions | None = None,
        revision_sink: RevisionSink | None = None,
    ) -> StreamingTranscriptionSession:
        if model.input_mode is not InputMode.LIVE_AUDIO:
            raise ValueError(f"Model {model.ref.key} is not in live-audio mode")
        if InputMode.LIVE_AUDIO not in self.supported_input_modes():
            raise ValueError(f"Adapter {self.name()} does not support live audio")
        request = StreamingTranscriptionRequest(
            task_id=task_id,
            time_start=time_start,
            model=model,
            context=context or build_recognition_context(model),
            options=options or build_recognition_options(model),
            revision_sink=revision_sink,
        )
        plan = self.resolve_execution_plan(model)
        extensions = self.prepare_request_extensions(
            model,
            request.context,
            request.options,
            plan,
        )
        prepared_request = request.with_prepared_extensions(plan, extensions)
        with use_resolved_model(model):
            if should_dump_request_json():
                dump_streaming_session_request(model, task_id)
            session = self.create_prepared_streaming_session(prepared_request)
        return BoundStreamingTranscriptionSession(session, model)

    def create_prepared_streaming_session(
        self,
        request: StreamingTranscriptionRequest,
    ) -> StreamingTranscriptionSession:
        raise NotImplementedError(
            f"{self.name()} does not implement the typed streaming request API"
        )


class OpenAIProvider(TranscriptionProvider):
    def name(self) -> str:
        return "openai"

    def create_streaming_session(
        self,
        task_id: str,
        time_start: float,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.openai.openai_transcribe_ws import (
            OpenAIStreamingSession,
        )

        return OpenAIStreamingSession(task_id, time_start)

    def create_prepared_streaming_session(
        self,
        request: StreamingTranscriptionRequest,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.openai.openai_transcribe_ws import (
            create_prepared_streaming_session,
        )

        return create_prepared_streaming_session(request)

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        from src.transcribe.openai.openai_transcribe_http import (
            build_transcriptions_url,
            get_api_base,
            get_model as _get_model,
            get_prompt as _get_prompt,
            get_language as _get_language,
            get_temperature as _get_temperature,
            is_incremental_results_enabled as _get_incremental_results_flag,
            transcribe_with_retries as _openai_transcribe_with_retries,
        )

        api_base = get_api_base()
        url = build_transcriptions_url(api_base)
        model = _get_model()
        # Build base form fields; allow providers to omit response_format if upstream adds it automatically
        data_form_base: dict[str, Any] = {"model": model}
        if not is_current_transcription_model(model):
            data_form_base.update(
                {
                    "prompt": _get_prompt(),
                    "language": _get_language(),
                }
            )
        # Only include response_format if not explicitly omitted by provider configuration
        if not ps_get_bool("openai_omit_response_format", default=False):
            data_form_base["response_format"] = (
                ps_get_str(
                    "response_format", env="OPENAI_TRANSCRIBE_FORMAT", default="text"
                )
                or "text"
            )
        _temp = _get_temperature()
        if _temp is not None:
            data_form_base["temperature"] = _temp
        enable_incremental_results = _get_incremental_results_flag()

        return await _openai_transcribe_with_retries(
            request.payload_buf,
            request.payload_mime,
            data_form_base,
            url,
            enable_incremental_results,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            request.extensions,
            request.revision_sink,
        )


class OAIProProvider(TranscriptionProvider):
    def name(self) -> str:
        return "oaipro"

    def create_streaming_session(
        self,
        task_id: str,
        time_start: float,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.oaipro.transport import OAIProStreamingSession

        return OAIProStreamingSession(task_id, time_start)

    def create_prepared_streaming_session(
        self,
        request: StreamingTranscriptionRequest,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.oaipro.transport import OAIProStreamingSession

        return OAIProStreamingSession.from_request(request)

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        from src.transcribe.oaipro.transport import transcribe_file

        return await transcribe_file(request)


class CloudflareAIGatewayProvider(OpenAIProvider):
    """Cloudflare's provider-native OpenAI gateway surface."""

    def name(self) -> str:
        return "cloudflare-ai-gateway"

    def resolve_execution_plan(self, model: ResolvedModel) -> ExecutionPlan:
        return ExecutionPlan.single(
            adapter_type=self.name(),
            endpoint=model.input_mode.value,
            provider_slug="openai",
            profile_id="openai",
        )


class VercelAIGatewayProvider(TranscriptionProvider):
    """Vercel AI SDK v4 transcription-model HTTP/WebSocket adapter."""

    def name(self) -> str:
        return "vercel-ai-gateway"

    def resolve_execution_plan(self, model: ResolvedModel) -> ExecutionPlan:
        return ExecutionPlan.single(
            adapter_type=self.name(),
            endpoint=model.input_mode.value,
            provider_slug="openai",
            profile_id="openai",
        )

    def create_streaming_session(
        self,
        task_id: str,
        time_start: float,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.vercel_ai_gateway import VercelAIStreamingSession

        return VercelAIStreamingSession(task_id, time_start)

    def create_prepared_streaming_session(
        self,
        request: StreamingTranscriptionRequest,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.vercel_ai_gateway import VercelAIStreamingSession

        return VercelAIStreamingSession.from_request(request)

    def build_request_dump_body(self, request: TranscriptionRequest) -> Any | None:
        from src.transcribe.vercel_ai_gateway.vercel_transcribe import (
            build_request_dump_body,
        )

        return build_request_dump_body(request)

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        from src.transcribe.vercel_ai_gateway import transcribe_with_retries

        return await transcribe_with_retries(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            request.extensions,
        )


class ReplicateProvider(TranscriptionProvider):
    def name(self) -> str:
        return "replicate"

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        from src.transcribe.replicate.replicate_transcribe_http import (
            transcribe_with_retries as rep_transcribe,
        )
        from src.transcribe.openai.openai_transcribe_http import (
            is_incremental_results_enabled as _get_incremental_results_flag,
        )

        enable_incremental_results = _get_incremental_results_flag()
        language = (
            ps_get_str("language", env="OPENAI_TRANSCRIBE_LANGUAGE", default="zh")
            or "zh"
        )
        prompt = ps_get_str("prompt", env="TRANSCRIBE_PROMPT", default="") or ""
        # Parse numeric temperature
        temp = ps_get_str("temperature", env="TRANSCRIBE_TEMPERATURE", default=None)
        try:
            temperature = (
                float(temp) if temp is not None and str(temp).strip() != "" else None
            )
        except Exception:
            temperature = None

        return await rep_transcribe(
            request.payload_buf,
            request.payload_mime,
            language,
            enable_incremental_results,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            prompt,
            temperature,
            request.extensions,
            request.revision_sink,
        )


class ElevenLabsProvider(TranscriptionProvider):
    def name(self) -> str:
        return "elevenlabs"

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        from src.transcribe.elevenlabs.elevenlabs_transcribe_http import (
            transcribe_with_retries as elevenlabs_transcribe,
        )

        return await elevenlabs_transcribe(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            request.extensions,
        )


class QwenAudioLegacyProvider(TranscriptionProvider):
    def name(self) -> str:
        return "qwen-audio-legacy"

    def supports_streaming_input(self) -> bool:
        from src.transcribe.qwen_audio_legacy.settings import should_use_realtime

        return should_use_realtime()

    def create_streaming_session(
        self,
        task_id: str,
        time_start: float,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.qwen_audio_legacy.qwen_audio_legacy_transcribe_sdk import (
            QwenAudioLegacyRealtimeSession,
        )

        return QwenAudioLegacyRealtimeSession(task_id, time_start)

    def create_prepared_streaming_session(
        self,
        request: StreamingTranscriptionRequest,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.qwen_audio_legacy.qwen_audio_legacy_transcribe_sdk import (
            QwenAudioLegacyRealtimeSession,
        )

        return QwenAudioLegacyRealtimeSession.from_request(request)

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        from src.transcribe.qwen_audio_legacy.qwen_audio_legacy_transcribe_http import (
            transcribe_with_retries as qwen_audio_legacy_transcribe,
        )
        from src.transcribe.qwen_audio_legacy import projection_payload

        return await qwen_audio_legacy_transcribe(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            projection=projection_payload(request.extensions),
        )


class QwenAudioProvider(TranscriptionProvider):
    """Qwen Audio 3.x SDK streaming and HTTP transcription provider."""

    def name(self) -> str:
        return "qwen-audio"

    def context_capture_policy(
        self, model: ResolvedModel
    ) -> AsrContextCapturePolicy | None:
        from src.transcribe.qwen_audio.qwen_audio_transcribe_http import (
            get_asr_context_capture_timeout_seconds,
            get_asr_history_max_messages,
            should_use_asr_context,
            should_use_asr_history,
            should_use_asr_textbox,
        )

        with use_resolved_model(model):
            if not should_use_asr_context():
                return None
            return AsrContextCapturePolicy(
                timeout_seconds=get_asr_context_capture_timeout_seconds(),
                history_enabled=should_use_asr_history(),
                history_max_messages=get_asr_history_max_messages(),
                textbox_enabled=should_use_asr_textbox(),
            )

    def supports_streaming_input(self) -> bool:
        from src.transcribe.qwen_audio.qwen_audio_transcribe_sdk import (
            should_use_realtime,
        )

        return should_use_realtime()

    def create_streaming_session(
        self,
        task_id: str,
        time_start: float,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.qwen_audio.qwen_audio_transcribe_sdk import (
            QwenAudioStreamingSession,
        )

        return QwenAudioStreamingSession(task_id, time_start)

    def create_prepared_streaming_session(
        self,
        request: StreamingTranscriptionRequest,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.qwen_audio.qwen_audio_transcribe_sdk import (
            QwenAudioStreamingSession,
        )

        return QwenAudioStreamingSession.from_request(request)

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        from src.transcribe.qwen_audio.qwen_audio_transcribe_http import (
            transcribe_with_retries,
        )
        from src.transcribe.qwen_audio import projection_payload

        return await transcribe_with_retries(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            None,
            projection=projection_payload(request.extensions),
        )


class SonioxProvider(TranscriptionProvider):
    def name(self) -> str:
        return "soniox"

    def resolve_execution_plan(self, model: ResolvedModel) -> ExecutionPlan:
        profile_id = (
            "soniox.realtime"
            if model.input_mode is InputMode.LIVE_AUDIO
            else "soniox.async"
        )
        return ExecutionPlan.single(
            adapter_type=self.name(),
            endpoint=model.input_mode.value,
            provider_slug=self.name(),
            profile_id=profile_id,
        )

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        from src.transcribe.soniox.soniox_transcribe_http import (
            transcribe_with_retries as soniox_transcribe,
        )

        return await soniox_transcribe(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            request.extensions,
        )


class GeminiProvider(TranscriptionProvider):
    def name(self) -> str:
        return "gemini"

    @staticmethod
    def _api_surface(model: ResolvedModel) -> str:
        surface = str(model.settings.get("api_surface", "generate_content")).strip()
        if surface not in {"generate_content", "interactions"}:
            raise ValueError(f"Unsupported Gemini API surface: {surface!r}")
        return surface

    def resolve_execution_plan(self, model: ResolvedModel) -> ExecutionPlan:
        if self._api_surface(model) == "interactions":
            return ExecutionPlan.single(
                adapter_type=self.name(),
                endpoint=model.input_mode.value,
                provider_slug=self.name(),
                profile_id="gemini_transcribe",
            )
        return super().resolve_execution_plan(model)

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        projections = request.extensions.backend_projections
        projection = projections[0] if len(projections) == 1 else None
        if self._api_surface(request.model) == "interactions":
            from src.transcribe.gemini.gemini_interactions_http import (
                transcribe_with_retries as interactions_transcribe,
            )

            if projection is None:
                raise ValueError("Gemini transcription projection is missing")
            return await interactions_transcribe(
                request.payload_buf,
                request.payload_mime,
                request.time_start,
                request.max_retries,
                request.base_delay,
                request.model.upstream_model,
                projection,
            )
        from src.transcribe.gemini.gemini_transcribe_http import (
            transcribe_with_retries as gemini_transcribe,
        )

        return await gemini_transcribe(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            projection,
        )


class OpenRouterProvider(TranscriptionProvider):
    def name(self) -> str:
        return "openrouter"

    def resolve_execution_plan(self, model: ResolvedModel) -> ExecutionPlan:
        from src.transcribe.provider_profiles.openrouter import (
            resolve_openrouter_execution_plan,
        )

        return resolve_openrouter_execution_plan(
            model.settings,
            endpoint=model.input_mode.value,
        )

    def build_request_dump_body(self, request: TranscriptionRequest) -> dict[str, Any]:
        from src.transcribe.openrouter.openrouter_transcribe_http import (
            build_request_body,
        )

        position = request.payload_buf.tell()
        try:
            request.payload_buf.seek(0)
            audio_b64 = base64.b64encode(request.payload_buf.read()).decode("ascii")
        finally:
            request.payload_buf.seek(position)
        return build_request_body(
            request.payload_mime,
            audio_b64,
            model=request.model.upstream_model,
            backend_projections=request.extensions.backend_projections,
            common_fields=request.extensions.common_fields,
            provider_routing=request.model.settings,
        )

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        from src.transcribe.openrouter.openrouter_transcribe_http import (
            transcribe_with_retries as openrouter_transcribe,
        )

        return await openrouter_transcribe(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            model=request.model.upstream_model,
            backend_projections=request.extensions.backend_projections,
            common_fields=request.extensions.common_fields,
            provider_routing=request.model.settings,
        )


class XiaomiProvider(TranscriptionProvider):
    def name(self) -> str:
        return "xiaomi"

    def prepare_runtime(self, model: ResolvedModel) -> None:
        from src.transcribe.xiaomi.xiaomi_transcribe_http import get_http_client

        with use_resolved_model(model):
            get_http_client()

    async def close_runtime(self) -> None:
        from src.transcribe.xiaomi.xiaomi_transcribe_http import close_http_client

        await close_http_client()

    async def warm_transport(self, model: ResolvedModel) -> TransportWarmupResult:
        from src.infra.transport_warmup import warm_http_transport
        from src.transcribe.xiaomi.xiaomi_transcribe_http import (
            get_base_url,
            get_http_client,
        )

        with use_resolved_model(model):
            return await warm_http_transport(get_http_client(), get_base_url())

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        from src.transcribe.xiaomi.xiaomi_transcribe_http import (
            transcribe_with_retries as xiaomi_transcribe,
        )

        return await xiaomi_transcribe(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            revision_sink=request.revision_sink,
        )


class ByteDanceProvider(TranscriptionProvider):
    def name(self) -> str:
        return "bytedance"

    def supports_streaming_input(self) -> bool:
        from src.transcribe.bytedance.bytedance_transcribe_ws import (
            should_use_realtime,
        )

        return should_use_realtime()

    def create_streaming_session(
        self,
        task_id: str,
        time_start: float,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.bytedance.bytedance_transcribe_ws import (
            ByteDanceStreamingSession,
        )

        return ByteDanceStreamingSession(task_id, time_start)

    def create_prepared_streaming_session(
        self,
        request: StreamingTranscriptionRequest,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.bytedance.bytedance_transcribe_ws import (
            create_prepared_streaming_session,
        )

        return create_prepared_streaming_session(request)

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        from src.transcribe.bytedance.bytedance_transcribe_http import (
            transcribe_prepared_request,
        )

        return await transcribe_prepared_request(request)


class TencentProvider(TranscriptionProvider):
    """Tencent Cloud realtime-only ASR provider."""

    def name(self) -> str:
        return "tencent"

    def supports_streaming_input(self) -> bool:
        return True

    def supported_input_modes(self) -> frozenset[InputMode]:
        return frozenset({InputMode.LIVE_AUDIO})

    def create_streaming_session(
        self,
        task_id: str,
        time_start: float,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.tencent.tencent_transcribe_ws import (
            TencentStreamingSession,
        )

        return TencentStreamingSession(task_id, time_start)

    def create_prepared_streaming_session(
        self,
        request: StreamingTranscriptionRequest,
    ) -> StreamingTranscriptionSession:
        from src.transcribe.tencent.tencent_transcribe_ws import (
            TencentStreamingSession,
        )

        return TencentStreamingSession.from_request(request)

    async def _transcribe_prepared(
        self, request: TranscriptionRequest
    ) -> TranscriptionResult:
        raise NotImplementedError(
            "Tencent Hy-ASR-3.0-preview supports live audio only; select live_audio mode"
        )


_PROVIDER_REGISTRY: dict[str, Type[TranscriptionProvider]] = {
    "openai": OpenAIProvider,
    "oaipro": OAIProProvider,
    "cloudflare-ai-gateway": CloudflareAIGatewayProvider,
    "vercel-ai-gateway": VercelAIGatewayProvider,
    "replicate": ReplicateProvider,
    "elevenlabs": ElevenLabsProvider,
    "qwen-audio-legacy": QwenAudioLegacyProvider,
    "qwen-audio": QwenAudioProvider,
    "soniox": SonioxProvider,
    "gemini": GeminiProvider,
    "openrouter": OpenRouterProvider,
    "xiaomi": XiaomiProvider,
    "bytedance": ByteDanceProvider,
    "tencent": TencentProvider,
}

_PROVIDER_ALIASES = {
    "oai": "openai",
    "oai-pro": "oaipro",
    "cloudflare": "cloudflare-ai-gateway",
    "cloudflare-ai": "cloudflare-ai-gateway",
    "vercel": "vercel-ai-gateway",
    "vercel-ai": "vercel-ai-gateway",
    "eleven-labs": "elevenlabs",
    "xi": "elevenlabs",
    "dashscope": "qwen-audio-legacy",
    "alibabacloud": "qwen-audio-legacy",
    "qwen_audio_3": "qwen-audio",
    "qwen-audio-3": "qwen-audio",
    "qwen_audio": "qwen-audio",
    "alibaba_qwen_audio_3": "qwen-audio",
    "soniox-rest": "soniox",
    "soniox_http": "soniox",
    "google-gemini": "gemini",
    "google": "gemini",
    "open-router": "openrouter",
    "mimo": "xiaomi",
    "xiaomi-mimo": "xiaomi",
    "doubao": "bytedance",
    "volcengine": "bytedance",
    "volc": "bytedance",
    "tencent-cloud": "tencent",
    "hunyuan-asr": "tencent",
}


def canonical_provider_type(kind: str) -> str:
    normalized = str(kind or "").strip().lower()
    return _PROVIDER_ALIASES.get(normalized, normalized)


def make_provider(kind: str) -> TranscriptionProvider:
    canonical = canonical_provider_type(kind)
    provider_class = _PROVIDER_REGISTRY.get(canonical)
    if provider_class is None:
        raise ValueError(f"Unknown transcription provider adapter: {kind!r}")
    return provider_class()


def context_capture_policy_for_model(
    model: ResolvedModel,
) -> AsrContextCapturePolicy | None:
    return make_provider(model.adapter_type).context_capture_policy(model)
