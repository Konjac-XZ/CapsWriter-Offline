from __future__ import annotations

import asyncio
import base64
import io
import json
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Dict, Tuple, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import numpy as np
import websockets
from websockets.typing import Subprotocol

from src.infra.cosmic import Cosmic, console
from src.provider.provider_settings import (
    get_bool as ps_get_bool,
    get_int as ps_get_int,
    get_str as ps_get_str,
)
from src.transcribe.openai.openai_transcribe_ws import downmix_resample_to_pcm16
from src.transcribe.streaming import StreamingTranscriptionSession

if TYPE_CHECKING:
    from src.provider.domain import StreamingTranscriptionRequest, TranscriptionRequest
    from src.transcribe.contracts import PreparedRequestExtensions


_SAMPLE_RATE = 24_000
_MAX_AUDIO_FRAME_BYTES = 64 * 1024
_STREAM_START = "transcription-stream.start"
_AUDIO_DONE = "transcription-stream.audio-done"


class VercelAIGatewayProtocolError(RuntimeError):
    pass


def get_api_key() -> str:
    api_key = ps_get_str("api_key", env="AI_GATEWAY_API_KEY", default=None)
    if not api_key:
        raise RuntimeError(
            "AI_GATEWAY_API_KEY is required for Vercel AI Gateway transcription"
        )
    return api_key


def get_base_url() -> str:
    return (
        ps_get_str(
            "base_url",
            default="https://ai-gateway.vercel.sh/v4/ai",
        )
        or "https://ai-gateway.vercel.sh/v4/ai"
    ).rstrip("/")


def get_model() -> str:
    return (
        ps_get_str("model", default="openai/gpt-transcribe") or "openai/gpt-transcribe"
    )


def build_transcription_url(base_url: str) -> str:
    normalized = str(base_url).strip().rstrip("/")
    if normalized.endswith("/transcription-model"):
        return normalized
    return f"{normalized}/transcription-model"


def build_websocket_url(base_url: str, model: str) -> str:
    parts = urlsplit(build_transcription_url(base_url))
    if not parts.netloc:
        raise ValueError(f"Invalid Vercel AI Gateway base URL: {base_url!r}")
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["ai-model-id"] = model
    return urlunsplit(
        (
            {"http": "ws", "https": "wss"}.get(parts.scheme.lower(), parts.scheme),
            parts.netloc,
            parts.path,
            urlencode(query),
            "",
        )
    )


def build_gateway_headers(model: str) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {get_api_key()}",
        "ai-gateway-auth-method": "api-key",
        "ai-gateway-protocol-version": "0.0.1",
        "ai-model-id": model,
        "ai-transcription-model-specification-version": "4",
    }
    team = ps_get_str("team_id_or_slug", default=None)
    if team:
        headers["x-vercel-ai-gateway-team"] = team
    return headers


def build_websocket_protocols(
    api_key: str, team: str | None = None
) -> list[Subprotocol]:
    protocols = [
        cast(Subprotocol, "ai-gateway-transcription.v1"),
        cast(Subprotocol, f"ai-gateway-auth.{api_key}"),
    ]
    if team:
        encoded = base64.urlsafe_b64encode(team.encode("utf-8")).decode("ascii")
        protocols.append(cast(Subprotocol, f"ai-gateway-team.{encoded.rstrip('=')}"))
    return protocols


def _projection_payload(
    extensions: PreparedRequestExtensions | None,
) -> dict[str, Any]:
    if extensions is None:
        return {}
    for projection in extensions.backend_projections:
        if projection.target.profile_id.strip().lower() == "openai":
            return dict(projection.payload)
    return {}


def _provider_options(
    extensions: PreparedRequestExtensions | None,
    *,
    include_delay: bool,
) -> dict[str, Any] | None:
    options = _projection_payload(extensions)
    if include_delay:
        delay = ps_get_str("delay", default=None)
        if delay:
            options["delay"] = delay
    if not options:
        return None
    slug = ps_get_str("provider_options_slug", default="openai") or "openai"
    return {slug: options}


def build_file_request_body(
    audio: bytes,
    media_type: str,
    extensions: PreparedRequestExtensions | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "audio": base64.b64encode(audio).decode("ascii"),
        "mediaType": media_type,
    }
    provider_options = _provider_options(extensions, include_delay=False)
    if provider_options:
        body["providerOptions"] = provider_options
    return body


def build_request_dump_body(request: TranscriptionRequest) -> dict[str, Any]:
    return build_file_request_body(
        request.payload_buf.getvalue(),
        request.payload_mime,
        request.extensions,
    )


async def transcribe_with_retries(
    payload_buf: io.BytesIO,
    payload_mime: str,
    task_id: str,
    time_start: float,
    record_stop: float,
    max_retries: int,
    base_delay: float,
    extensions: PreparedRequestExtensions | None = None,
) -> Tuple[str, int, float, float, Dict[str, Any]]:
    del time_start, record_stop
    model = get_model()
    url = build_transcription_url(get_base_url())
    body = build_file_request_body(payload_buf.getvalue(), payload_mime, extensions)
    submitted = time.time()
    completed = submitted
    status = 0
    error_text = ""
    http2 = ps_get_bool("http2", default=True)
    timeout = max(1, min(120, ps_get_int("timeout_seconds", default=30) or 30))

    for attempt in range(max(1, max_retries)):
        try:
            submitted = time.time()
            async with httpx.AsyncClient(http2=http2, timeout=timeout) as client:
                response = await client.post(
                    url,
                    headers=build_gateway_headers(model),
                    json=body,
                )
            completed = time.time()
            status = response.status_code
            if status >= 400:
                error_text = response.text
                if status in {408, 429} or status >= 500:
                    raise httpx.HTTPStatusError(
                        "Vercel AI Gateway transcription request failed",
                        request=response.request,
                        response=response,
                    )
                console.print(
                    f"Vercel AI Gateway 响应错误：{status} {response.text}",
                    style="bright_red",
                )
                break
            data = response.json()
            text = data.get("text") if isinstance(data, Mapping) else None
            return (
                text if isinstance(text, str) else "",
                status,
                submitted,
                completed,
                {
                    "provider": "vercel-ai-gateway",
                    "via": "ai-sdk-v4-transcription-model",
                    "model": model,
                    "http2": http2,
                },
            )
        except (httpx.HTTPError, OSError, ValueError) as exc:
            completed = time.time()
            error_text = error_text or f"{exc.__class__.__name__}: {exc}"
            if attempt + 1 < max(1, max_retries):
                await asyncio.sleep(base_delay * (2**attempt))

    return (
        "",
        status or 502,
        submitted,
        completed,
        {
            "provider": "vercel-ai-gateway",
            "via": "ai-sdk-v4-transcription-model",
            "model": model,
            "http2": http2,
            "error": error_text,
            "task_id": task_id,
        },
    )


def _json_message(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _error_detail(part: Mapping[str, Any]) -> str:
    error = part.get("error")
    if isinstance(error, Mapping):
        return str(error.get("message") or error.get("type") or error)
    return str(error or "Vercel AI Gateway transcription stream error")


class VercelAIStreamingSession(StreamingTranscriptionSession):
    def __init__(
        self,
        task_id: str,
        time_start: float,
        *,
        extensions: PreparedRequestExtensions | None = None,
    ) -> None:
        self.task_id = task_id
        self.time_start = time_start
        self.record_stop = time_start
        self.t_submit = 0.0
        self.t_complete = 0.0
        self._extensions = extensions
        self._connection: Any = None
        self._websocket: Any = None
        self._receiver: asyncio.Task[str] | None = None
        self._audio_buffer = bytearray()
        chunk_ms = max(
            20, min(500, ps_get_int("realtime_chunk_ms", default=100) or 100)
        )
        self._chunk_bytes = _SAMPLE_RATE * 2 * chunk_ms // 1000
        self._audio_bytes_sent = 0
        self._current_text = ""
        self._final_text = ""
        self._emitted_deltas = False
        self._event_types: list[str] = []
        self._error: str | None = None
        self._closed = False

    @classmethod
    def from_request(
        cls,
        request: StreamingTranscriptionRequest,
    ) -> VercelAIStreamingSession:
        return cls(
            request.task_id,
            request.time_start,
            extensions=request.extensions,
        )

    async def start(self) -> None:
        if self._websocket is not None:
            return
        model = get_model()
        api_key = get_api_key()
        team = ps_get_str("team_id_or_slug", default=None)
        self._connection = websockets.connect(
            build_websocket_url(get_base_url(), model),
            extra_headers=build_gateway_headers(model),
            subprotocols=build_websocket_protocols(api_key, team),
            open_timeout=max(
                1,
                min(120, ps_get_int("realtime_timeout_seconds", default=30) or 30),
            ),
            close_timeout=5,
            max_size=8 * 1024 * 1024,
        )
        self._websocket = await self._connection
        self.t_submit = time.time()
        start_frame: dict[str, Any] = {
            "type": _STREAM_START,
            "inputAudioFormat": {"type": "audio/pcm", "rate": _SAMPLE_RATE},
        }
        provider_options = _provider_options(self._extensions, include_delay=True)
        if provider_options:
            start_frame["providerOptions"] = provider_options
        await self._websocket.send(_json_message(start_frame))
        self._receiver = asyncio.create_task(
            self._receive_events(),
            name=f"vercel_ai_gateway_recv:{self.task_id}",
        )

    async def send_audio(self, audio_chunk: np.ndarray) -> None:
        if self._error:
            raise VercelAIGatewayProtocolError(self._error)
        if self._websocket is None:
            await self.start()
        pcm = downmix_resample_to_pcm16(audio_chunk)
        if not pcm:
            return
        self._audio_buffer.extend(pcm)
        while len(self._audio_buffer) >= self._chunk_bytes:
            frame = bytes(self._audio_buffer[: self._chunk_bytes])
            del self._audio_buffer[: self._chunk_bytes]
            await self._send_frame(frame)

    async def _send_frame(self, frame: bytes) -> None:
        if self._websocket is None:
            return
        for offset in range(0, len(frame), _MAX_AUDIO_FRAME_BYTES):
            part = frame[offset : offset + _MAX_AUDIO_FRAME_BYTES]
            await self._websocket.send(part)
            self._audio_bytes_sent += len(part)

    async def _receive_events(self) -> str:
        if self._websocket is None:
            return ""
        async for raw_message in self._websocket:
            if isinstance(raw_message, bytes):
                continue
            try:
                part = json.loads(raw_message)
            except json.JSONDecodeError as exc:
                raise VercelAIGatewayProtocolError(
                    f"Invalid Vercel AI Gateway stream part: {exc}"
                ) from exc
            if not isinstance(part, Mapping):
                continue
            if await self._handle_part(part):
                return self._final_text
        if self._error:
            raise VercelAIGatewayProtocolError(self._error)
        raise VercelAIGatewayProtocolError(
            "Vercel AI Gateway stream closed before a finish part"
        )

    async def _handle_part(self, part: Mapping[str, Any]) -> bool:
        part_type = str(part.get("type") or "")
        if part_type:
            self._event_types.append(part_type)
            self._event_types = self._event_types[-80:]

        if part_type == "error":
            self._error = _error_detail(part)
            raise VercelAIGatewayProtocolError(self._error)
        if part_type == "transcript-delta":
            delta = part.get("delta")
            if isinstance(delta, str) and delta:
                self._current_text += delta
                await self._emit_delta(self._current_text)
        elif part_type == "transcript-partial":
            text = part.get("text")
            if isinstance(text, str) and text:
                self._current_text = text
                await self._emit_delta(text)
        elif part_type == "transcript-final":
            text = part.get("text")
            if isinstance(text, str) and text:
                self._current_text = text
        elif part_type == "finish":
            text = part.get("text")
            self._final_text = text if isinstance(text, str) else self._current_text
            return True
        return False

    async def _emit_delta(self, text: str) -> None:
        if not text or not ps_get_bool("realtime_emit_deltas", default=True):
            return
        await Cosmic.queue_out.put(
            {
                "task_id": self.task_id,
                "is_final": False,
                "is_transcript_delta": True,
                "text": text,
                "time_start": self.time_start,
                "time_stop": self.record_stop,
                "time_submit": self.t_submit,
                "time_complete": time.time(),
                "source": "mic",
                "stream": True,
            }
        )
        self._emitted_deltas = True

    async def finish(self) -> Tuple[str, int, float, float, Dict[str, Any]]:
        self.record_stop = time.time()
        if self._websocket is None or self._receiver is None:
            now = time.time()
            return "", 204, now, now, self._metadata()
        if self._audio_buffer:
            await self._send_frame(bytes(self._audio_buffer))
            self._audio_buffer.clear()

        status = 200
        try:
            await self._websocket.send(_json_message({"type": _AUDIO_DONE}))
            timeout = max(
                1,
                min(120, ps_get_int("realtime_timeout_seconds", default=30) or 30),
            )
            self._final_text = await asyncio.wait_for(self._receiver, timeout=timeout)
            if not self._final_text:
                status = 204
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status = 502
            self._error = f"{exc.__class__.__name__}: {exc}"
        self.t_complete = time.time()
        await self._close()
        return (
            self._final_text if status == 200 else "",
            status,
            self.t_submit,
            self.t_complete,
            self._metadata(),
        )

    async def cancel(self) -> None:
        await self._close()

    async def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._receiver is not None and not self._receiver.done():
            self._receiver.cancel()
            await asyncio.gather(self._receiver, return_exceptions=True)
        if self._websocket is not None:
            try:
                await self._websocket.close()
            except Exception:
                pass

    def _metadata(self) -> Dict[str, Any]:
        return {
            "provider": "vercel-ai-gateway",
            "via": "ai-sdk-v4-transcription-websocket",
            "model": get_model(),
            "sample_rate": _SAMPLE_RATE,
            "audio_bytes_sent": self._audio_bytes_sent,
            "streaming": True,
            "emitted_deltas": self._emitted_deltas,
            "event_types": list(self._event_types),
            "error": self._error,
        }
