"""Exercise the real fallback decision, including its transport diagnostics."""

import asyncio
import logging
from unittest.mock import AsyncMock

import numpy as np
import pytest

from src.audio.collection import CapturedRecording
from src.audio.events import RecordingOptions
from src.audio.send_audio import _complete_live
from src.pipeline.dictation import DictationTask
from src.pipeline.transcription_state import TranscriptionTaskMachine
from src.provider.domain import (
    FailureCategory,
    FailureCode,
    InputMode,
    ModelRef,
    ResolvedModel,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.transcribe.events import RecordingMode


@pytest.mark.parametrize("with_diagnostics", [True, False])
def test_file_fallback_logs_available_live_transport_fields(caplog, with_diagnostics):
    timing = TranscriptionTiming(1, 2, 3)
    if with_diagnostics:
        failure = TranscriptionFailure.create(
            FailureCategory.INTERNAL,
            FailureCode.INTERNAL_ERROR,
            "上游渠道暂时不可用，请稍后再试",
            retryable=True,
            http_status=502,
        )
        result = TranscriptionResult.failure(
            failure,
            timing,
            transport={
                "reconnect_attempted": True,
                "audio_bytes_sent": 124_800,
                "event_types": ["session.created", "error", "session.created", "error"],
            },
        )
    else:
        result = TranscriptionResult.empty(timing)
    stream = AsyncMock()
    stream.finish.return_value = result
    recording = CapturedRecording(
        audio=np.zeros((1, 1), dtype=np.float32),
        duration=1,
        started_at=1,
        stopped_at=2,
        finish_received_at=2,
        options=RecordingOptions(False),
        model=ResolvedModel(
            ModelRef("test", "test"),
            "test",
            "openai",
            "test",
            "test",
            InputMode.LIVE_AUDIO,
            frozenset({InputMode.FILE_UPLOAD, InputMode.LIVE_AUDIO}),
            False,
            {},
        ),
        streaming_session=stream,
    )
    queue = asyncio.Queue()
    machine = TranscriptionTaskMachine(
        DictationTask("job", RecordingMode.POLISH), queue
    )
    with caplog.at_level(logging.DEBUG, logger="capswriter.audio.send_audio"):
        assert not asyncio.run(_complete_live(machine, recording))
    assert not machine.terminal and queue.empty()
    message = next(
        record.getMessage()
        for record in caplog.records
        if "task_id=job" in record.getMessage()
    )
    if with_diagnostics:
        assert "status=502" in message
        assert "上游渠道暂时不可用" in message
        assert "reconnect_attempted=True" in message
        assert "audio_bytes_sent=124800" in message
        assert (
            "events=['session.created', 'error', 'session.created', 'error']" in message
        )
    else:
        assert "outcome=empty" in message
        assert "reconnect_attempted=False audio_bytes_sent=0 events=None" in message
