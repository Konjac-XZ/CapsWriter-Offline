from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
import io
import json
import logging
import shutil
import subprocess
import time
from typing import TYPE_CHECKING, Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import wave

import numpy as np
import websockets

from src.infra.runtime_logging import log_event, log_exception
from src.provider.domain import (
    CancellationReason,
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
from src.transcribe.streaming import StreamingTranscriptionSession

if TYPE_CHECKING:
    from src.provider.domain import StreamingTranscriptionRequest, TranscriptionRequest
    from src.transcribe.contracts import PreparedRequestExtensions


_SAMPLE_RATE = 24_000
_BYTES_PER_SAMPLE = 2
_DEFAULT_BASE_URL = "https://api.oaipro.com/v1"
_DELTA_EVENTS = {
    "conversation.item.input_audio_transcription.delta",
    "transcript.text.delta",
}
_COMPLETED_EVENTS = {
    "conversation.item.input_audio_transcription.completed",
    "transcript.text.done",
}
_LOGGER = logging.getLogger("capswriter.transcribe.oaipro")


class OAIProProtocolError(RuntimeError):
    pass


class OAIProProviderError(OAIProProtocolError):
    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class AudioPreparationError(ValueError):
    pass


def get_api_key() -> str:
    return ps_get_str("api_key", env="OAIPRO_API_KEY", default="") or ""


def get_base_url() -> str:
    return (
        ps_get_str("base_url", env="OAIPRO_BASE_URL", default=_DEFAULT_BASE_URL)
        or _DEFAULT_BASE_URL
    )


def get_model() -> str:
    return ps_get_str("model", default="gpt-live-transcribe") or "gpt-live-transcribe"


def get_timeout_seconds() -> float:
    raw = ps_get_str("realtime_timeout_seconds", default="30")
    try:
        return max(1.0, min(120.0, float(raw or "30")))
    except (TypeError, ValueError):
        return 30.0


def get_close_timeout_seconds() -> float:
    raw = ps_get_str("realtime_close_timeout_seconds", default="0.25")
    try:
        return max(0.05, min(2.0, float(raw or "0.25")))
    except (TypeError, ValueError):
        return 0.25


def get_chunk_ms() -> int:
    value = ps_get_int("realtime_chunk_ms", default=200)
    return max(20, min(500, int(value or 200)))


def should_emit_deltas() -> bool:
    return ps_get_bool("realtime_emit_deltas", default=True)


def _websocket_scheme(value: str) -> str:
    return {"http": "ws", "https": "wss"}.get(value.lower(), value.lower())


def build_realtime_url(base_url: str) -> str:
    """Build OAIPro's documented transcription-intent URL without a model query."""
    normalized = str(base_url or _DEFAULT_BASE_URL).strip().rstrip("/")
    parts = urlsplit(normalized)
    if not parts.netloc:
        raise ValueError(f"Invalid OAIPro base URL: {base_url!r}")
    path = parts.path.rstrip("/")
    if path.endswith("/v1/realtime") or path.endswith("/realtime"):
        realtime_path = path
    elif path.endswith("/v1"):
        realtime_path = f"{path}/realtime"
    else:
        realtime_path = f"{path}/v1/realtime"
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.pop("model", None)
    query["intent"] = "transcription"
    return urlunsplit(
        (
            _websocket_scheme(parts.scheme or "https"),
            parts.netloc,
            realtime_path,
            urlencode(query),
            "",
        )
    )


def projection_payload(
    extensions: PreparedRequestExtensions | None,
) -> dict[str, Any]:
    if extensions is None:
        return {}
    for projection in extensions.backend_projections:
        if projection.target.profile_id.strip().lower() == "oaipro":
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
    if model == "gpt-live-transcribe" and delay:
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
    if audio_chunk.size == 0:
        return b""
    mono = audio_chunk.mean(axis=1) if audio_chunk.ndim == 2 else audio_chunk
    mono = np.nan_to_num(mono, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
    mono = np.clip(mono, -1.0, 1.0)[::2]
    return (mono * 32767.0).astype("<i2", copy=False).tobytes()


def _decode_pcm_samples(raw: bytes, sample_width: int) -> np.ndarray:
    if sample_width == 1:
        return (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    if sample_width == 2:
        return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if sample_width == 3:
        values = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        samples = values[:, 0] | (values[:, 1] << 8) | (values[:, 2] << 16)
        samples = np.where(samples & 0x800000, samples - 0x1000000, samples)
        return samples.astype(np.float32) / 8388608.0
    if sample_width == 4:
        return np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    raise AudioPreparationError(f"不支持的 WAV 采样宽度: {sample_width} bytes")


def _resample_mono(samples: np.ndarray, source_rate: int) -> np.ndarray:
    if source_rate <= 0:
        raise AudioPreparationError("WAV 采样率无效")
    if source_rate == _SAMPLE_RATE or samples.size == 0:
        return samples
    target_count = max(1, round(samples.size * _SAMPLE_RATE / source_rate))
    source_positions = np.arange(samples.size, dtype=np.float64)
    target_positions = np.arange(target_count, dtype=np.float64) * (
        source_rate / _SAMPLE_RATE
    )
    return np.interp(target_positions, source_positions, samples).astype(np.float32)


def _prepare_wav(payload: bytes) -> bytes:
    try:
        with wave.open(io.BytesIO(payload), "rb") as wav_file:
            channels = wav_file.getnchannels()
            sample_width = wav_file.getsampwidth()
            source_rate = wav_file.getframerate()
            frames = wav_file.readframes(wav_file.getnframes())
    except (EOFError, wave.Error) as exc:
        raise AudioPreparationError(f"WAV 音频无法解码: {exc}") from exc
    if channels <= 0:
        raise AudioPreparationError("WAV 声道数无效")
    samples = _decode_pcm_samples(frames, sample_width)
    if samples.size % channels:
        raise AudioPreparationError("WAV 音频帧不完整")
    mono = samples.reshape(-1, channels).mean(axis=1)
    mono = np.clip(_resample_mono(mono, source_rate), -1.0, 1.0)
    return (mono * 32767.0).astype("<i2", copy=False).tobytes()


async def _prepare_with_ffmpeg(payload: bytes) -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise AudioPreparationError("解码 MP3 需要系统安装 FFmpeg")
    flags = (
        subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    )
    process = await asyncio.create_subprocess_exec(
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
        "-ac",
        "1",
        "-ar",
        str(_SAMPLE_RATE),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=flags,
    )
    stdout, stderr = await process.communicate(payload)
    if process.returncode != 0 or not stdout:
        detail = stderr.decode("utf-8", errors="replace").strip()[:240]
        raise AudioPreparationError(f"FFmpeg 音频解码失败: {detail or '无输出'}")
    return stdout


async def prepare_audio_payload(payload: bytes, mime_type: str = "") -> bytes:
    if not payload:
        raise AudioPreparationError("音频内容为空")
    mime = str(mime_type).lower()
    if payload.startswith(b"RIFF") and payload[8:12] == b"WAVE":
        pcm = _prepare_wav(payload)
    elif "mpeg" in mime or "mp3" in mime or payload.startswith(b"ID3"):
        pcm = await _prepare_with_ffmpeg(payload)
    else:
        pcm = await _prepare_with_ffmpeg(payload)
    if not pcm:
        raise AudioPreparationError("音频转换后为空")
    return pcm


def _json_message(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except Exception:
        pass


def _timing(
    started: float, submitted: float | None, completed: float
) -> TranscriptionTiming:
    safe_started = min(started, completed)
    safe_submitted = submitted
    if safe_submitted is not None:
        safe_submitted = min(max(safe_submitted, safe_started), completed)
    return TranscriptionTiming(safe_started, safe_submitted, completed)


def _error_detail(event: Mapping[str, Any]) -> tuple[str, str | None]:
    error = event.get("error")
    if isinstance(error, Mapping):
        message = str(error.get("message") or error.get("code") or "OAIPro error")
        code = error.get("code") or error.get("type")
        return message, str(code) if code is not None else None
    return str(error or event.get("message") or "OAIPro error"), None


def _failure_for_exception(exc: BaseException) -> TranscriptionFailure:
    if isinstance(exc, AudioPreparationError):
        return TranscriptionFailure.create(
            FailureCategory.INPUT,
            FailureCode.INVALID_INPUT,
            f"OAIPro 本地音频准备失败：{exc}",
            retryable=False,
        )
    if isinstance(exc, OAIProProviderError):
        return TranscriptionFailure.create(
            FailureCategory.PROVIDER,
            FailureCode.PROVIDER_ERROR,
            "OAIPro 拒绝了转录请求",
            retryable=False,
            provider_code=exc.code,
        )
    if isinstance(exc, TimeoutError | asyncio.TimeoutError):
        return TranscriptionFailure.create(
            FailureCategory.TIMEOUT,
            FailureCode.TIMED_OUT,
            "OAIPro 转录等待超时",
            retryable=True,
        )
    if isinstance(exc, OAIProProtocolError):
        return TranscriptionFailure.create(
            FailureCategory.PROTOCOL,
            FailureCode.PROTOCOL_ERROR,
            "OAIPro 转录协议异常",
            retryable=True,
        )
    return TranscriptionFailure.create(
        FailureCategory.CONNECTION,
        FailureCode.CONNECT_FAILED,
        "无法连接 OAIPro 转录服务",
        retryable=True,
    )


class OAIProStreamingSession(StreamingTranscriptionSession):
    def __init__(
        self,
        task_id: str,
        time_start: float,
        *,
        extensions: PreparedRequestExtensions | None = None,
        revision_sink: RevisionSink | None = None,
        model: str | None = None,
    ) -> None:
        self.task_id = task_id
        self.time_start = time_start
        self.t_submit = 0.0
        self.t_complete = 0.0
        self._extensions = extensions
        self._revision_sink = revision_sink
        self._model = model or get_model()
        self._websocket: Any = None
        self._receiver: asyncio.Task[str] | None = None
        self._audio_buffer = bytearray()
        self._chunk_bytes = _SAMPLE_RATE * _BYTES_PER_SAMPLE * get_chunk_ms() // 1000
        self._audio_bytes_sent = 0
        self._event_types: list[str] = []
        self._item_text: dict[str, str] = {}
        self._final_item_id: str | None = None
        self._final_text = ""
        self._emitted_deltas = False
        self._provider_code: str | None = None
        self._startup_failure: TranscriptionFailure | None = None
        self._closed = False
        self._close_timed_out = False
        self._close_elapsed_ms = 0.0

    @classmethod
    def from_request(
        cls, request: StreamingTranscriptionRequest
    ) -> OAIProStreamingSession:
        return cls(
            request.task_id,
            request.time_start,
            extensions=request.extensions,
            revision_sink=request.revision_sink,
            model=request.model.upstream_model,
        )

    async def _recv_event(self) -> Mapping[str, Any]:
        if self._websocket is None:
            raise OAIProProtocolError("OAIPro WebSocket is not connected")
        raw = await asyncio.wait_for(
            self._websocket.recv(), timeout=get_timeout_seconds()
        )
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            event = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OAIProProtocolError("OAIPro returned invalid JSON") from exc
        if not isinstance(event, Mapping):
            raise OAIProProtocolError("OAIPro returned a non-object event")
        self._record_event(event)
        if event.get("type") == "error":
            detail, code = _error_detail(event)
            self._provider_code = code
            raise OAIProProviderError(detail, code)
        return event

    def _record_event(self, event: Mapping[str, Any]) -> None:
        event_type = str(event.get("type") or "")
        if event_type:
            self._event_types.append(event_type)
            self._event_types = self._event_types[-80:]

    async def start(self) -> None:
        if self._websocket is not None or self._startup_failure is not None:
            return
        api_key = get_api_key()
        if not api_key:
            self._startup_failure = TranscriptionFailure.create(
                FailureCategory.CONFIGURATION,
                FailureCode.MISSING_CREDENTIAL,
                "缺少 OAIPro API Key",
                retryable=False,
            )
            return
        try:
            self._websocket = await websockets.connect(
                build_realtime_url(get_base_url()),
                extra_headers={"Authorization": f"Bearer {api_key}"},
                open_timeout=get_timeout_seconds(),
                close_timeout=get_close_timeout_seconds(),
                max_size=8 * 1024 * 1024,
            )
            self.t_submit = time.time()
            created = await self._recv_event()
            if created.get("type") != "session.created":
                raise OAIProProtocolError("Expected session.created")
            session = created.get("session")
            if (
                not isinstance(session, Mapping)
                or session.get("type") != "transcription"
            ):
                raise OAIProProtocolError(
                    "OAIPro did not create a transcription session"
                )
            delay = ps_get_str("delay", default="low")
            await self._websocket.send(
                _json_message(
                    build_session_update(
                        self._model,
                        projection_payload(self._extensions),
                        delay=delay,
                    )
                )
            )
            updated = await self._recv_event()
            if updated.get("type") != "session.updated":
                raise OAIProProtocolError("Expected session.updated")
            self._receiver = asyncio.create_task(
                self._receive_events(), name=f"oaipro_recv:{self.task_id}"
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._startup_failure = _failure_for_exception(exc)
            await self._discard_transport()

    async def send_audio(self, audio_chunk: np.ndarray) -> None:
        await self.send_pcm(downmix_resample_to_pcm16(audio_chunk))

    async def send_pcm(self, pcm: bytes) -> None:
        if not pcm:
            return
        if self._websocket is None and self._startup_failure is None:
            await self.start()
        if self._startup_failure is not None:
            return
        self._audio_buffer.extend(pcm)
        while len(self._audio_buffer) >= self._chunk_bytes:
            frame = bytes(self._audio_buffer[: self._chunk_bytes])
            del self._audio_buffer[: self._chunk_bytes]
            await self._send_frame(frame)

    async def _send_frame(self, frame: bytes) -> None:
        if self._websocket is None or not frame:
            return
        await self._websocket.send(
            _json_message(
                {
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(frame).decode("ascii"),
                }
            )
        )
        self._audio_bytes_sent += len(frame)

    async def _receive_events(self) -> str:
        while True:
            event = await self._recv_event()
            event_type = str(event.get("type") or "")
            if event_type in _DELTA_EVENTS:
                item_id = str(event.get("item_id") or "")
                delta = event.get("delta")
                if isinstance(delta, str) and delta:
                    self._item_text[item_id] = self._item_text.get(item_id, "") + delta
                    await self._emit_delta(self._item_text[item_id])
                continue
            if event_type in _COMPLETED_EVENTS:
                item_id = str(event.get("item_id") or "")
                transcript = event.get("transcript")
                if not isinstance(transcript, str):
                    transcript = event.get("text")
                self._final_item_id = item_id or None
                self._final_text = (
                    transcript
                    if isinstance(transcript, str)
                    else self._item_text.get(item_id, "")
                )
                return self._final_text

    async def _emit_delta(self, text: str) -> None:
        if not text or not should_emit_deltas() or self._revision_sink is None:
            return
        await self._revision_sink(
            TranscriptionRevision(text=text, stability=RevisionStability.APPEND_ONLY)
        )
        self._emitted_deltas = True

    async def finish(self) -> TranscriptionResult:
        if self._websocket is None and self._startup_failure is None:
            await self.start()
        if self._startup_failure is not None:
            now = time.time()
            return TranscriptionResult.failure(
                self._startup_failure,
                _timing(self.time_start, self.t_submit or None, now),
                transport=self._metadata(),
            )
        try:
            if self._audio_buffer:
                await self._send_frame(bytes(self._audio_buffer))
                self._audio_buffer.clear()
            if self._websocket is None or self._receiver is None:
                raise OAIProProtocolError("OAIPro session was not initialized")
            await self._websocket.send(
                _json_message({"type": "input_audio_buffer.commit"})
            )
            self._final_text = await asyncio.wait_for(
                self._receiver, timeout=get_timeout_seconds()
            )
        except asyncio.CancelledError:
            self.t_complete = time.time()
            await self._close()
            return TranscriptionResult.cancelled(
                CancellationReason.INPUT_CANCELLED,
                _timing(self.time_start, self.t_submit or None, self.t_complete),
                transport=self._metadata(),
            )
        except Exception as exc:
            self.t_complete = time.time()
            failure = _failure_for_exception(exc)
            event_id = log_exception(
                _LOGGER,
                "WARNING" if failure.retryable else "ERROR",
                "transcription.oaipro_failed",
                "OAIPro transcription failed",
                OAIProProtocolError(type(exc).__name__),
                task_id=self.task_id,
                model=self._model,
                provider_code=self._provider_code,
                pcm_bytes=self._audio_bytes_sent,
                item_id=self._final_item_id,
                completed=False,
            )
            failure = replace(failure, event_id=event_id)
            await self._close()
            return TranscriptionResult.failure(
                failure,
                _timing(self.time_start, self.t_submit or None, self.t_complete),
                transport=self._metadata(),
            )
        self.t_complete = time.time()
        await self._close()
        result_timing = _timing(self.time_start, self.t_submit or None, self.t_complete)
        if self._final_text.strip():
            return TranscriptionResult.success(
                self._final_text, result_timing, transport=self._metadata()
            )
        return TranscriptionResult.empty(result_timing, transport=self._metadata())

    async def cancel(self) -> None:
        await self._close()

    async def _discard_transport(self) -> None:
        receiver = self._receiver
        self._receiver = None
        if receiver is not None:
            if not receiver.done():
                receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
        websocket = self._websocket
        self._websocket = None
        if websocket is not None:
            close_started = time.perf_counter()
            close_task = asyncio.create_task(websocket.close())
            try:
                done, _ = await asyncio.wait(
                    {close_task}, timeout=get_close_timeout_seconds()
                )
                if close_task not in done:
                    self._close_timed_out = True
                    underlying_transport = getattr(websocket, "transport", None)
                    abort = getattr(underlying_transport, "abort", None)
                    if callable(abort):
                        abort()
                    close_task.cancel()
                    close_task.add_done_callback(_consume_task_result)
                    log_event(
                        _LOGGER,
                        "DEBUG",
                        "transcription.oaipro_close_timeout",
                        "OAIPro WebSocket close handshake timed out; transport aborted",
                        task_id=self.task_id,
                        model=self._model,
                        close_timeout_ms=round(get_close_timeout_seconds() * 1000),
                    )
                else:
                    close_task.result()
            except Exception:
                pass
            finally:
                self._close_elapsed_ms = round(
                    (time.perf_counter() - close_started) * 1000, 1
                )

    async def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._discard_transport()

    def _metadata(self) -> dict[str, Any]:
        return {
            "provider": "oaipro",
            "via": "oaipro-transcription-intent-websocket",
            "model": self._model,
            "sample_rate": _SAMPLE_RATE,
            "pcm_bytes": self._audio_bytes_sent,
            "streaming": True,
            "emitted_deltas": self._emitted_deltas,
            "event_types": list(self._event_types),
            "item_id": self._final_item_id,
            "completed": bool(self._final_item_id is not None or self._final_text),
            "close_timed_out": self._close_timed_out,
            "close_elapsed_ms": self._close_elapsed_ms,
        }


async def transcribe_file(request: TranscriptionRequest) -> TranscriptionResult:
    try:
        position = request.payload_buf.tell()
        request.payload_buf.seek(0)
        payload = request.payload_buf.read()
        request.payload_buf.seek(position)
        pcm = await prepare_audio_payload(payload, request.payload_mime)
    except asyncio.CancelledError:
        now = time.time()
        return TranscriptionResult.cancelled(
            CancellationReason.INPUT_CANCELLED,
            _timing(request.time_start, None, now),
        )
    except Exception as exc:
        now = time.time()
        return TranscriptionResult.failure(
            _failure_for_exception(exc),
            _timing(request.time_start, None, now),
            transport={
                "provider": "oaipro",
                "via": "local-audio-preparation",
                "model": request.model.upstream_model,
                "completed": False,
            },
        )

    session = OAIProStreamingSession(
        request.task_id,
        request.time_start,
        extensions=request.extensions,
        revision_sink=request.revision_sink,
        model=request.model.upstream_model,
    )
    await session.start()
    await session.send_pcm(pcm)
    return await session.finish()
