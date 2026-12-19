from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from typing import Any
import numpy as np

from src.provider.domain import ResolvedModel, TranscriptionResult
from src.provider.provider_settings import use_resolved_model


async def send_frame(socket: Any, payload: str | bytes, timeout: float = 5.0) -> None:
    """A receive deadline does not cover a stalled websocket write."""
    async with asyncio.timeout(timeout):
        await socket.send(payload)


class StreamingTranscriptionSession(ABC):
    """Provider-neutral live audio transcription session."""

    @abstractmethod
    async def start(self) -> None:
        """Open the remote session before audio frames are sent."""

    @abstractmethod
    async def send_audio(self, audio_chunk: np.ndarray) -> None:
        """Send one float32 audio chunk captured at 48 kHz."""

    @abstractmethod
    async def finish(self) -> TranscriptionResult:
        """Finish input and return exactly one typed terminal outcome."""

    @abstractmethod
    async def cancel(self) -> None:
        """Best-effort cancellation/cleanup."""


class BoundStreamingTranscriptionSession(StreamingTranscriptionSession):
    """Bind immutable model settings for every operation on a legacy session."""

    def __init__(
        self, delegate: StreamingTranscriptionSession, model: ResolvedModel
    ) -> None:
        self._delegate = delegate
        self._model = model

    async def start(self) -> None:
        with use_resolved_model(self._model):
            await self._delegate.start()

    async def send_audio(self, audio_chunk: np.ndarray) -> None:
        with use_resolved_model(self._model):
            await self._delegate.send_audio(audio_chunk)

    async def finish(self) -> TranscriptionResult:
        with use_resolved_model(self._model):
            result = await self._delegate.finish()
        return result.with_model_metadata(self._model)

    async def cancel(self) -> None:
        with use_resolved_model(self._model):
            await self._delegate.cancel()
