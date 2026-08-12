from __future__ import annotations

import base64
import io
from abc import ABC, abstractmethod
from typing import Any, Dict, Mapping, Tuple, Type

from src.provider.domain import (
    InputMode,
    ResolvedModel,
    StreamingTranscriptionRequest,
    TranscriptionRequest,
    TranscriptionResult,
)
from src.transcribe.backend_profiles import get_backend_profile
from src.transcribe.contracts import (
    BackendProjection,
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


class TranscriptionProvider(ABC):
    """Abstract interface for a transcription provider."""

    @abstractmethod
    def name(self) -> str:
        """Human-friendly provider name."""

    @abstractmethod
    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        """Return (text, status_code, t_submit, t_complete, transport_meta)."""

    def supports_streaming_input(self) -> bool:
        return False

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
            raw = await self._transcribe_request_tuple(prepared_request)
        text, status, submitted, completed, metadata = raw
        return TranscriptionResult(
            text, status, submitted, completed, metadata
        ).with_model_metadata(request.model)

    async def _transcribe_request_tuple(
        self, request: TranscriptionRequest
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        return await self.transcribe(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
        )

    def create_bound_streaming_session(
        self,
        model: ResolvedModel,
        task_id: str,
        time_start: float,
        *,
        context: RecognitionContext | None = None,
        options: RecognitionOptions | None = None,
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
        """Compatibility bridge for sessions awaiting the typed request API."""
        return self.create_streaming_session(request.task_id, request.time_start)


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

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
        extensions: PreparedRequestExtensions | None = None,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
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

        (
            text_result,
            status_code,
            t_submit,
            t_complete,
            http2_flag,
        ) = await _openai_transcribe_with_retries(
            payload_buf,
            payload_mime,
            data_form_base,
            url,
            enable_incremental_results,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
            extensions,
        )
        return text_result, status_code, t_submit, t_complete, {"http2": http2_flag}

    async def _transcribe_request_tuple(
        self, request: TranscriptionRequest
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        return await self.transcribe(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            request.extensions,
        )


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

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
        extensions: PreparedRequestExtensions | None = None,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.vercel_ai_gateway import transcribe_with_retries

        return await transcribe_with_retries(
            payload_buf,
            payload_mime,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
            extensions,
        )

    async def _transcribe_request_tuple(
        self, request: TranscriptionRequest
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        return await self.transcribe(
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

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
        extensions: PreparedRequestExtensions | None = None,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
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

        text_result, status_code, t_submit, t_complete = await rep_transcribe(
            payload_buf,
            payload_mime,
            language,
            enable_incremental_results,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
            prompt,
            temperature,
            extensions,
        )
        return text_result, status_code, t_submit, t_complete, {"http2": False}

    async def _transcribe_request_tuple(
        self, request: TranscriptionRequest
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        return await self.transcribe(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            request.extensions,
        )


class ElevenLabsProvider(TranscriptionProvider):
    def name(self) -> str:
        return "elevenlabs"

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
        extensions: PreparedRequestExtensions | None = None,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.elevenlabs.elevenlabs_transcribe_http import (
            transcribe_with_retries as elevenlabs_transcribe,
        )

        (
            text_result,
            status_code,
            t_submit,
            t_complete,
            http2_flag,
        ) = await elevenlabs_transcribe(
            payload_buf,
            payload_mime,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
            extensions,
        )
        return text_result, status_code, t_submit, t_complete, {"http2": http2_flag}

    async def _transcribe_request_tuple(
        self, request: TranscriptionRequest
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        return await self.transcribe(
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

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
        projection: Mapping[str, Any] | None = None,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.qwen_audio_legacy.qwen_audio_legacy_transcribe_http import (
            transcribe_with_retries as qwen_audio_legacy_transcribe,
        )

        (
            text_result,
            status_code,
            t_submit,
            t_complete,
            transport_meta,
        ) = await qwen_audio_legacy_transcribe(
            payload_buf,
            payload_mime,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
            projection=projection,
        )
        return text_result, status_code, t_submit, t_complete, transport_meta

    async def _transcribe_request_tuple(
        self, request: TranscriptionRequest
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.qwen_audio_legacy import projection_payload

        return await self.transcribe(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            projection_payload(request.extensions),
        )


class QwenAudioProvider(TranscriptionProvider):
    """Qwen Audio 3.0 streaming SDK provider with HTTP fallback."""

    def name(self) -> str:
        return "qwen-audio"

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

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
        projection: Mapping[str, Any] | None = None,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.qwen_audio.qwen_audio_transcribe_http import (
            transcribe_with_retries,
        )

        return await transcribe_with_retries(
            payload_buf,
            payload_mime,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
            None,
            projection=projection,
        )

    async def _transcribe_request_tuple(
        self, request: TranscriptionRequest
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.qwen_audio import projection_payload

        return await self.transcribe(
            request.payload_buf,
            request.payload_mime,
            request.task_id,
            request.time_start,
            request.record_stop,
            request.max_retries,
            request.base_delay,
            projection_payload(request.extensions),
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

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
        extensions: PreparedRequestExtensions | None = None,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.soniox.soniox_transcribe_http import (
            transcribe_with_retries as soniox_transcribe,
        )

        (
            text_result,
            status_code,
            t_submit,
            t_complete,
            http2_flag,
        ) = await soniox_transcribe(
            payload_buf,
            payload_mime,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
            extensions,
        )
        return text_result, status_code, t_submit, t_complete, {"http2": http2_flag}

    async def _transcribe_request_tuple(
        self, request: TranscriptionRequest
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        return await self.transcribe(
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

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
        projection: BackendProjection | None = None,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.gemini.gemini_transcribe_http import (
            transcribe_with_retries as gemini_transcribe,
        )

        (
            text_result,
            status_code,
            t_submit,
            t_complete,
            http2_flag,
        ) = await gemini_transcribe(
            payload_buf,
            payload_mime,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
            projection,
        )
        return text_result, status_code, t_submit, t_complete, {"http2": http2_flag}

    async def _transcribe_request_tuple(
        self, request: TranscriptionRequest
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        projections = request.extensions.backend_projections
        projection = projections[0] if len(projections) == 1 else None
        return await self.transcribe(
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

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.openrouter.openrouter_transcribe_http import (
            transcribe_with_retries as openrouter_transcribe,
        )

        (
            text_result,
            status_code,
            t_submit,
            t_complete,
            http2_flag,
        ) = await openrouter_transcribe(
            payload_buf,
            payload_mime,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
        )
        return text_result, status_code, t_submit, t_complete, {"http2": http2_flag}

    async def _transcribe_request_tuple(
        self, request: TranscriptionRequest
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.openrouter.openrouter_transcribe_http import (
            transcribe_with_retries as openrouter_transcribe,
        )

        text, status, submitted, completed, http2_flag = await openrouter_transcribe(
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
        return text, status, submitted, completed, {"http2": http2_flag}


class XiaomiProvider(TranscriptionProvider):
    def name(self) -> str:
        return "xiaomi"

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.xiaomi.xiaomi_transcribe_http import (
            transcribe_with_retries as xiaomi_transcribe,
        )

        (
            text_result,
            status_code,
            t_submit,
            t_complete,
            http2_flag,
        ) = await xiaomi_transcribe(
            payload_buf,
            payload_mime,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
        )
        return text_result, status_code, t_submit, t_complete, {"http2": http2_flag}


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

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        from src.transcribe.bytedance.bytedance_transcribe_http import (
            transcribe_with_retries,
        )

        return await transcribe_with_retries(
            payload_buf,
            payload_mime,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
        )

    async def _transcribe_request_tuple(
        self, request: TranscriptionRequest
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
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

    async def transcribe(
        self,
        payload_buf: io.BytesIO,
        payload_mime: str,
        task_id: str,
        time_start: float,
        record_stop: float,
        max_retries: int,
        base_delay: float,
    ) -> Tuple[str, int, float, float, Dict[str, Any]]:
        raise NotImplementedError(
            "Tencent Hy-ASR-3.0-preview supports live audio only; select live_audio mode"
        )


_PROVIDER_REGISTRY: dict[str, Type[TranscriptionProvider]] = {
    "openai": OpenAIProvider,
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
