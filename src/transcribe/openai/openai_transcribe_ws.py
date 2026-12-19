from __future__ import annotations

import asyncio
import base64
import json
import logging
import tempfile
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import numpy as np
from src.audio.pcm import StreamingPCM16, audio_to_pcm16
import websockets

from src.infra.async_submission import run_to_completion
from src.infra.runtime_logging import log_exception
from src.provider.domain import (
    CancellationReason,
    FailureCategory,
    FailureCode,
    RevisionSink,
    RevisionStability,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionRevision,
)
from src.provider.provider_settings import (
    get_bool as ps_get_bool,
    get_int as ps_get_int,
    get_str as ps_get_str,
)
from src.transcribe.openai.openai_transcribe_http import get_api_base, get_api_key
from src.transcribe.openai.request_headers import get_openai_gateway_headers
from src.transcribe.openai.outcomes import (
    failure_for_exception,
    provider_failure,
    timing,
)
from src.transcribe.streaming import StreamingTranscriptionSession, send_frame

if TYPE_CHECKING:
    from src.provider.domain import StreamingTranscriptionRequest
    from src.transcribe.contracts import PreparedRequestExtensions


_SAMPLE_RATE = 24_000
_REPLAY_RAM_BYTES = 8 * 1024 * 1024
_DELTA_EVENT_TYPES = {
    "conversation.item.input_audio_transcription.delta",
    "transcript.text.delta",
}
_COMPLETED_EVENT_TYPES = {
    "conversation.item.input_audio_transcription.completed",
    "transcript.text.done",
}
_TRANSIENT_ERROR_MARKERS = (
    "temporarily unavailable",
    "upstream unavailable",
    "上游渠道暂时不可用",
    "请稍后再试",
)
_LOGGER = logging.getLogger("capswriter.transcribe.openai.realtime")


class OpenAIRealtimeProtocolError(RuntimeError):
    pass


def _is_transient_realtime_error(error: BaseException | str | None) -> bool:
    detail = str(error or "").lower()
    return any(marker in detail for marker in _TRANSIENT_ERROR_MARKERS)


def get_model() -> str:
    return (
        ps_get_str(
            "model",
            env="OPENAI_REALTIME_TRANSCRIBE_MODEL",
            default="gpt-live-transcribe",
        )
        or "gpt-live-transcribe"
    )


def get_realtime_route_model() -> str:
    return get_model()


def _websocket_scheme(value: str) -> str:
    return {"http": "ws", "https": "wss"}.get(value.lower(), value.lower())


def build_realtime_url(base_url: str, model: str) -> str:
    """Derive the OpenAI Realtime WebSocket URL from an HTTP API base."""
    normalized = str(base_url or "https://api.openai.com").strip().rstrip("/")
    parts = urlsplit(normalized)
    if not parts.netloc:
        raise ValueError(f"Invalid OpenAI base URL: {base_url!r}")

    path = parts.path.rstrip("/")
    if path.endswith("/v1/realtime") or path.endswith("/realtime"):
        realtime_path = path
    elif path.endswith("/v1"):
        realtime_path = f"{path}/realtime"
    else:
        realtime_path = f"{path}/v1/realtime"

    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if parts.hostname == "api.openai.com":
        # Official transcription sessions must not use the conversation route.
        query.pop("model", None)
        query["intent"] = "transcription"
    else:
        query.setdefault("model", model)
    return urlunsplit(
        (
            _websocket_scheme(parts.scheme or "https"),
            parts.netloc,
            realtime_path,
            urlencode(query),
            "",
        )
    )


def get_realtime_url() -> str:
    explicit = ps_get_str(
        "realtime_url",
        env="OPENAI_REALTIME_URL",
        default=None,
    )
    if explicit:
        return explicit
    return build_realtime_url(
        get_api_base() or "https://api.openai.com",
        get_realtime_route_model(),
    )


def get_timeout_seconds() -> float:
    raw = ps_get_str(
        "realtime_timeout_seconds",
        env="OPENAI_REALTIME_TIMEOUT_SECONDS",
        default="30",
    )
    try:
        return max(1.0, min(120.0, float(raw or "30")))
    except (TypeError, ValueError):
        return 30.0


def get_chunk_ms() -> int:
    value = ps_get_int(
        "realtime_chunk_ms",
        env="OPENAI_REALTIME_CHUNK_MS",
        default=100,
    )
    return max(20, min(500, int(value or 100)))


def get_delay() -> str | None:
    value = ps_get_str(
        "delay",
        env="OPENAI_REALTIME_TRANSCRIBE_DELAY",
        default="low",
    )
    normalized = str(value or "").strip().lower()
    return normalized or None


def should_emit_deltas() -> bool:
    return ps_get_bool(
        "realtime_emit_deltas",
        env="OPENAI_REALTIME_EMIT_DELTAS",
        default=True,
    )


def build_headers() -> dict[str, str]:
    headers = {"Authorization": f"Bearer {get_api_key()}"}
    headers.update(get_openai_gateway_headers())
    safety_identifier = ps_get_str(
        "safety_identifier",
        env="OPENAI_SAFETY_IDENTIFIER",
        default=None,
    )
    if safety_identifier:
        headers["OpenAI-Safety-Identifier"] = safety_identifier
    return headers


def projection_payload(
    extensions: PreparedRequestExtensions | None,
) -> dict[str, Any]:
    if extensions is None:
        return {}
    for projection in extensions.backend_projections:
        if projection.target.profile_id.strip().lower() == "openai":
            return dict(projection.payload)
    return {}


def build_session_update(
    model: str,
    projection: Mapping[str, Any] | None = None,
    *,
    delay: str | None = None,
) -> dict[str, Any]:
    transcription: dict[str, Any] = {"model": model}
    if projection:
        for key in ("prompt", "keywords", "languages"):
            value = projection.get(key)
            if value not in (None, "", [], ()):
                transcription[key] = value
    if delay:
        transcription["delay"] = delay
    return {
        "type": "session.update",
        "session": {
            "type": "transcription",
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": _SAMPLE_RATE},
                    "transcription": transcription,
                    "turn_detection": None,
                }
            },
        },
    }


def downmix_resample_to_pcm16(audio_chunk: np.ndarray) -> bytes:
    return audio_to_pcm16(audio_chunk, _SAMPLE_RATE)


def _json_message(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _error_detail(event: Mapping[str, Any]) -> str:
    error = event.get("error")
    if isinstance(error, Mapping):
        return str(error.get("message") or error.get("code") or error)
    return str(error or event.get("message") or "OpenAI Realtime transcription error")


class OpenAIStreamingSession(StreamingTranscriptionSession):
    def __init__(
        self,
        task_id: str,
        time_start: float,
        *,
        extensions: PreparedRequestExtensions | None = None,
        revision_sink: RevisionSink | None = None,
    ) -> None:
        self.task_id = task_id
        self.time_start = time_start
        self.record_stop = time_start
        self.t_submit = 0.0
        self.t_complete = 0.0
        self._extensions = extensions
        self._revision_sink = revision_sink
        self._connection: Any = None
        self._websocket: Any = None
        self._receiver: asyncio.Task[str] | None = None
        self._audio_buffer = bytearray()
        self._pcm_converter = StreamingPCM16(_SAMPLE_RATE)
        self._audio_history = tempfile.SpooledTemporaryFile(max_size=_REPLAY_RAM_BYTES)
        self._history_bytes = 0
        self._chunk_bytes = _SAMPLE_RATE * 2 * get_chunk_ms() // 1000
        self._audio_bytes_sent = 0
        self._current_text = ""
        self._final_text = ""
        self._emitted_deltas = False
        self._event_types: list[str] = []
        self._error: str | None = None
        self._provider_error_code: str | None = None
        self._received_provider_error = False
        self._reconnect_attempted = False
        self._closed = False

    @classmethod
    def from_request(
        cls,
        request: StreamingTranscriptionRequest,
    ) -> OpenAIStreamingSession:
        return cls(
            request.task_id,
            request.time_start,
            extensions=request.extensions,
            revision_sink=request.revision_sink,
        )

    async def start(self) -> None:
        if self._websocket is not None:
            return
        self._connection = websockets.connect(
            get_realtime_url(),
            extra_headers=build_headers(),
            open_timeout=get_timeout_seconds(),
            close_timeout=5,
            max_size=8 * 1024 * 1024,
        )
        self._websocket = await self._connection
        self.t_submit = time.time()
        await send_frame(
            self._websocket,
            _json_message(
                build_session_update(
                    get_model(),
                    projection_payload(self._extensions),
                    delay=get_delay(),
                )
            ),
        )
        self._receiver = asyncio.create_task(
            self._receive_events(),
            name=f"openai_realtime_recv:{self.task_id}",
        )

    async def send_audio(self, audio_chunk: np.ndarray) -> None:
        await self._append_pcm(self._pcm_converter.process(audio_chunk))

    async def _append_pcm(self, pcm: bytes) -> None:
        if not pcm:
            return
        if not self._audio_history.closed:
            try:
                size = self._history_bytes + len(pcm)
                written = (
                    self._audio_history.write(pcm)
                    if size <= _REPLAY_RAM_BYTES
                    else await run_to_completion(self._audio_history.write, pcm)
                )
                if written != len(pcm):
                    raise OSError("Short replay spool write")
                self._history_bytes = size
            except OSError:
                # A failed optional spool must not stop the working live ASR
                # or allow a partial transcript to be replayed as complete.
                self._release_history()
                logging.getLogger(__name__).warning(
                    "OpenAI 实时重放缓存不可用，继续当前连接", exc_info=True
                )
        if self._error:
            if _is_transient_realtime_error(self._error):
                await self._restart_and_replay()
                return
            raise OpenAIRealtimeProtocolError(self._error)
        if self._websocket is None:
            await self.start()
        self._audio_buffer.extend(pcm)
        while len(self._audio_buffer) >= self._chunk_bytes:
            frame = bytes(self._audio_buffer[: self._chunk_bytes])
            del self._audio_buffer[: self._chunk_bytes]
            await self._send_frame(frame)

    async def _send_frame(self, frame: bytes) -> None:
        if self._websocket is None or not frame:
            return
        await send_frame(
            self._websocket,
            _json_message(
                {
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(frame).decode("ascii"),
                }
            ),
        )
        self._audio_bytes_sent += len(frame)

    async def _receive_events(self) -> str:
        if self._websocket is None:
            return ""
        async for raw_message in self._websocket:
            try:
                if isinstance(raw_message, bytes):
                    raw_message = raw_message.decode("utf-8")
                event = json.loads(raw_message)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise OpenAIRealtimeProtocolError(
                    f"Invalid OpenAI Realtime event: {exc}"
                ) from exc
            if not isinstance(event, Mapping):
                continue
            if await self._handle_event(event):
                return self._final_text
        if self._error:
            raise OpenAIRealtimeProtocolError(self._error)
        raise OpenAIRealtimeProtocolError(
            "OpenAI Realtime connection closed before transcription completed"
        )

    async def _handle_event(self, event: Mapping[str, Any]) -> bool:
        event_type = str(event.get("type") or "")
        if event_type:
            self._event_types.append(event_type)
            if len(self._event_types) > 80:
                self._event_types = self._event_types[-80:]

        if event_type == "error":
            self._error = _error_detail(event)
            error = event.get("error")
            if isinstance(error, Mapping):
                provider_code = error.get("code") or error.get("type")
                if provider_code is not None:
                    self._provider_error_code = str(provider_code)
            self._received_provider_error = True
            raise OpenAIRealtimeProtocolError(self._error)

        if event_type in _DELTA_EVENT_TYPES:
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                self._current_text += delta
                await self._emit_delta(self._current_text)
            return False

        if event_type in _COMPLETED_EVENT_TYPES:
            transcript = event.get("transcript")
            if not isinstance(transcript, str):
                transcript = event.get("text")
            self._final_text = (
                transcript if isinstance(transcript, str) else self._current_text
            )
            return True

        return False

    async def _emit_delta(self, text: str) -> None:
        if not text or not should_emit_deltas() or self._revision_sink is None:
            return
        await self._revision_sink(
            TranscriptionRevision(
                text=text,
                stability=RevisionStability.APPEND_ONLY,
            )
        )
        self._emitted_deltas = True

    async def finish(self) -> TranscriptionResult:
        self.record_stop = time.time()
        if self._websocket is None or self._receiver is None:
            now = time.time()
            return TranscriptionResult.failure(
                TranscriptionFailure.create(
                    FailureCategory.CONFIGURATION,
                    FailureCode.INVALID_CONFIGURATION,
                    "OpenAI 实时转录会话尚未启动",
                    retryable=False,
                ),
                timing(self.time_start, None, now),
                transport=self._metadata(),
            )
        try:
            await self._append_pcm(self._pcm_converter.finish())
            if self._audio_buffer:
                await self._send_frame(bytes(self._audio_buffer))
                self._audio_buffer.clear()
            await send_frame(
                self._websocket, _json_message({"type": "input_audio_buffer.commit"})
            )
            try:
                self._final_text = await asyncio.wait_for(
                    self._receiver,
                    timeout=get_timeout_seconds(),
                )
            except Exception as exc:
                if not _is_transient_realtime_error(self._error or exc):
                    raise
                await self._restart_and_replay(commit=True)
                if self._receiver is None:
                    raise OpenAIRealtimeProtocolError(
                        "OpenAI Realtime reconnect did not start a receiver"
                    )
                self._final_text = await asyncio.wait_for(
                    self._receiver,
                    timeout=get_timeout_seconds(),
                )
        except asyncio.CancelledError:
            self.t_complete = time.time()
            await self._close()
            return TranscriptionResult.cancelled(
                CancellationReason.INPUT_CANCELLED,
                timing(self.time_start, self.t_submit or None, self.t_complete),
                transport=self._metadata(),
            )
        except Exception as exc:
            self._error = str(exc).strip() or "<no message>"
            self.t_complete = time.time()
            failure = (
                provider_failure(
                    provider_code=self._provider_error_code,
                    retryable=_is_transient_realtime_error(exc),
                )
                if self._received_provider_error
                else (
                    TranscriptionFailure.create(
                        FailureCategory.PROTOCOL,
                        FailureCode.PROTOCOL_ERROR,
                        "OpenAI 实时转录连接协议异常",
                        retryable=True,
                    )
                    if isinstance(exc, OpenAIRealtimeProtocolError)
                    else failure_for_exception(exc)
                )
            )
            diagnostic_exc = (
                OpenAIRealtimeProtocolError("OpenAI provider error")
                if self._received_provider_error
                else exc
            )
            event_id = log_exception(
                _LOGGER,
                "WARNING" if failure.retryable else "ERROR",
                "transcription.realtime_failed",
                "OpenAI realtime transcription failed",
                diagnostic_exc,
                provider_code=self._provider_error_code,
                task_id=self.task_id,
            )
            failure = replace(failure, event_id=event_id)
            await self._close()
            return TranscriptionResult.failure(
                failure,
                timing(self.time_start, self.t_submit or None, self.t_complete),
                transport=self._metadata(),
            )
        self.t_complete = time.time()
        await self._close()
        result_timing = timing(
            self.time_start,
            self.t_submit or None,
            self.t_complete,
        )
        if self._final_text.strip():
            return TranscriptionResult.success(
                self._final_text,
                result_timing,
                transport=self._metadata(),
            )
        return TranscriptionResult.empty(result_timing, transport=self._metadata())

    async def cancel(self) -> None:
        await self._close()

    async def _restart_and_replay(self, *, commit: bool = False) -> None:
        if self._reconnect_attempted or self._audio_history.closed:
            raise OpenAIRealtimeProtocolError(
                self._error or "OpenAI Realtime retry already attempted"
            )
        self._reconnect_attempted = True
        try:
            # A per-frame deadline alone permits an arbitrarily slow replay.
            async with asyncio.timeout(get_timeout_seconds()):
                await self._discard_transport()
                self._error = None
                self._provider_error_code = None
                self._received_provider_error = False
                self._current_text = ""
                self._final_text = ""
                self._audio_buffer.clear()
                await self.start()
                await self._replay()
                if commit and self._websocket is not None:
                    await send_frame(
                        self._websocket,
                        _json_message({"type": "input_audio_buffer.commit"}),
                    )
        finally:
            self._release_history()

    async def _replay(self) -> None:
        history = self._audio_history
        await run_to_completion(history.seek, 0)
        remaining = self._history_bytes
        block_size = max(1, 131072 // self._chunk_bytes) * self._chunk_bytes
        while remaining:
            count = min(block_size, remaining)
            block = await run_to_completion(history.read, count)
            if len(block) != count:
                raise OSError("Incomplete realtime replay history")
            for offset in range(0, count, self._chunk_bytes):
                await self._send_frame(block[offset : offset + self._chunk_bytes])
            remaining -= count

    def _release_history(self) -> None:
        try:
            self._audio_history.close()
        except OSError:
            logging.getLogger(__name__).warning(
                "关闭 OpenAI 实时重放缓存失败", exc_info=True
            )

    async def _discard_transport(self) -> None:
        receiver = self._receiver
        self._receiver = None
        if receiver is not None:
            if not receiver.done():
                receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
        websocket = self._websocket
        self._websocket = None
        self._connection = None
        if websocket is not None:
            try:
                await websocket.close()
            except Exception:
                pass

    async def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._release_history()
        await self._discard_transport()

    def _metadata(self) -> dict[str, Any]:
        return {
            "provider": "openai",
            "via": "openai-realtime-transcription-websocket",
            "model": get_model(),
            "sample_rate": _SAMPLE_RATE,
            "audio_bytes_sent": self._audio_bytes_sent,
            "streaming": True,
            "emitted_deltas": self._emitted_deltas,
            "event_types": list(self._event_types),
            "reconnect_attempted": self._reconnect_attempted,
        }


def create_prepared_streaming_session(
    request: StreamingTranscriptionRequest,
) -> OpenAIStreamingSession:
    return OpenAIStreamingSession.from_request(request)
