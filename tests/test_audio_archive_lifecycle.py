import asyncio
import io
import threading
import time
from dataclasses import replace
from unittest.mock import ANY, AsyncMock, Mock

import numpy as np
import pytest

from src.audio import collection, recording_archive, send_audio
from src.audio import upload as audio_upload
from src.audio.events import (
    AudioChunk,
    RecordingCancelled,
    RecordingFinished,
    RecordingOptions,
    RecordingStarted,
)
from src.infra.config import config as Config
from src.pipeline.dictation import DictationTask
from src.pipeline.transcription_state import TranscriptionTaskMachine
from src.provider.domain import InputMode, ModelRef, ResolvedModel
from src.provider.provider_settings import get_resolved_model
from src.transcribe import live
from src.transcribe.events import RecordingMode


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
    channels, monkeypatch, tmp_path, cancel_stage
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
        monkeypatch.setattr(channels, "queue_out", asyncio.Queue(), raising=False)

        monkeypatch.setattr(send_audio, "get_tsf_speech_tip_bridge", lambda: Mock())
        monkeypatch.setattr(
            send_audio,
            "gather_audio_once",
            AsyncMock(
                return_value=collection.CapturedRecording(
                    audio=np.zeros((48000, 1), dtype=np.float32),
                    duration=1.0,
                    started_at=now - 1,
                    stopped_at=now,
                    finish_received_at=now,
                    model=bound,
                    options=RecordingOptions(False),
                )
            ),
        )
        monkeypatch.setattr(
            audio_upload, "preprocess_audio", lambda audio: (audio, 48000)
        )
        monkeypatch.setattr(audio_upload, "make_audio_payload", payload)
        monkeypatch.setattr(recording_archive, "write_recording_archive", store)
        submit = AsyncMock(return_value=True)
        monkeypatch.setattr(send_audio, "_submit_payload", submit)
        job = channels.dictation.claim(RecordingMode.POLISH)
        assert job
        task = asyncio.create_task(send_audio.send_audio(channels=channels, job=job))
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

    bound = replace(
        recording_model(),
        input_mode=InputMode.LIVE_AUDIO,
        input_modes=frozenset({InputMode.FILE_UPLOAD, InputMode.LIVE_AUDIO}),
    )
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: bound)
    monkeypatch.setattr(live, "prefetch_request_context", AsyncMock(return_value=None))
    provider = Mock()
    provider.context_capture_policy.return_value = None
    provider.warm_transport = AsyncMock(return_value=None)
    monkeypatch.setattr(live, "prepare_provider_runtime", lambda _: provider)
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
    provider.create_bound_streaming_session = factory
    monkeypatch.setattr(live, "log_exception", Mock())
    machine = TranscriptionTaskMachine(
        DictationTask("task", RecordingMode.POLISH), asyncio.Queue()
    )

    async def scenario():
        try:
            if failure_stage == "cancellation":
                with pytest.raises(asyncio.CancelledError):
                    await live.open_recording_session(1.0, machine)
            else:
                model, streaming = await live.open_recording_session(1.0, machine)
                assert model is bound
                assert streaming is None
            factory.assert_called_once_with(
                bound,
                machine.task_id,
                1.0,
                context=ANY,
                revision_sink=machine.emit_live_revision,
            )
            provider.warm_transport.assert_not_awaited()
            if failure_stage != "construction":
                session.cancel.assert_awaited_once()
        finally:
            await asyncio.gather(
                *[
                    task
                    for task in (
                        machine.job.context_prefetch,
                        machine.job.polish_warmup,
                        machine.job.asr_warmup,
                    )
                    if task is not None
                ]
            )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "outcome", ["finish", "cancel", "overflow", "ready", "late", "reader_cancel"]
)
def test_capture_continues_during_live_handshake(monkeypatch, outcome):
    from src.provider.provider_config import provider_manager

    bound = replace(
        recording_model(),
        input_mode=InputMode.LIVE_AUDIO,
        input_modes=frozenset({InputMode.FILE_UPLOAD, InputMode.LIVE_AUDIO}),
    )
    resolve = Mock(return_value=bound)
    monkeypatch.setattr(provider_manager, "resolve_model", resolve)
    monkeypatch.setattr(live, "prefetch_request_context", AsyncMock(return_value=None))
    monkeypatch.setattr(Config, "threshold", 0.1)
    monkeypatch.setattr(collection, "_MAX_PREVIEW_FRAMES", 16)
    provider = Mock()
    provider.context_capture_policy.return_value = None
    monkeypatch.setattr(live, "prepare_provider_runtime", lambda _: provider)
    session = AsyncMock()
    provider.create_bound_streaming_session.return_value = session
    copy = AsyncMock()
    copy.close.return_value = None
    monkeypatch.setattr(collection, "RecordingCopy", Mock(return_value=copy))

    async def scenario():
        entered, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        written, forwarded, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def start():
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                if outcome != "late":
                    raise
                await release.wait()

        session.start.side_effect = start
        session.cancel.side_effect = closed.set
        session.send_audio.side_effect = lambda _: forwarded.set()
        copy.write.side_effect = lambda _: written.set()
        job = DictationTask("held", RecordingMode.POLISH)
        machine = TranscriptionTaskMachine(job, asyncio.Queue())
        queue = job.audio_events
        queue.put_nowait(RecordingStarted("held", 0.0, RecordingOptions(False)))
        reader = asyncio.create_task(collection.gather_audio_once(machine))
        frames = np.arange(32, dtype=np.float32).reshape(-1, 1)
        count = 4 if outcome == "overflow" else 2
        try:
            async with asyncio.timeout(2):
                await entered.wait()
                resolve.return_value = recording_model()
                for index in range(count):
                    written.clear()
                    block = frames[index * 8 : index * 8 + 8]
                    queue.put_nowait(AudioChunk("held", 1 + index, block))
                    await written.wait()
                session.send_audio.assert_not_awaited()
                if outcome == "overflow":
                    await cancelled.wait()
                elif outcome == "ready":
                    release.set()
                    await forwarded.wait()
                elif outcome == "reader_cancel":
                    reader.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await reader
                    await closed.wait()
                    session.cancel.assert_awaited_once()
                    copy.discard.assert_awaited_once()
                    return
                end = RecordingCancelled if outcome == "cancel" else RecordingFinished
                queue.put_nowait(end("held", 5.0))
                result = await reader
                assert result.model is bound
                resolve.assert_called_once_with()
                assert result.cancelled == (outcome == "cancel")
                if not result.cancelled:
                    np.testing.assert_array_equal(result.audio, frames[: count * 8])
                if outcome == "ready":
                    assert result.streaming_session is session
                    sent = [call.args[0] for call in session.send_audio.await_args_list]
                    np.testing.assert_array_equal(np.concatenate(sent), result.audio)
                    session.cancel.assert_not_awaited()
                else:
                    assert result.streaming_session is None
                    assert cancelled.is_set()
                    release.set()
                    await closed.wait()
                    session.cancel.assert_awaited_once()
                    session.send_audio.assert_not_awaited()
        finally:
            release.set()
            if not reader.done():
                reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    asyncio.run(scenario())


def test_preparation_reuses_model_only_while_adapter_and_mode_match(monkeypatch):
    from src.transcribe import api

    make_provider = Mock(side_effect=lambda _kind: Mock())
    monkeypatch.setattr(api, "make_provider", make_provider)
    monkeypatch.setattr(api, "_PREPARED_PROVIDER", None)
    monkeypatch.setattr(api, "_PREPARED_RUNTIME_KEY", None)
    original = recording_model()
    first = api.prepare_provider_runtime(original)
    assert api.prepare_provider_runtime(original) is first
    swapped = replace(original, adapter_type="qwen-audio")
    second = api.prepare_provider_runtime(swapped)
    assert second is not first
    realtime = replace(
        swapped, input_mode=InputMode.LIVE_AUDIO, input_modes=frozenset(InputMode)
    )
    third = api.prepare_provider_runtime(realtime)
    assert third is not second and make_provider.call_count == 3
