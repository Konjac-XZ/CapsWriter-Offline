import asyncio
import io
import json
import logging
import time
from queue import Queue
from types import SimpleNamespace
from typing import Any

import dashscope
import numpy as np
import pytest

from src.audio import collection, recording_archive
from src.audio import upload as audio_upload
from src.audio.events import RecordingOptions
from src.provider.domain import (
    FailureCode,
    TranscriptionOutcome,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.transcribe.events import RecordingMode
from src.transcribe.providers import QwenAudioProvider
from src.transcribe.qwen_audio import qwen_audio_transcribe_sdk as streaming
from src.transcribe.streaming import StreamingTranscriptionSession


class FakeResult:
    def __init__(self, sentence=None, message=""):
        self._sentence = sentence or {}
        self.message = message

    def get_sentence(self):
        return self._sentence


class FakeRecognition:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.callback = kwargs["callback"]
        self.start_kwargs = None
        self.frames = []
        self.stopped = False
        self.stop_hook = None
        self.__class__.instances.append(self)

    def start(self, **kwargs):
        self.start_kwargs = kwargs
        self.callback.on_open()

    def send_audio_frame(self, frame):
        self.frames.append(bytes(frame))

    def stop(self):
        self.stopped = True
        if self.stop_hook:
            self.stop_hook(self.callback)
        self.callback.on_complete()
        self.callback.on_close()

    def get_last_request_id(self):
        return "req-stream"

    def get_first_package_delay(self):
        return 42

    def get_last_package_delay(self):
        return 84


def _configure_streaming(monkeypatch):
    FakeRecognition.instances.clear()
    monkeypatch.setattr(streaming, "get_api_key", lambda: "sk-test")
    monkeypatch.setattr(
        streaming,
        "get_realtime_url",
        lambda: "wss://ws-test.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference",
    )
    monkeypatch.setattr(
        streaming,
        "get_realtime_model",
        lambda: "qwen-audio-3.0-asr-flash-streaming",
    )
    monkeypatch.setattr(streaming, "get_realtime_format", lambda: "pcm")
    monkeypatch.setattr(streaming, "get_realtime_sample_rate", lambda: 16000)
    monkeypatch.setattr(streaming, "get_realtime_chunk_ms", lambda: 100)
    monkeypatch.setattr(streaming, "get_realtime_timeout_seconds", lambda: 1.0)
    monkeypatch.setattr(streaming, "get_workspace_id", lambda: "ws-test")
    monkeypatch.setattr(streaming, "should_log_request_payload", lambda: False)
    monkeypatch.setattr(streaming, "should_emit_realtime_deltas", lambda: True)
    monkeypatch.setattr(
        streaming,
        "build_recognition_options",
        lambda: {
            "language_hints": ["zh", "en"],
            "vocabulary": {"QEMU": 4},
            "semantic_punctuation_enabled": False,
            "max_sentence_silence": 1300,
            "multi_threshold_mode_enabled": False,
            "heartbeat": False,
        },
    )


def test_realtime_url_prefers_explicit_then_workspace_then_public(monkeypatch):
    values: dict[str, Any] = {
        "realtime_url": "wss://override.example/inference/",
        "workspace_id": "ws-test",
        "region": "cn-beijing",
    }
    monkeypatch.setattr(
        streaming,
        "ps_get_str",
        lambda key, **kwargs: values.get(key, kwargs.get("default")),
    )
    assert streaming.get_realtime_url() == "wss://override.example/inference"

    values["realtime_url"] = None
    assert streaming.get_realtime_url() == (
        "wss://ws-test.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference"
    )

    values["workspace_id"] = None
    values["region"] = "singapore"
    assert streaming.get_realtime_url() == (
        "wss://dashscope-intl.aliyuncs.com/api-ws/v1/inference"
    )


def test_provider_streaming_support_follows_realtime_switch(monkeypatch):
    monkeypatch.setattr(streaming, "should_use_realtime", lambda: True)
    assert QwenAudioProvider().supports_streaming_input() is True

    monkeypatch.setattr(streaming, "should_use_realtime", lambda: False)
    assert QwenAudioProvider().supports_streaming_input() is False


@pytest.mark.parametrize(
    "mode", ["ready", "timeout", "unavailable", "cancelled", "disabled"]
)
def test_task_context_is_shared_by_stream_and_file_fallback(monkeypatch, mode):
    from src.pipeline.dictation import DictationTask
    from src.pipeline.transcription_state import TranscriptionTaskMachine
    from src.polish import llm_polish
    from src.provider.domain import InputMode, ModelRef, ResolvedModel
    from src.provider.provider_config import provider_manager
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from src.transcribe import file_submission, live
    from src.transcribe.contracts import ContextCaptureStatus

    _configure_streaming(monkeypatch)
    monkeypatch.setattr(streaming, "build_recognition_options", lambda *_: {})
    monkeypatch.setattr(streaming, "should_use_asr_context", lambda: True)
    model = ResolvedModel(
        ModelRef("fake", "qwen"),
        "fake",
        "qwen-audio",
        "fake",
        "fake",
        InputMode.LIVE_AUDIO,
        frozenset(InputMode),
        False,
        {
            "asr_context": {
                "enabled": mode != "disabled",
                "history": {"enabled": True},
                "capture_timeout_ms": 20 if mode == "timeout" else 500,
            }
        },
    )
    monkeypatch.setattr(provider_manager, "resolve_model", lambda: model)
    provider = QwenAudioProvider()
    monkeypatch.setattr(live, "prepare_provider_runtime", lambda _: provider)
    monkeypatch.setattr(
        provider,
        "create_prepared_streaming_session",
        lambda request: streaming.QwenAudioStreamingSession.from_request(
            request, recognition_factory=FakeRecognition
        ),
    )
    captured = SimpleNamespace(
        asr_history=["original"],
        captured_textbox_context=None,
        prepared_at=1.0,
        api_key=None,
    )
    calls = []
    gate = asyncio.Event()

    async def prefetch(bound=None):
        calls.append(bound)
        if mode == "timeout" and bound:
            await gate.wait()
        if mode == "cancelled":
            raise asyncio.CancelledError
        return captured if mode != "unavailable" else None

    monkeypatch.setattr(live, "prefetch_request_context", prefetch)
    monkeypatch.setattr(llm_polish, "prefetch_request_context", prefetch)

    async def run():
        job = DictationTask("sample", RecordingMode.POLISH)
        machine = TranscriptionTaskMachine(job, asyncio.Queue())
        _, session = await live.open_recording_session(1.0, machine)
        gate.set()
        assert session is not None
        await session.cancel()
        assert job.polish_warmup is not None
        if mode == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await job.polish_warmup
        else:
            await job.polish_warmup
        assert calls == [model]
        request = AsyncMock(
            return_value=TranscriptionResult.success("ok", TranscriptionTiming(1, 2, 3))
        )
        monkeypatch.setattr(file_submission, "transcribe_audio", request)
        monkeypatch.setattr(
            provider_manager,
            "resolve_model",
            lambda *_: replace(model, input_mode=InputMode.FILE_UPLOAD),
        )
        await file_submission.transcribe_file(
            upload=audio_upload.FileUpload(
                audio=audio_upload.EncodedAudio(b"audio", "audio/wav", 0, 16000, 1),
                started_at=1,
                stopped_at=2,
                finish_received_at=2,
                duration=1,
            ),
            resolved_model=model,
            machine=machine,
        )
        assert request.await_args is not None
        context = request.await_args.kwargs["context"]
        assert calls == [model]
        if mode in ("ready", "timeout"):
            assert context.capture_status is ContextCaptureStatus.READY
            assert context.captured_at == captured.prepared_at
            assert "original" in [item.text for item in context.text_items]
        else:
            assert context.capture_status is (
                ContextCaptureStatus.DISABLED
                if mode == "disabled"
                else ContextCaptureStatus.UNAVAILABLE
            )
        assert ("original" in repr(FakeRecognition.instances[0].start_kwargs)) == (
            mode == "ready"
        )

    asyncio.run(run())


def test_missing_projection_does_not_recapture_expired_snapshot(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from src.transcribe.contracts import ContextCaptureStatus, RecognitionContext
    from src.provider.domain import StreamingTranscriptionRequest

    _configure_streaming(monkeypatch)
    request = Mock(spec=StreamingTranscriptionRequest)
    request.context = RecognitionContext(capture_status=ContextCaptureStatus.TIMED_OUT)
    capture = AsyncMock(return_value=None)
    monkeypatch.setattr(
        streaming.QwenAudioStreamingSession, "_capture_request_context", capture
    )

    async def run():
        session = streaming.QwenAudioStreamingSession(
            "task", 1.0, recognition_factory=FakeRecognition, prepared_request=request
        )
        await session.start()
        await session.cancel()
        capture.assert_not_awaited()
        assert session._context_timed_out

    asyncio.run(run())


def test_polish_does_not_recapture_after_unavailable_task_snapshot(monkeypatch):
    from src.polish import llm_polish
    from unittest.mock import AsyncMock

    recapture = AsyncMock(return_value=None)
    monkeypatch.setattr(llm_polish, "should_polish_text", lambda _: True)
    monkeypatch.setattr(llm_polish, "prefetch_polish_request_context", recapture)

    async def run():
        unavailable = asyncio.create_task(asyncio.sleep(0))
        assert (
            await llm_polish.polish_text("raw", prepared_context=unavailable) == "raw"
        )
        recapture.assert_not_awaited()

    asyncio.run(run())


def test_sdk_start_passes_context_hotwords_and_official_model(monkeypatch):
    _configure_streaming(monkeypatch)
    request_context = SimpleNamespace(asr_history=["上一条输入"])

    async def fake_capture(self):
        return request_context

    monkeypatch.setattr(
        streaming.QwenAudioStreamingSession,
        "_capture_request_context",
        fake_capture,
    )
    monkeypatch.setattr(
        streaming,
        "build_asr_context_messages",
        lambda context: [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": context.asr_history[0]}],
            }
        ],
    )

    async def run_case():
        session = streaming.QwenAudioStreamingSession(
            "task",
            1.0,
            recognition_factory=FakeRecognition,
        )
        await session.start()
        await session.cancel()

    asyncio.run(run_case())

    recognition = FakeRecognition.instances[0]
    assert recognition.kwargs["model"] == "qwen-audio-3.0-asr-flash-streaming"
    assert recognition.kwargs["format"] == "pcm"
    assert recognition.kwargs["sample_rate"] == 16000
    assert recognition.kwargs["workspace"] == "ws-test"
    assert recognition.kwargs["api_key"] == "sk-test"
    assert recognition.kwargs["vocabulary"] == {"QEMU": 4}
    assert recognition.kwargs["language_hints"] == ["zh", "en"]
    assert recognition.start_kwargs == {
        "raw_input": {
            "context": [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "上一条输入"}],
                }
            ]
        }
    }
    assert dashscope.base_websocket_api_url == (
        "wss://ws-test.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference"
    )


def test_start_factory_failure_consumes_callback_pump(monkeypatch):
    _configure_streaming(monkeypatch)

    async def fake_capture(self):
        return None

    def broken_factory(**_kwargs):
        raise RuntimeError("factory failed")

    monkeypatch.setattr(
        streaming.QwenAudioStreamingSession,
        "_capture_request_context",
        fake_capture,
    )

    async def run_case():
        session = streaming.QwenAudioStreamingSession(
            "task", 1.0, recognition_factory=broken_factory
        )
        with pytest.raises(RuntimeError, match="factory failed"):
            await session.start()
        assert session._callback_pump is None

    asyncio.run(run_case())


def test_pcm_is_coalesced_to_100ms_and_tail_is_flushed(channels, monkeypatch):
    _configure_streaming(monkeypatch)

    async def fake_capture(self):
        return None

    monkeypatch.setattr(
        streaming.QwenAudioStreamingSession,
        "_capture_request_context",
        fake_capture,
    )

    async def run_case():
        channels.queue_out = asyncio.Queue()
        session = streaming.QwenAudioStreamingSession(
            "task",
            1.0,
            recognition_factory=FakeRecognition,
        )
        await session.start()
        half_chunk = np.full((2400, 2), 0.25, dtype=np.float32)
        await session.send_audio(half_chunk)
        assert FakeRecognition.instances[0].frames == []
        await session.send_audio(half_chunk)
        # Filtering retains a short tail until more samples or finish arrives.
        assert FakeRecognition.instances[0].frames == []
        await session.send_audio(np.full((1200, 1), 0.25, dtype=np.float32))
        return await session.finish()

    result = asyncio.run(run_case())

    recognition = FakeRecognition.instances[0]
    assert [len(frame) for frame in recognition.frames] == [3200, 800]
    assert recognition.stopped is True
    assert result.outcome is TranscriptionOutcome.EMPTY
    assert result.transport["audio_bytes_sent"] == 4000


def test_sdk_audio_backlog_triggers_file_fallback(monkeypatch):
    _configure_streaming(monkeypatch)
    monkeypatch.setattr(streaming, "should_use_asr_context", lambda: False)

    async def scenario():
        session = streaming.QwenAudioStreamingSession(
            "task", 1.0, recognition_factory=FakeRecognition
        )
        await session.start()
        sdk = FakeRecognition.instances[0]
        sdk._stream_data = Queue()
        for _ in range(40):
            sdk._stream_data.put(b"backlogged")
        with pytest.raises(BufferError, match="audio queue"):
            await session.send_audio(np.zeros((9600, 1), dtype=np.float32))
        assert sdk.stopped and not sdk.frames
        assert session._callback_pump is None

    asyncio.run(scenario())


def test_bounded_sdk_queue_cannot_block_sender_when_full():
    queue = Queue(maxsize=1)
    sdk = SimpleNamespace(_stream_data=queue)
    streaming.check_audio_backlog(sdk, 3200, 16000)
    queue.put_nowait(b"data")
    with pytest.raises(BufferError, match="full"):
        streaming.check_audio_backlog(sdk, 3200, 16000)


def test_unknown_sdk_queue_is_left_alone():
    class AlternateQueue:
        def qsize(self):
            pytest.fail("must not call unknown SDK internals")

    streaming.check_audio_backlog(SimpleNamespace(_stream_data=AlternateQueue()), 1, 1)
    streaming.check_audio_backlog(object(), 1, 1)


def test_callback_burst_coalesces_partials_but_preserves_final_sentence():
    async def scenario():
        inbox = streaming.CallbackInbox()
        for i in range(1000):
            inbox.post("sentence", {"sentence_id": 2, "text": str(i)})
        inbox.post("sentence", {"sentence_id": 2, "text": "final", "end_time": 42})
        inbox.post("complete", None)
        inbox.close(discard=False)
        items = []
        while (item := await inbox.get()) is not None:
            items.append(item)
        assert items == [
            ("sentence", {"sentence_id": 2, "text": "999"}),
            ("sentence", {"sentence_id": 2, "text": "final", "end_time": 42}),
            ("complete", None),
        ]

    asyncio.run(scenario())


def test_callback_overflow_cannot_produce_partial_success(monkeypatch):
    _configure_streaming(monkeypatch)
    monkeypatch.setattr(streaming, "should_use_asr_context", lambda: False)

    async def scenario():
        session = streaming.QwenAudioStreamingSession(
            "task", 1.0, recognition_factory=FakeRecognition
        )
        await session.start()
        callback = FakeRecognition.instances[0].callback
        for i in range(150):
            callback.on_event(
                FakeResult({"sentence_id": i, "text": "final", "end_time": 1})
            )
        result = await session.finish()
        assert result.outcome is TranscriptionOutcome.FAILURE
        assert not result.text
        assert session._callback_pump is None

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [True, False])
def test_slow_revision_sink_does_not_block_cancel_or_finish(monkeypatch, cancel):
    _configure_streaming(monkeypatch)
    monkeypatch.setattr(streaming, "should_use_asr_context", lambda: False)
    monkeypatch.setattr(streaming, "get_realtime_timeout_seconds", lambda: 0.15)

    async def scenario():
        entered = asyncio.Event()
        exited = asyncio.Event()

        async def sink(_revision):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                exited.set()

        session = streaming.QwenAudioStreamingSession(
            "task", 1.0, recognition_factory=FakeRecognition, revision_sink=sink
        )
        await session.start()
        sdk = FakeRecognition.instances[0]
        sdk.callback.on_event(FakeResult({"sentence_id": 1, "text": "draft"}))
        async with asyncio.timeout(2):
            await entered.wait()
            if cancel:
                await session.cancel()
            else:
                result = await session.finish()
                assert result.outcome is TranscriptionOutcome.FAILURE
            await exited.wait()
        assert sdk.stopped
        assert session._callback_pump is None

    asyncio.run(scenario())


def test_sdk_callbacks_replace_partial_text_and_accumulate_sentences(monkeypatch):
    _configure_streaming(monkeypatch)

    async def fake_capture(self):
        return None

    monkeypatch.setattr(
        streaming.QwenAudioStreamingSession,
        "_capture_request_context",
        fake_capture,
    )

    def stop_hook(callback):
        callback.on_event(
            FakeResult({"sentence_id": 1, "text": "Hel", "end_time": None})
        )
        callback.on_event(
            FakeResult({"sentence_id": 1, "text": "Hello", "end_time": 500})
        )
        callback.on_event(
            FakeResult(
                {"sentence_id": 1, "text": "must not revise final", "end_time": 600}
            )
        )
        callback.on_event(
            FakeResult({"sentence_id": 0, "text": "ignored", "heartbeat": True})
        )
        callback.on_event(
            FakeResult({"sentence_id": 2, "text": "world", "end_time": 900})
        )

    async def run_case():
        revisions = []

        async def revision_sink(revision):
            revisions.append(revision.text)

        session = streaming.QwenAudioStreamingSession(
            "task",
            1.0,
            recognition_factory=FakeRecognition,
            revision_sink=revision_sink,
        )
        await session.start()
        FakeRecognition.instances[0].stop_hook = stop_hook
        result = await session.finish()
        return result, revisions

    result, deltas = asyncio.run(run_case())

    assert result.text == "Hello world"
    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert deltas == ["Hel", "Hello", "Hello world"]
    assert result.transport["emitted_deltas"] is True
    assert result.transport["request_id"] == "req-stream"
    assert result.transport["first_package_delay_ms"] == 42
    assert result.transport["last_package_delay_ms"] == 84


def test_context_capture_timeout_does_not_delay_stream_start(monkeypatch):
    _configure_streaming(monkeypatch)
    monkeypatch.setattr(streaming, "should_use_asr_context", lambda: True)
    monkeypatch.setattr(
        streaming,
        "get_asr_context_capture_timeout_seconds",
        lambda: 0.01,
    )

    retired = asyncio.Event()

    async def slow_capture():
        try:
            await asyncio.sleep(1)
            return SimpleNamespace(asr_history=["too late"])
        finally:
            retired.set()

    monkeypatch.setattr(
        "src.polish.llm_polish.prefetch_request_context",
        slow_capture,
    )

    async def run_case():
        session = streaming.QwenAudioStreamingSession(
            "task",
            1.0,
            recognition_factory=FakeRecognition,
        )
        started = time.monotonic()
        await session.start()
        elapsed = time.monotonic() - started
        timed_out = session._context_timed_out
        await session.cancel()
        await asyncio.sleep(0)
        assert retired.is_set()
        return elapsed, timed_out

    elapsed, timed_out = asyncio.run(run_case())

    assert elapsed < 0.2
    assert timed_out is True
    assert FakeRecognition.instances[0].start_kwargs == {}


def test_debug_config_keeps_context_and_hotwords_but_omits_secrets_and_audio(
    monkeypatch,
    caplog,
):
    _configure_streaming(monkeypatch)
    monkeypatch.setattr(streaming, "get_api_key", lambda: "sk-never-log-this")
    monkeypatch.setattr(streaming, "should_log_request_payload", lambda: True)
    caplog.set_level(logging.DEBUG, logger="capswriter.transcribe.qwen_audio.streaming")

    async def fake_capture(self):
        return SimpleNamespace(asr_history=["QEMU context"])

    monkeypatch.setattr(
        streaming.QwenAudioStreamingSession,
        "_capture_request_context",
        fake_capture,
    )
    monkeypatch.setattr(
        streaming,
        "build_asr_context_messages",
        lambda _context: [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "QEMU context"}],
            }
        ],
    )

    async def run_case():
        session = streaming.QwenAudioStreamingSession(
            "task",
            1.0,
            recognition_factory=FakeRecognition,
        )
        await session.start()
        await session.send_audio(np.full((4800, 1), 0.25, dtype=np.float32))
        await session.cancel()

    asyncio.run(run_case())

    payload_text = "\n".join(record.getMessage() for record in caplog.records)
    payload = json.loads(payload_text.split(": ", 1)[1])
    assert payload["input"]["context"][0]["content"][0]["text"] == "QEMU context"
    assert payload["parameters"]["vocabulary"] == {"QEMU": 4}
    assert "sk-never-log-this" not in payload_text
    assert "input_audio" not in payload_text
    assert "audio_bytes" not in payload_text
    assert "pcm" in payload_text


def test_sdk_stop_runs_without_blocking_event_loop(channels, monkeypatch):
    _configure_streaming(monkeypatch)

    async def fake_capture(self):
        return None

    monkeypatch.setattr(
        streaming.QwenAudioStreamingSession,
        "_capture_request_context",
        fake_capture,
    )

    async def run_case():
        channels.queue_out = asyncio.Queue()
        session = streaming.QwenAudioStreamingSession(
            "task",
            1.0,
            recognition_factory=FakeRecognition,
        )
        await session.start()
        recognition = FakeRecognition.instances[0]
        original_stop = recognition.stop

        def slow_stop():
            time.sleep(0.05)
            original_stop()

        recognition.stop = slow_stop
        finish_task = asyncio.create_task(session.finish())
        await asyncio.sleep(0.01)
        loop_was_responsive = not finish_task.done()
        await finish_task
        return loop_was_responsive

    assert asyncio.run(run_case()) is True


def test_sdk_error_returns_empty_result_for_http_fallback(monkeypatch):
    _configure_streaming(monkeypatch)

    async def fake_capture(self):
        return None

    monkeypatch.setattr(
        streaming.QwenAudioStreamingSession,
        "_capture_request_context",
        fake_capture,
    )

    async def run_case():
        revisions = []

        async def revision_sink(revision):
            revisions.append(revision.text)

        session = streaming.QwenAudioStreamingSession(
            "task",
            1.0,
            recognition_factory=FakeRecognition,
            revision_sink=revision_sink,
        )
        await session.start()

        def fail_after_partial(callback):
            callback.on_event(
                FakeResult({"sentence_id": 1, "text": "partial", "end_time": None})
            )
            callback.on_error(FakeResult(message="upstream failed"))

        FakeRecognition.instances[0].stop_hook = fail_after_partial
        return await session.finish(), revisions

    result, revisions = asyncio.run(run_case())

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.code is FailureCode.PROVIDER_ERROR
    assert revisions == ["partial"]


def test_sdk_stop_timeout_returns_empty_result_for_http_fallback(monkeypatch):
    _configure_streaming(monkeypatch)
    monkeypatch.setattr(streaming, "get_realtime_timeout_seconds", lambda: 0.01)

    async def fake_capture(self):
        return None

    monkeypatch.setattr(
        streaming.QwenAudioStreamingSession,
        "_capture_request_context",
        fake_capture,
    )

    async def run_case():
        session = streaming.QwenAudioStreamingSession(
            "task",
            1.0,
            recognition_factory=FakeRecognition,
        )
        await session.start()
        recognition = FakeRecognition.instances[0]
        original_stop = recognition.stop

        def slow_stop():
            time.sleep(0.05)
            original_stop()

        recognition.stop = slow_stop
        return await session.finish()

    result = asyncio.run(run_case())

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.code is FailureCode.TIMED_OUT


def test_empty_streaming_result_continues_to_http_upload(
    channels, monkeypatch, tmp_path
):
    monkeypatch.setattr("src.audio.retry_cache.RECORDINGS_DIR", tmp_path)
    from unittest.mock import Mock

    from src.audio import send_audio as send_audio_module
    from src.provider.domain import InputMode, ModelRef, ResolvedModel

    async def fake_gather(_machine):
        now = time.time()
        session = Mock(spec=StreamingTranscriptionSession)
        session.finish.return_value = TranscriptionResult.empty(
            TranscriptionTiming(now, now, now),
            transport={"streaming": True},
        )
        return collection.CapturedRecording(
            audio=np.zeros((4800, 1), dtype=np.float32),
            duration=0.1,
            started_at=now - 0.1,
            stopped_at=now,
            finish_received_at=now,
            streaming_session=session,
            options=RecordingOptions(False),
            model=ResolvedModel(
                ref=ModelRef("qwen", "flash"),
                provider_name="qwen",
                adapter_type="qwen-audio",
                model_name="flash",
                incremental_output=False,
                input_modes=frozenset({InputMode.LIVE_AUDIO, InputMode.FILE_UPLOAD}),
                upstream_model="qwen-flash",
                input_mode=InputMode.LIVE_AUDIO,
                settings={},
            ),
        )

    uploaded = []
    errors = []

    async def fake_submit(**kwargs):
        uploaded.append(kwargs)
        return await kwargs["machine"].emit_result(
            TranscriptionResult.success("ok", TranscriptionTiming(1, 2, 3))
        )

    monkeypatch.setattr(send_audio_module, "gather_audio_once", fake_gather)
    monkeypatch.setattr(
        recording_archive, "write_recording_archive", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        audio_upload,
        "preprocess_audio",
        lambda audio: (audio, 16000),
    )
    monkeypatch.setattr(
        audio_upload,
        "make_audio_payload",
        lambda *_args: asyncio.sleep(
            0,
            result=(io.BytesIO(b"http-audio"), "audio/wav", 0.0, 16000, 1),
        ),
    )
    monkeypatch.setattr(send_audio_module, "_submit_payload", fake_submit)
    # This test exercises live-to-file fallback; VAD behavior has separate coverage.
    monkeypatch.setattr(
        "src.audio.silence.speech_probabilities",
        lambda audio: [1.0] * ((len(audio) + 511) // 512),
    )
    monkeypatch.setattr(
        send_audio_module,
        "log_exception",
        lambda _logger, _level, _event, _message, exc, **_fields: errors.append(exc),
    )
    channels.queue_out = asyncio.Queue()

    job = channels.dictation.claim(RecordingMode.POLISH)
    assert job
    asyncio.run(send_audio_module.send_audio(channels=channels, job=job))

    assert errors == []
    assert len(uploaded) == 1
    assert uploaded[0]["upload"].audio.mime == "audio/wav"
