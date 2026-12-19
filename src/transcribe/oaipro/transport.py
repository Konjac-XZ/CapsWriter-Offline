from __future__ import annotations

import asyncio
import base64
from contextlib import ExitStack
from dataclasses import replace
import io
import json
import logging
import mmap
import shutil
import subprocess
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import wave

import numpy as np
from src.audio.media_process import communicate_media
from src.infra.async_submission import run_to_completion, wait_for_completion
from src.audio.pcm import StreamingPCM16, audio_to_pcm16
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
from src.transcribe.streaming import StreamingTranscriptionSession, send_frame

if TYPE_CHECKING:
    from src.provider.domain import StreamingTranscriptionRequest, TranscriptionRequest
    from src.transcribe.contracts import PreparedRequestExtensions


_SAMPLE_RATE = 24_000
_BYTES_PER_SAMPLE = 2
_PCM_MEMORY_LIMIT = 4 * 1024 * 1024
_BLOCK_SIZE = 65536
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
    return audio_to_pcm16(audio_chunk, _SAMPLE_RATE)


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


def _prepare_wav(
    payload: bytes, output: tempfile.SpooledTemporaryFile[bytes], stop: threading.Event
) -> None:
    try:
        with wave.open(io.BytesIO(payload), "rb") as wav_file:
            channels = wav_file.getnchannels()
            sample_width = wav_file.getsampwidth()
            source_rate = wav_file.getframerate()
            if channels <= 0:
                raise AudioPreparationError("WAV 声道数无效")
            if source_rate <= 0:
                raise AudioPreparationError("WAV 采样率无效")
            converter = StreamingPCM16(_SAMPLE_RATE, source_rate)
            # Bound both the decoded sample count and the upsampled output.
            frames_per_block = max(
                1,
                min(_BLOCK_SIZE // channels, _BLOCK_SIZE * source_rate // _SAMPLE_RATE),
            )
            remaining = wav_file.getnframes()
            frame_size = channels * sample_width
            # FFmpeg cannot seek back to fill the lengths on pipe:1. Its
            # 0xffffffff sentinel means EOF, not four gigabytes of samples.
            streaming = (
                payload[4:8] == b"\xff" * 4 and remaining == 0xFFFFFFFF // frame_size
            )
            while remaining and not stop.is_set():
                count = min(remaining, frames_per_block)
                raw = wav_file.readframes(count)
                if len(raw) != count * frame_size:
                    if not streaming or len(raw) % frame_size:
                        raise AudioPreparationError("WAV 音频帧不完整")
                    if not raw:
                        break
                    remaining = count
                samples = _decode_pcm_samples(raw, sample_width)
                output.write(converter.process(samples.reshape(-1, channels)))
                remaining -= count
            if not stop.is_set():
                output.write(converter.finish())
    except (EOFError, wave.Error) as exc:
        raise AudioPreparationError(f"WAV 音频无法解码: {exc}") from exc


async def _prepare_with_ffmpeg(
    payload: bytes, output: tempfile.SpooledTemporaryFile[bytes]
) -> None:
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
        stdout=output,
        stderr=asyncio.subprocess.PIPE,
        creationflags=flags,
    )

    async def chunks():
        for offset in range(0, len(payload), _BLOCK_SIZE):
            yield payload[offset : offset + _BLOCK_SIZE]

    _, stderr = await communicate_media(process, chunks())
    if process.returncode != 0 or not output.seek(0, io.SEEK_END):
        detail = stderr.decode("utf-8", errors="replace").strip()[:240]
        raise AudioPreparationError(f"FFmpeg 音频解码失败: {detail or '无输出'}")


async def _prepare_pcm(payload: bytes, stack: ExitStack) -> bytes | mmap.mmap:
    if not payload:
        raise AudioPreparationError("音频内容为空")
    output = stack.enter_context(
        tempfile.SpooledTemporaryFile(max_size=_PCM_MEMORY_LIMIT, mode="w+b")
    )
    if payload.startswith(b"RIFF") and payload[8:12] == b"WAVE":
        stop = threading.Event()
        worker = asyncio.create_task(
            asyncio.to_thread(_prepare_wav, payload, output, stop)
        )
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            stop.set()
            await wait_for_completion(worker)
            raise
    else:
        await _prepare_with_ffmpeg(payload, output)
    size = output.tell()
    if not size:
        raise AudioPreparationError("音频转换后为空")
    if size > _PCM_MEMORY_LIMIT:
        output.flush()
        return stack.enter_context(
            mmap.mmap(output.fileno(), 0, access=mmap.ACCESS_READ)
        )
    output.seek(0)
    pcm = output.read()
    output.close()
    return pcm


async def prepare_audio_payload(payload: bytes, mime_type: str = "") -> bytes:
    """The public API materializes bytes. File uploads consume the mapping directly."""
    with ExitStack() as stack:
        pcm = await _prepare_pcm(payload, stack)
        return pcm if isinstance(pcm, bytes) else await run_to_completion(bytes, pcm)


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
        self._pcm_converter = StreamingPCM16(_SAMPLE_RATE)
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
            await send_frame(
                self._websocket,
                _json_message(
                    build_session_update(
                        self._model,
                        projection_payload(self._extensions),
                        delay=delay,
                    )
                ),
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
        await self.send_pcm(self._pcm_converter.process(audio_chunk))

    async def send_pcm(self, pcm: bytes | memoryview) -> None:
        if not pcm:
            return
        if self._websocket is None and self._startup_failure is None:
            await self.start()
        if self._startup_failure is not None:
            return
        # Keep only a trailing partial frame. File requests can contain
        # minutes of PCM, and must not be copied into another whole-file buffer.
        view = memoryview(pcm)
        offset = 0
        if self._audio_buffer:
            offset = min(len(view), self._chunk_bytes - len(self._audio_buffer))
            self._audio_buffer.extend(view[:offset])
            if len(self._audio_buffer) == self._chunk_bytes:
                await self._send_frame(bytes(self._audio_buffer))
                self._audio_buffer.clear()
        while len(view) - offset >= self._chunk_bytes:
            await self._send_frame(bytes(view[offset : offset + self._chunk_bytes]))
            offset += self._chunk_bytes
        self._audio_buffer.extend(view[offset:])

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
            await self.send_pcm(self._pcm_converter.finish())
            if self._audio_buffer:
                await self._send_frame(bytes(self._audio_buffer))
                self._audio_buffer.clear()
            if self._websocket is None or self._receiver is None:
                raise OAIProProtocolError("OAIPro session was not initialized")
            await send_frame(
                self._websocket, _json_message({"type": "input_audio_buffer.commit"})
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
        await wait_for_completion(asyncio.create_task(self._discard_transport()))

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


def _file_timeout_seconds(request: TranscriptionRequest) -> float:
    # One budget for setup and one for completion, plus 10% of the recording
    # duration for conversion and upload. A retry can lack duration metadata.
    duration = max(0.0, request.record_stop - request.time_start)
    return min(180.0, 2 * get_timeout_seconds() + duration / 10)


async def transcribe_file(request: TranscriptionRequest) -> TranscriptionResult:
    deadline = asyncio.timeout(_file_timeout_seconds(request))
    try:
        async with deadline:
            with ExitStack() as stack:
                result = await _transcribe_file(request, stack)
        # A streaming provider can represent cancellation as a typed result.
        if not deadline.expired():
            return result
    except TimeoutError:
        pass
    return TranscriptionResult.failure(
        _failure_for_exception(TimeoutError()),
        _timing(request.time_start, None, time.time()),
        transport={"provider": "oaipro", "completed": False, "via": "file"},
    )


async def _transcribe_file(
    request: TranscriptionRequest, stack: ExitStack
) -> TranscriptionResult:
    try:
        pcm = await _prepare_pcm(request.payload_buf.getvalue(), stack)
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
    try:
        await session.start()
        for offset in range(0, len(pcm), _BLOCK_SIZE):
            # Bounded bytes slices keep exception tracebacks from pinning
            # exported views and preventing the mapping from closing.
            await session.send_pcm(pcm[offset : offset + _BLOCK_SIZE])
            # Fast local socket sends sometimes complete entirely inline.
            await asyncio.sleep(0)
        return await session.finish()
    finally:
        await session.cancel()
