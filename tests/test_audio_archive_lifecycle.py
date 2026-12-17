import asyncio
import io
import threading
import time
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.audio import send_audio
from src.infra.cosmic import Cosmic
from src.provider.domain import InputMode, ModelRef, ResolvedModel
from src.provider.provider_settings import get_resolved_model


def recording_model():
    return ResolvedModel(
        ModelRef("recording", "original"),
        "original",
        "openai",
        "original",
        "original",
        InputMode.FILE_UPLOAD,
        frozenset({InputMode.FILE_UPLOAD}),
        False,
        {"sample_rate": 16000},
    )


@pytest.mark.parametrize("cancel_stage", ["encoding", "writing"])
def test_cancelled_transcription_preserves_archive_and_bound_model(
    monkeypatch, tmp_path, cancel_stage
):
    bound = recording_model()
    write_started = threading.Event()
    write_release = threading.Event()
    observed_models = []
    output_path = tmp_path / "recording.mp3"
    monkeypatch.setattr("src.audio.retry_cache.RECORDINGS_DIR", tmp_path)

    async def scenario():
        encoding_started = asyncio.Event()
        encoding_release = asyncio.Event()
        encoder_cancelled = False

        async def payload(*_args):
            nonlocal encoder_cancelled
            observed_models.append(get_resolved_model())
            encoding_started.set()
            if cancel_stage == "encoding":
                try:
                    await encoding_release.wait()
                except asyncio.CancelledError:
                    encoder_cancelled = True
                    raise
            return io.BytesIO(b"encoded recording"), "audio/mpeg", 0.0, 16000, 1

        def store(audio, *_args, **_kwargs):
            write_started.set()
            if cancel_stage == "writing":
                assert write_release.wait(3)
            output_path.write_bytes(audio)
            return output_path

        now = time.time()
        monkeypatch.setattr(Cosmic, "queue_out", asyncio.Queue(), raising=False)
        for name, value in (
            ("abandon_requested", False),
            ("abandoned_task_ids", set()),
            ("active_context_prefetch_task", None),
            ("active_polish_warmup_task", None),
            ("active_asr_warmup_task", None),
            ("active_send_task", None),
            ("active_task_id", None),
            ("transcribe_busy", False),
        ):
            monkeypatch.setattr(Cosmic, name, value)
        monkeypatch.setattr(send_audio, "get_tsf_speech_tip_bridge", lambda: Mock())
        monkeypatch.setattr(
            send_audio,
            "_gather_audio_once",
            AsyncMock(
                return_value=(
                    np.zeros((48000, 1), dtype=np.float32),
                    1.0,
                    now - 1,
                    now,
                    now,
                    None,
                    None,
                    bound,
                )
            ),
        )
        monkeypatch.setattr(
            send_audio, "preprocess_audio", lambda audio: (audio, 48000)
        )
        monkeypatch.setattr(send_audio, "make_audio_payload", payload)
        monkeypatch.setattr(send_audio, "write_recording_archive", store)
        submit = AsyncMock(return_value=True)
        monkeypatch.setattr(send_audio, "_submit_payload", submit)
        task = asyncio.create_task(send_audio.send_audio())
        try:
            await asyncio.wait_for(encoding_started.wait(), 2)
            if cancel_stage == "writing":
                assert await asyncio.to_thread(write_started.wait, 2)
            task.cancel()
            await asyncio.sleep(0)
            assert not encoder_cancelled
            encoding_release.set()
            write_release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            submit.assert_not_called()
        finally:
            encoding_release.set()
            write_release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert observed_models == [bound]
    assert output_path.read_bytes() == b"encoded recording"


@pytest.mark.parametrize("failure_stage", ["construction", "start", "cancellation"])
def test_streaming_start_failure_keeps_file_fallback_even_if_cleanup_fails(
    monkeypatch, failure_stage
):
    from src.provider.provider_config import provider_manager

    bound = recording_model()
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    monkeypatch.setattr(
        send_audio, "prefetch_request_context", AsyncMock(return_value=None)
    )
    provider = Mock()
    provider.warm_transport = AsyncMock(return_value=None)
    monkeypatch.setattr(send_audio, "prepare_provider_runtime", lambda _: provider)
    session = Mock()
    failure = (
        asyncio.CancelledError()
        if failure_stage == "cancellation"
        else RuntimeError("start failed")
    )
    session.start = AsyncMock(side_effect=failure)
    session.cancel = AsyncMock(side_effect=RuntimeError("cleanup failed"))
    factory = (
        Mock(side_effect=RuntimeError("constructor failed"))
        if failure_stage == "construction"
        else Mock(return_value=session)
    )
    monkeypatch.setattr(send_audio, "_create_streaming_session", factory)
    monkeypatch.setattr(send_audio, "log_exception", Mock())
    for name in (
        "active_context_prefetch_task",
        "active_polish_warmup_task",
        "active_asr_warmup_task",
    ):
        monkeypatch.setattr(Cosmic, name, None)

    async def scenario():
        try:
            if failure_stage == "cancellation":
                with pytest.raises(asyncio.CancelledError):
                    await send_audio._open_recording_session("task", 1.0, Mock())
            else:
                model, streaming = await send_audio._open_recording_session(
                    "task", 1.0, Mock()
                )
                assert model is bound
                assert streaming is None
            if failure_stage != "construction":
                session.cancel.assert_awaited_once()
        finally:
            await asyncio.gather(
                *[
                    task
                    for task in (
                        Cosmic.active_context_prefetch_task,
                        Cosmic.active_polish_warmup_task,
                        Cosmic.active_asr_warmup_task,
                    )
                    if task is not None
                ]
            )

    asyncio.run(scenario())
