import asyncio
import time
from unittest.mock import AsyncMock, Mock

import pytest

from src.provider.domain import TranscriptionOutcome
from src.transcribe.openai.openai_transcribe_ws import OpenAIStreamingSession
from src.transcribe.vercel_ai_gateway.vercel_transcribe import VercelAIStreamingSession


@pytest.mark.parametrize(
    "session_type", [OpenAIStreamingSession, VercelAIStreamingSession]
)
@pytest.mark.parametrize("cancelled", [False, True])
def test_final_resampler_tail_send_failure_closes_session(
    monkeypatch, session_type, cancelled
):
    async def scenario():
        session = session_type("task", time.time())
        session._websocket = Mock()
        session._websocket.send = AsyncMock()
        session._receiver = asyncio.create_task(asyncio.Event().wait())
        session._pcm_converter = Mock()
        session._pcm_converter.finish.return_value = b"\x00\x00"
        error = asyncio.CancelledError() if cancelled else OSError("final send failed")
        close = AsyncMock()
        monkeypatch.setattr(session, "_close", close)
        monkeypatch.setattr(session, "_send_frame", AsyncMock(side_effect=error))
        monkeypatch.setattr(session, "_metadata", lambda: {})
        session.t_submit = session.time_start
        try:
            if cancelled and session_type is VercelAIStreamingSession:
                with pytest.raises(asyncio.CancelledError):
                    await session.finish()
            else:
                result = await session.finish()
                assert result.outcome is (
                    TranscriptionOutcome.CANCELLED
                    if cancelled
                    else TranscriptionOutcome.FAILURE
                )
            close.assert_awaited_once()
        finally:
            session._receiver.cancel()
            await asyncio.gather(session._receiver, return_exceptions=True)

    asyncio.run(scenario())
