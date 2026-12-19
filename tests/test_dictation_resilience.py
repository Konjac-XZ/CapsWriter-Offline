"""Pressure and cancellation checks without devices or external providers."""

import asyncio
import io
import mmap
import threading
import wave
from functools import wraps
from tempfile import SpooledTemporaryFile
from typing import cast
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from src.audio import collection, media_process, pcm_store
from src.audio.events import RecordingOptions, RecordingStarted
from src.pipeline import type_result
from src.pipeline.channels import TranscriptQueue
from src.pipeline.dictation import DictationTask
from src.provider.domain import (
    RevisionStability,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.transcribe.events import (
    RecordingMode,
    TranscriptionFinalEvent,
    TranscriptionRevisionEvent,
)
from src.transcribe.oaipro import transport
from src.provider.domain import TranscriptionRequest
from src.transcribe.openai import openai_transcribe_audio as encoding
from src.transcribe.qwen_audio.sdk_worker import RecognitionWorker
from src.transcribe.streaming import send_frame


def run_async(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        asyncio.run(fn(*args, **kwargs))

    return wrapped


@run_async
async def test_encoder_timeout_reaps_and_uses_wav(monkeypatch):
    class Process:
        returncode = None
        reaped = False

        def __init__(self):
            self.killed = asyncio.Event()

        async def communicate(self, *, input):
            await self.killed.wait()
            return b"", b""

        def kill(self):
            self.killed.set()

        async def wait(self):
            self.reaped = True
            return -9

    process = Process()
    monkeypatch.setattr(media_process, "MEDIA_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(encoding, "_ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(encoding, "_use_mp3_upload", lambda: True)
    monkeypatch.setattr(encoding, "_get_target_sample_rate", lambda: 48000)
    monkeypatch.setattr(encoding, "_force_mono", lambda: True)
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(encoding.asp, "create_subprocess_exec", spawn)
    # Inject bytes rather than real streams into the same timeout/kill path.
    original = encoding.communicate_media
    monkeypatch.setattr(
        encoding, "communicate_media", lambda proc, _: original(proc, b"x")
    )
    audio = np.ones((100, 1), dtype=np.float32)
    result, mime, *_ = await asyncio.wait_for(
        encoding.make_audio_payload(audio, 48000), 2
    )
    assert result.read(4) == b"RIFF" and mime == "audio/wav"
    assert process.killed.is_set() and process.reaped
    spawn.assert_awaited_once()


@run_async
async def test_stalled_preview_preserves_raw_input(monkeypatch):
    monkeypatch.setattr(collection, "_MAX_PREVIEW_FRAMES", 16)
    job = DictationTask("voice", RecordingMode.POLISH)
    recording = collection._RecordingBuffer(
        job, RecordingStarted("voice", 1, RecordingOptions(False))
    )
    stream = AsyncMock()
    gate = asyncio.Event()

    async def blocked(_):
        await gate.wait()

    stream.send_audio.side_effect = blocked
    recording.stream = stream
    recording.copy = AsyncMock()
    data = np.ones((8, 1), dtype=np.float32)
    async with asyncio.timeout(1):
        for _ in range(10):
            await recording.append(data)
        await recording.flush()
    assert recording.stream is None
    stream.cancel.assert_awaited_once()
    assert recording.copy.write.await_count == 10
    assert (await recording.buffer.samples(1)).tobytes() == data.tobytes() * 10


@pytest.mark.parametrize("disk_failure", [False, True])
@run_async
async def test_spilled_audio_survives_store_close(monkeypatch, disk_failure):
    monkeypatch.setattr(pcm_store, "_MEMORY_LIMIT", 64)
    store = pcm_store.PcmStore()
    if disk_failure:
        monkeypatch.setattr(
            pcm_store.tempfile, "TemporaryFile", Mock(side_effect=OSError)
        )
    audio = np.arange(256, dtype=np.float32).reshape(-1, 2)
    try:
        for chunk in np.split(audio, 16):
            await store.append(chunk)
        samples = await store.samples(2)
        assert (store._file is None) is disk_failure
    finally:
        store.close()
    np.testing.assert_array_equal(samples, audio)


@run_async
async def test_socket_send_has_its_own_deadline():
    socket = AsyncMock()

    async def blocked(_):
        await asyncio.Event().wait()

    socket.send.side_effect = blocked
    with pytest.raises(TimeoutError):
        await send_frame(socket, b"frame", timeout=0.01)


@run_async
async def test_previews_never_delay_a_queued_terminal():
    queue = TranscriptQueue()
    for index in range(1000):
        queue.put_nowait(
            TranscriptionRevisionEvent(
                "job",
                revision=TranscriptionRevision(
                    str(index), RevisionStability.REVISABLE, 1
                ),
            )
        )
    assert queue.qsize() <= 4
    terminal = TranscriptionFinalEvent(
        "job", text="done", timing=TranscriptionTiming(1, 2, 3)
    )
    queue.put_nowait(terminal)
    while isinstance(event := queue.get_nowait(), TranscriptionRevisionEvent):
        assert queue.superseded(event)
        queue.task_done()
    assert event is terminal
    queue.task_done()
    await asyncio.wait_for(queue.join(), 1)


@run_async
@pytest.mark.parametrize("stage", ["start", "send_pcm", "finish"])
@pytest.mark.parametrize("expire", [False, True])
async def test_file_session_closes_on_interruption(monkeypatch, stage, expire):
    session = AsyncMock()
    started = asyncio.Event()

    async def stall(*args):
        started.set()
        await asyncio.Event().wait()

    getattr(session, stage).side_effect = stall
    monkeypatch.setattr(
        transport, "_file_timeout_seconds", lambda _: 0.1 if expire else 5
    )
    monkeypatch.setattr(transport, "OAIProStreamingSession", Mock(return_value=session))
    prepared = []
    original = transport._prepare_pcm

    async def prepare(payload, stack):
        pcm = await original(payload, stack)
        prepared.append(pcm)
        return pcm

    monkeypatch.setattr(transport, "_prepare_pcm", prepare)
    monkeypatch.setattr(transport, "_PCM_MEMORY_LIMIT", 256)
    payload = io.BytesIO()
    with wave.open(payload, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(150000))
    payload.seek(5)
    request = SimpleNamespace(
        task_id="a",
        time_start=1,
        extensions={},
        revision_sink=None,
        model=SimpleNamespace(upstream_model="fake"),
        payload_buf=payload,
        payload_mime="audio/wav",
    )
    task = asyncio.create_task(
        transport.transcribe_file(cast(TranscriptionRequest, request))
    )
    await asyncio.wait_for(started.wait(), 1)
    if expire:
        result = await asyncio.wait_for(task, 2)
        assert result.failure is not None and result.failure.code.value == "timed_out"
    else:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    session.cancel.assert_awaited_once()
    assert payload.tell() == 5
    assert len(prepared) == 1
    assert isinstance(prepared[0], mmap.mmap) and prepared[0].closed
    if stage == "finish":
        assert [len(call.args[0]) for call in session.send_pcm.await_args_list] == [
            65536,
            65536,
            18928,
        ]


@run_async
async def test_oaipro_cancel_joins_wav_worker_before_closing_spool(monkeypatch):
    from contextlib import ExitStack

    ready = threading.Event()
    outputs = []

    def worker(payload, output, stop):
        outputs.append(output)
        output.rollover()
        ready.set()
        assert stop.wait(2)
        assert not output.closed

    monkeypatch.setattr(transport, "_prepare_wav", worker)
    with ExitStack() as stack:
        task = asyncio.create_task(transport._prepare_pcm(b"RIFF0000WAVE", stack))
        assert await asyncio.to_thread(ready.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert outputs[0].closed


@run_async
async def test_oaipro_double_cancel_reaps_ffmpeg_before_spool_close(monkeypatch):
    started, killed, drain = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Decoder:
        output: SpooledTemporaryFile[bytes]
        returncode = None
        stdout = None
        stderr = asyncio.StreamReader()
        stdin = Mock()
        reaped = False

        def kill(self):
            killed.set()

        async def wait(self):
            assert not self.output.closed
            self.reaped = True
            return -9

    process = Decoder()

    async def stall():
        started.set()
        await drain.wait()
        raise BrokenPipeError

    async def spawn(*args, **kwargs):
        process.output = kwargs["stdout"]
        process.output.rollover()
        process.stdin.drain = stall
        process.stderr.feed_data(b"bad frames" * 1000)
        process.stderr.feed_eof()
        return process

    monkeypatch.setattr(transport.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(transport.asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(transport.prepare_audio_payload(bytes(200000)))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    await asyncio.wait_for(killed.wait(), 1)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and not process.output.closed
    drain.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert process.reaped and process.output.closed
    assert process.stderr.at_eof()
    assert len(process.stdin.write.call_args.args[0]) <= 65536


@run_async
async def test_oaipro_frames_span_chunk_boundaries_without_growing_buffer(monkeypatch):
    session = transport.OAIProStreamingSession("file", 1.0, model="fake")
    session._websocket = object()
    session._chunk_bytes = 4096
    sent = bytearray()

    async def collect(frame):
        assert len(session._audio_buffer) <= 4096
        assert len(frame) == 4096
        sent.extend(frame)

    monkeypatch.setattr(session, "_send_frame", collect)
    pcm = bytes(range(256)) * 600 + b"tail"
    for block in (pcm[:9], pcm[9:14], memoryview(pcm)[14:]):
        await session.send_pcm(block)
    assert sent + session._audio_buffer == pcm
    assert len(session._audio_buffer) < 4096


@run_async
async def test_late_sdk_start_is_stopped_after_cancel():
    started, release, stopped = threading.Event(), threading.Event(), threading.Event()

    def start():
        started.set()
        assert release.wait(3)

    sdk = SimpleNamespace(start=start, stop=stopped.set)
    worker = RecognitionWorker()
    task = asyncio.create_task(worker.start(sdk, 2))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not stopped.is_set()
    finally:
        release.set()
    assert await asyncio.to_thread(stopped.wait, 1)


@run_async
async def test_typing_stops_on_focus_change(monkeypatch):
    monkeypatch.setattr(type_result.Config, "paste", False)
    writes = []
    monkeypatch.setattr(type_result.keyboard, "write", writes.append)
    with pytest.raises(type_result.PartialInputError):
        await type_result.type_result("字" * 100, allow_input=lambda: not writes)
    assert writes == ["字" * 16]


@run_async
async def test_pcm_conversion_has_bounded_chunks():
    data = np.ones((48000 * 60, 1), dtype=np.float32)
    total = 0
    async for chunk in encoding._pcm_chunks(data):
        assert len(chunk) <= 65536 * 4
        total += len(chunk)
    assert total == data.nbytes
