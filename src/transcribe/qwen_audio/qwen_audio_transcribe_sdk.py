from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Callable, Dict, Mapping, cast

import numpy as np
from src.audio.pcm import StreamingPCM16, audio_to_pcm16
from src.transcribe.qwen_audio.sdk_worker import (
    CallbackInbox,
    RecognitionWorker,
    check_audio_backlog,
)

from src.infra.async_submission import cancel_background, consume_detached_task
from src.infra.runtime_logging import log_event, log_exception
from src.provider.domain import (
    FailureCategory,
    FailureCode,
    RevisionSink,
    RevisionStability,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.provider.provider_settings import (
    get_bool as ps_get_bool,
    get_int as ps_get_int,
    get_str as ps_get_str,
)
from src.transcribe.context_snapshot import await_snapshot
from src.transcribe.contracts import ContextCaptureStatus
from src.transcribe.qwen_audio.qwen_audio_transcribe_http import (
    build_asr_context_messages,
    get_api_key,
    get_asr_context_capture_timeout_seconds,
    get_language_hints,
    get_vocabulary,
    request_body_for_debug,
    should_log_request_payload,
    should_use_asr_context,
)
from src.transcribe.streaming import StreamingTranscriptionSession

if TYPE_CHECKING:
    from src.provider.domain import StreamingTranscriptionRequest


_DEFAULT_REALTIME_MODEL = "qwen-audio-3.0-asr-flash-streaming"
_DEFAULT_BEIJING_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
_DEFAULT_SINGAPORE_URL = "wss://dashscope-intl.aliyuncs.com/api-ws/v1/inference"
_LOGGER = logging.getLogger("capswriter.transcribe.qwen_audio.streaming")


def should_use_realtime() -> bool:
    return ps_get_bool("realtime", env="QWEN_AUDIO_3_REALTIME", default=True)


def should_emit_realtime_deltas() -> bool:
    return ps_get_bool(
        "realtime_emit_deltas",
        env="QWEN_AUDIO_3_REALTIME_EMIT_DELTAS",
        default=True,
    )


def get_realtime_model() -> str:
    selected_model = ps_get_str("model", default=None)
    if selected_model and (
        selected_model.endswith("-streaming")
        or selected_model == "qwen-audio-3.1-asr-flash-message"
    ):
        return selected_model
    return (
        ps_get_str(
            "realtime_model",
            env="QWEN_AUDIO_3_REALTIME_MODEL",
            default=_DEFAULT_REALTIME_MODEL,
        )
        or _DEFAULT_REALTIME_MODEL
    )


def get_realtime_format() -> str:
    return (
        (
            ps_get_str(
                "realtime_format",
                env="QWEN_AUDIO_3_REALTIME_FORMAT",
                default="pcm",
            )
            or "pcm"
        )
        .strip()
        .lower()
    )


def get_realtime_sample_rate() -> int:
    value = ps_get_int(
        "realtime_sample_rate",
        env="QWEN_AUDIO_3_REALTIME_SAMPLE_RATE",
        default=16000,
    )
    return max(8000, min(48000, int(value or 16000)))


def get_realtime_chunk_ms() -> int:
    value = ps_get_int(
        "realtime_chunk_ms",
        env="QWEN_AUDIO_3_REALTIME_CHUNK_MS",
        default=100,
    )
    return max(20, min(500, int(value or 100)))


def get_realtime_timeout_seconds() -> float:
    raw = ps_get_str(
        "realtime_timeout_seconds",
        env="QWEN_AUDIO_3_REALTIME_TIMEOUT_SECONDS",
        default="30",
    )
    try:
        return max(1.0, min(120.0, float(raw or "30")))
    except Exception:
        return 30.0


def get_workspace_id() -> str | None:
    return ps_get_str(
        "workspace_id",
        env="DASHSCOPE_WORKSPACE_ID",
        default=None,
    )


def get_region() -> str:
    return (
        (
            ps_get_str("region", env="DASHSCOPE_REGION", default="cn-beijing")
            or "cn-beijing"
        )
        .strip()
        .lower()
    )


def get_realtime_url() -> str:
    explicit = ps_get_str(
        "realtime_url",
        env="QWEN_AUDIO_3_REALTIME_URL",
        default=None,
    )
    if explicit:
        return explicit.rstrip("/")

    region = get_region()
    workspace_id = get_workspace_id()
    if region in {"cn-beijing", "beijing"}:
        if workspace_id:
            return (
                f"wss://{workspace_id}.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference"
            )
        return _DEFAULT_BEIJING_URL
    if region in {"ap-southeast-1", "singapore"}:
        if workspace_id:
            return (
                f"wss://{workspace_id}.ap-southeast-1.maas.aliyuncs.com"
                "/api-ws/v1/inference"
            )
        return _DEFAULT_SINGAPORE_URL
    raise ValueError(
        "Qwen Audio 3 realtime region must be cn-beijing or ap-southeast-1"
    )


def get_semantic_punctuation_enabled() -> bool:
    return ps_get_bool(
        "semantic_punctuation_enabled",
        env="QWEN_AUDIO_3_SEMANTIC_PUNCTUATION_ENABLED",
        default=False,
    )


def get_max_sentence_silence() -> int:
    value = ps_get_int(
        "max_sentence_silence",
        env="QWEN_AUDIO_3_MAX_SENTENCE_SILENCE",
        default=1300,
    )
    return max(200, min(6000, int(value or 1300)))


def get_multi_threshold_mode_enabled() -> bool:
    return ps_get_bool(
        "multi_threshold_mode_enabled",
        env="QWEN_AUDIO_3_MULTI_THRESHOLD_MODE_ENABLED",
        default=False,
    )


def get_heartbeat_enabled() -> bool:
    return ps_get_bool(
        "heartbeat",
        env="QWEN_AUDIO_3_HEARTBEAT",
        default=False,
    )


def build_recognition_options(
    projection: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if projection is not None:
        parameters = projection.get("parameters")
        return dict(parameters) if isinstance(parameters, Mapping) else {}
    options: dict[str, Any] = {
        "semantic_punctuation_enabled": get_semantic_punctuation_enabled(),
        "max_sentence_silence": get_max_sentence_silence(),
        "multi_threshold_mode_enabled": get_multi_threshold_mode_enabled(),
        "heartbeat": get_heartbeat_enabled(),
    }
    language_hints = get_language_hints()
    if language_hints:
        options["language_hints"] = language_hints[:4]

    vocabulary = get_vocabulary()
    if vocabulary:
        options["vocabulary"] = vocabulary
    else:
        vocabulary_id = ps_get_str(
            "vocabulary_id",
            env="QWEN_AUDIO_3_VOCABULARY_ID",
            default=None,
        )
        if vocabulary_id:
            options["vocabulary_id"] = vocabulary_id
    return options


def downmix_resample_to_pcm16(audio_chunk: np.ndarray, target_sr: int) -> bytes:
    return audio_to_pcm16(audio_chunk, target_sr)


def join_transcript_segments(segments: list[str]) -> str:
    result = ""
    for raw_segment in segments:
        segment = str(raw_segment or "").strip()
        if not segment:
            continue
        if (
            result
            and result[-1].isascii()
            and result[-1].isalnum()
            and segment[0].isascii()
            and segment[0].isalnum()
        ):
            result += " "
        result += segment
    return result


def _error_message(value: Any) -> str:
    for name in ("message", "code", "request_id"):
        candidate = getattr(value, name, None)
        if candidate:
            return str(candidate)
    return str(value or "Qwen Audio 3 realtime SDK error")


class _RecognitionCallbackAdapter:
    def __init__(self, session: "QwenAudioStreamingSession") -> None:
        self._session = session

    def on_open(self) -> None:
        self._session._post_callback_event("open", None)

    def on_event(self, result: Any) -> None:
        try:
            sentence = result.get_sentence()
        except Exception:
            sentence = None
        if isinstance(sentence, dict):
            self._session._post_callback_event("sentence", dict(sentence))

    def on_complete(self) -> None:
        self._session._post_callback_event("complete", None)

    def on_error(self, result: Any) -> None:
        self._session._post_callback_event("error", _error_message(result))

    def on_close(self) -> None:
        self._session._post_callback_event("close", None)


class QwenAudioStreamingSession(StreamingTranscriptionSession):
    def __init__(
        self,
        task_id: str,
        time_start: float,
        *,
        recognition_factory: Callable[..., Any] | None = None,
        projection: Mapping[str, Any] | None = None,
        prepared_request: StreamingTranscriptionRequest | None = None,
        revision_sink: RevisionSink | None = None,
    ) -> None:
        self.task_id = task_id
        self.time_start = time_start
        self.record_stop = time_start
        self.t_submit = 0.0
        self.t_complete = 0.0
        self._recognition_factory = recognition_factory
        self._projection = projection
        self._prepared_request = prepared_request
        self._revision_sink = revision_sink
        self._recognition: Any = None
        self._worker = RecognitionWorker()
        self._callback_queue: CallbackInbox | None = None
        self._callback_pump: asyncio.Task[None] | None = None
        self._started = False
        self._closed = False
        self._error: str | None = None
        self._sample_rate = (
            16000
            if get_realtime_model() == "qwen-audio-3.1-asr-flash-message"
            else get_realtime_sample_rate()
        )
        self._chunk_bytes = max(
            2,
            int(self._sample_rate * 2 * get_realtime_chunk_ms() / 1000),
        )
        self._audio_buffer = bytearray()
        self._pcm_converter = StreamingPCM16(self._sample_rate)
        self._audio_bytes_sent = 0
        self._sentences: dict[int, str] = {}
        self._final_sentence_ids: set[int] = set()
        self._fallback_sentence_id = 1
        self._last_full_text = ""
        self._emitted_deltas = False
        self._context_timed_out = False
        self._protocol_completed = False
        self._failure_event_id: str | None = None

    @classmethod
    def from_request(
        cls,
        request: StreamingTranscriptionRequest,
        *,
        recognition_factory: Callable[..., Any] | None = None,
    ) -> "QwenAudioStreamingSession":
        from src.transcribe.qwen_audio import projection_payload

        return cls(
            request.task_id,
            request.time_start,
            recognition_factory=recognition_factory,
            projection=projection_payload(request.extensions),
            prepared_request=request,
            revision_sink=request.revision_sink,
        )

    def _post_callback_event(self, kind: str, payload: Any) -> None:
        if self._callback_queue is not None and not self._closed:
            self._callback_queue.post(kind, payload)

    async def _capture_request_context(self) -> Any:
        if not should_use_asr_context():
            return None
        from src.polish.llm_polish import prefetch_request_context

        task = asyncio.create_task(
            prefetch_request_context(),
            name=f"qwen_stream_context:{self.task_id}",
        )
        timeout = get_asr_context_capture_timeout_seconds()
        try:
            captured, self._context_timed_out = await await_snapshot(task, timeout)
            return captured
        finally:
            # Standalone sessions own this capture. No other stage can reuse it.
            cancel_background(task)

    def _create_recognition(
        self,
        callback: _RecognitionCallbackAdapter,
        options: dict[str, Any],
        api_key: str,
    ) -> Any:
        factory: Callable[..., Any] | None = self._recognition_factory
        if factory is None:
            from dashscope.audio.asr import Recognition

            factory = cast(Callable[..., Any], Recognition)
        recognition_kwargs: dict[str, Any] = {
            "model": get_realtime_model(),
            "callback": callback,
            "format": get_realtime_format(),
            "sample_rate": self._sample_rate,
            "api_key": api_key,
            **options,
        }
        workspace = get_workspace_id()
        if workspace:
            recognition_kwargs["workspace"] = workspace
        return factory(
            **recognition_kwargs,
        )

    async def start(self) -> None:
        if self._started:
            return
        if get_realtime_format() != "pcm":
            raise ValueError(
                "Qwen Audio 3 live microphone streaming requires realtime_format=pcm"
            )
        api_key = get_api_key()
        if not api_key:
            raise RuntimeError("Qwen Audio API key is missing. Set DASHSCOPE_API_KEY.")

        self._callback_queue = CallbackInbox()
        self._callback_pump = asyncio.create_task(
            self._pump_callbacks(),
            name=f"qwen_stream_callbacks:{self.task_id}",
        )
        try:
            captured = None
            if (
                self._prepared_request is not None
                and self._prepared_request.context.capture_status is not None
            ):
                # The task already projected this attempt's snapshot. Even when
                # unavailable or timed out, never sample a different foreground.
                self._context_timed_out = (
                    self._prepared_request.context.capture_status
                    is ContextCaptureStatus.TIMED_OUT
                )
            elif self._prepared_request is not None:
                from src.transcribe.backend_profiles import get_backend_profile
                from src.transcribe.context_builder import enrich_recognition_context

                captured = await self._capture_request_context()
                prepared = self._prepared_request
                context = enrich_recognition_context(prepared.context, captured)
                plan = prepared.execution_plan
                if plan is not None and len(plan.targets) == 1:
                    target = plan.targets[0]
                    self._projection = (
                        get_backend_profile(target.profile_id)
                        .project(
                            target,
                            prepared.model,
                            context,
                            prepared.options,
                        )
                        .payload
                    )
            if self._projection is None:
                if self._prepared_request is None:
                    captured = await self._capture_request_context()
                context_messages = build_asr_context_messages(captured)
            else:
                projected_input = self._projection.get("input")
                raw_messages = (
                    projected_input.get("context")
                    if isinstance(projected_input, Mapping)
                    else None
                )
                context_messages = (
                    [
                        dict(message)
                        for message in raw_messages
                        if isinstance(message, Mapping)
                    ]
                    if isinstance(raw_messages, (list, tuple))
                    else []
                )
            raw_input = {"context": context_messages} if context_messages else None
            options = (
                build_recognition_options()
                if self._projection is None
                else build_recognition_options(self._projection)
            )
            realtime_url = get_realtime_url()

            import dashscope

            dashscope.base_websocket_api_url = realtime_url

            debug_payload = {
                "transport": "dashscope.audio.asr.Recognition",
                "base_websocket_api_url": realtime_url,
                "model": get_realtime_model(),
                "format": get_realtime_format(),
                "sample_rate": self._sample_rate,
                "workspace": get_workspace_id(),
                "parameters": options,
                "input": raw_input or {},
            }
            if should_log_request_payload():
                _LOGGER.debug(
                    "Qwen Audio SDK stream config (audio omitted): %s",
                    json.dumps(
                        request_body_for_debug(debug_payload),
                        ensure_ascii=False,
                        indent=2,
                    ),
                )

            callback = _RecognitionCallbackAdapter(self)
            self._recognition = self._create_recognition(callback, options, api_key)
            self.t_submit = time.time()
            start_kwargs = {"raw_input": raw_input} if raw_input else {}
            await self._worker.start(
                self._recognition,
                max(1.0, get_realtime_timeout_seconds()),
                **start_kwargs,
            )
        except BaseException:
            await self._stop_callback_pump(suppress_errors=True)
            raise
        self._started = True

    async def send_audio(self, audio_chunk: np.ndarray) -> None:
        try:
            if self._error:
                raise RuntimeError(self._error)
            if not self._started:
                await self.start()
            pcm = self._pcm_converter.process(audio_chunk)
            if not pcm:
                return
            self._audio_buffer.extend(pcm)
            while len(self._audio_buffer) >= self._chunk_bytes:
                frame = bytes(self._audio_buffer[: self._chunk_bytes])
                del self._audio_buffer[: self._chunk_bytes]
                self._send_frame(frame)
        except BaseException:
            await self.cancel()
            raise

    def _send_frame(self, frame: bytes) -> None:
        if not frame or self._recognition is None:
            return
        if self._callback_queue is not None and self._callback_queue.overflowed:
            raise BufferError("Qwen SDK callback queue overflow")
        check_audio_backlog(self._recognition, self._chunk_bytes, self._sample_rate)
        self._recognition.send_audio_frame(frame)
        self._audio_bytes_sent += len(frame)

    async def finish(self) -> TranscriptionResult:
        self.record_stop = time.time()
        if not self._started or self._recognition is None:
            now = time.time()
            return TranscriptionResult.empty(
                TranscriptionTiming.from_wall_clock(self.time_start, None, now),
                transport=self._metadata(204),
            )

        self._audio_buffer.extend(self._pcm_converter.finish())
        if self._audio_buffer:
            try:
                while len(self._audio_buffer) >= self._chunk_bytes:
                    frame = bytes(self._audio_buffer[: self._chunk_bytes])
                    del self._audio_buffer[: self._chunk_bytes]
                    self._send_frame(frame)
                if self._audio_buffer:
                    self._send_frame(bytes(self._audio_buffer))
                self._audio_buffer.clear()
            except asyncio.CancelledError:
                await self.cancel()
                raise
            except Exception as exc:
                self._error = f"{exc.__class__.__name__}: {exc}"
                event_id = log_exception(
                    _LOGGER,
                    "ERROR",
                    "transcription.streaming_send_failed",
                    "Qwen Audio 流式转录最终帧处理失败",
                    exc,
                    provider_id="qwen-audio",
                )
                await self.cancel()
                completed = time.time()
                return TranscriptionResult.failure(
                    replace(_stream_failure(self._error), event_id=event_id),
                    TranscriptionTiming.from_wall_clock(
                        self.time_start,
                        self.t_submit or None,
                        completed,
                    ),
                    transport=self._metadata(502),
                )

        stop_task = asyncio.create_task(
            self._worker.stop(),
            name=f"qwen_stream_stop:{self.task_id}",
        )
        try:
            await asyncio.wait_for(
                asyncio.shield(stop_task),
                timeout=get_realtime_timeout_seconds(),
            )
        except asyncio.TimeoutError:
            self._error = (
                "Qwen Audio 3 realtime SDK stop timed out after "
                f"{get_realtime_timeout_seconds():.1f}s"
            )
            stop_task.add_done_callback(
                lambda done: done.exception() if not done.cancelled() else None
            )
            self._failure_event_id = log_event(
                _LOGGER,
                "ERROR",
                "transcription.streaming_stop_timed_out",
                "Qwen Audio 流式转录停止超时",
                provider_id="qwen-audio",
            )
        except asyncio.CancelledError:
            stop_task.add_done_callback(
                lambda done: done.exception() if not done.cancelled() else None
            )
            self._closed = True
            await self._stop_callback_pump(suppress_errors=True)
            raise
        except Exception as exc:
            self._error = f"{exc.__class__.__name__}: {exc}"
            self._failure_event_id = log_exception(
                _LOGGER,
                "ERROR",
                "transcription.streaming_stop_failed",
                "Qwen Audio 流式转录停止失败",
                exc,
                provider_id="qwen-audio",
            )

        await self._stop_callback_pump()
        text = self._current_full_text()
        self.t_complete = time.time()
        self._closed = True
        timing = TranscriptionTiming.from_wall_clock(
            self.time_start,
            self.t_submit or None,
            self.t_complete,
        )
        if self._error:
            failure = _stream_failure(self._error)
            if self._failure_event_id is not None:
                failure = replace(failure, event_id=self._failure_event_id)
            return TranscriptionResult.failure(
                failure,
                timing,
                transport=self._metadata(502),
            )
        if not self._protocol_completed:
            return TranscriptionResult.failure(
                TranscriptionFailure.create(
                    FailureCategory.RESPONSE,
                    FailureCode.RESPONSE_PARSE_ERROR,
                    "Qwen Audio 实时转录未正常完成",
                    retryable=False,
                ),
                timing,
                transport=self._metadata(502),
            )
        if not text:
            return TranscriptionResult.empty(timing, transport=self._metadata(204))
        return TranscriptionResult.success(
            text,
            timing,
            transport=self._metadata(200),
        )

    async def cancel(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._stop_callback_pump(suppress_errors=True)
        finally:
            if self._started and self._recognition is not None:
                try:
                    await asyncio.wait_for(
                        self._worker.stop(),
                        timeout=min(2.0, get_realtime_timeout_seconds()),
                    )
                except Exception:
                    pass

    async def _stop_callback_pump(self, *, suppress_errors: bool = False) -> None:
        inbox = self._callback_queue
        pump, self._callback_pump = self._callback_pump, None
        if inbox is None or pump is None:
            return
        inbox.close(discard=suppress_errors)
        if inbox.overflowed:
            self._error = "Qwen SDK callback queue overflow"
        abort = suppress_errors or inbox.overflowed
        if abort:
            pump.cancel()
        try:
            done, _ = await asyncio.wait(
                {pump},
                timeout=0.25 if abort else min(2.0, get_realtime_timeout_seconds()),
            )
            if not done:
                self._error = self._error or "Qwen SDK callback processing timed out"
            elif not abort:
                pump.result()
        finally:
            if not pump.done():
                # A sink may catch cancellation while completing a write.
                # Never dispatch queued revisions after timeout or teardown.
                inbox.close(discard=True)
                if not pump.cancelling():
                    pump.cancel()
            pump.add_done_callback(consume_detached_task)

    async def _pump_callbacks(self) -> None:
        assert self._callback_queue is not None
        while True:
            item = await self._callback_queue.get()
            if item is None:
                return
            kind, payload = item
            if kind == "sentence":
                await self._handle_sentence(payload)
            elif kind == "error":
                self._error = str(payload or "Qwen Audio 3 realtime SDK error")
                self._failure_event_id = log_event(
                    _LOGGER,
                    "ERROR",
                    "transcription.provider_error",
                    "Qwen Audio 流式转录服务返回错误",
                    provider_id="qwen-audio",
                )
            elif kind == "complete":
                self._protocol_completed = True

    async def _handle_sentence(self, sentence: dict[str, Any]) -> None:
        if bool(sentence.get("heartbeat")):
            return
        text = str(sentence.get("text") or "").strip()
        if not text:
            return
        raw_id = sentence.get("sentence_id")
        try:
            if raw_id is None:
                raise ValueError("missing sentence_id")
            sentence_id = int(raw_id)
        except Exception:
            sentence_id = self._fallback_sentence_id
        if sentence_id in self._final_sentence_ids:
            return
        self._sentences[sentence_id] = text
        if sentence.get("end_time") is not None or bool(sentence.get("sentence_end")):
            self._final_sentence_ids.add(sentence_id)
            self._fallback_sentence_id = max(
                self._fallback_sentence_id, sentence_id + 1
            )

        full_text = self._current_full_text()
        if full_text == self._last_full_text:
            return
        self._last_full_text = full_text
        if should_emit_realtime_deltas() and self._revision_sink is not None:
            await self._revision_sink(
                TranscriptionRevision(
                    full_text,
                    RevisionStability.REVISABLE,
                )
            )
            self._emitted_deltas = True

    def _current_full_text(self) -> str:
        return join_transcript_segments(
            [self._sentences[key] for key in sorted(self._sentences)]
        )

    def _metadata(self, status: int) -> Dict[str, Any]:
        request_id = None
        first_package_delay = None
        last_package_delay = None
        if self._recognition is not None:
            try:
                request_id = self._recognition.get_last_request_id()
            except Exception:
                pass
            try:
                first_package_delay = self._recognition.get_first_package_delay()
            except Exception:
                pass
            try:
                last_package_delay = self._recognition.get_last_package_delay()
            except Exception:
                pass
        return {
            "streaming": True,
            "provider": "qwen-audio",
            "via": "qwen-audio-3-sdk",
            "model": get_realtime_model(),
            "sample_rate": self._sample_rate,
            "audio_bytes_sent": self._audio_bytes_sent,
            "emitted_deltas": self._emitted_deltas,
            "asr_context_capture_timed_out": self._context_timed_out,
            "request_id": request_id,
            "first_package_delay_ms": first_package_delay,
            "last_package_delay_ms": last_package_delay,
            "status": status,
        }


def _stream_failure(detail: str) -> TranscriptionFailure:
    lowered = detail.lower()
    if "timed out" in lowered or "timeout" in lowered:
        category, code, retryable = (
            FailureCategory.TIMEOUT,
            FailureCode.TIMED_OUT,
            True,
        )
    else:
        category, code, retryable = (
            FailureCategory.PROVIDER,
            FailureCode.PROVIDER_ERROR,
            True,
        )
    return TranscriptionFailure.create(
        category,
        code,
        "Qwen Audio 实时转录失败",
        retryable=retryable,
    )
