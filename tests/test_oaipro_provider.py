from __future__ import annotations

import asyncio
import base64
import io
import json
from types import MappingProxyType
from typing import Any
import wave

import numpy as np

from src.provider.domain import (
    FailureCode,
    InputMode,
    ModelRef,
    ResolvedModel,
    StreamingTranscriptionRequest,
    TranscriptionOutcome,
    TranscriptionRequest,
    TranscriptionRevision,
)
from src.provider.provider_config import ProviderManager
from src.provider.provider_settings import use_resolved_model
from src.transcribe.contracts import HotwordHint, RecognitionContext, RecognitionOptions
from src.transcribe.oaipro import transport
from src.transcribe.providers import (
    OAIProProvider,
    canonical_provider_type,
    make_provider,
)


def _model(
    upstream_model: str,
    mode: InputMode,
    *,
    api_key: str | None = "test-key",
    extra: dict[str, Any] | None = None,
) -> ResolvedModel:
    settings: dict[str, Any] = {
        "base_url": "https://api.oaipro.com/v1",
        "model": upstream_model,
        "realtime_chunk_ms": 200,
        "realtime_emit_deltas": True,
        "realtime_timeout_seconds": 2,
    }
    if api_key is not None:
        settings["api_key"] = api_key
    settings.update(extra or {})
    return ResolvedModel(
        ref=ModelRef("oaipro", upstream_model),
        provider_name="OAIPro",
        adapter_type="oaipro",
        model_name=upstream_model,
        upstream_model=upstream_model,
        input_mode=mode,
        input_modes=frozenset({mode}),
        incremental_output=True,
        settings=MappingProxyType(settings),
    )


class _WebSocket:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = [json.dumps(event) for event in events]
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if not self.events:
            raise RuntimeError("event queue exhausted")
        return self.events.pop(0)

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    async def close(self) -> None:
        self.closed = True


class _BlockingWebSocket(_WebSocket):
    async def recv(self) -> str:
        if self.events:
            return await super().recv()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class _AbortableTransport:
    def __init__(self) -> None:
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True


class _HangingCloseWebSocket(_WebSocket):
    def __init__(self, events: list[dict[str, Any]]) -> None:
        super().__init__(events)
        self.close_started = False
        self.transport = _AbortableTransport()

    async def close(self) -> None:
        self.close_started = True
        await asyncio.Event().wait()


def _successful_events(model: str) -> list[dict[str, Any]]:
    return [
        {"type": "session.created", "session": {"type": "transcription"}},
        {
            "type": "session.updated",
            "session": {"audio": {"input": {"transcription": {"model": model}}}},
        },
        {"type": "conversation.item.done", "item": {"id": "item-a"}},
        {
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": "item-a",
            "delta": "Hello",
        },
        {
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": "item-b",
            "delta": "ignored",
        },
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "item-a",
            "transcript": "Hello, world!",
        },
    ]


def test_provider_registration_alias_and_execution_plan() -> None:
    assert canonical_provider_type("oai-pro") == "oaipro"
    provider = make_provider("oaipro")
    assert isinstance(provider, OAIProProvider)
    model = _model("gpt-transcribe", InputMode.FILE_UPLOAD)
    plan = provider.resolve_execution_plan(model)
    assert plan.adapter_type == "oaipro"
    assert plan.targets[0].provider_slug == "oaipro"
    assert plan.targets[0].profile_id == "oaipro"
    assert provider.supported_input_modes() == {
        InputMode.FILE_UPLOAD,
        InputMode.LIVE_AUDIO,
    }


def test_local_catalog_has_two_single_mode_oaipro_models() -> None:
    manager = ProviderManager()
    models = {
        item["ref"].key: item for item in manager.list_models(include_hidden=True)
    }
    assert models["oaipro/gpt-live-transcribe"]["input_modes"] == {InputMode.LIVE_AUDIO}
    assert models["oaipro/gpt-transcribe"]["input_modes"] == {InputMode.FILE_UPLOAD}
    assert models["openai/gpt-transcribe"]["input_modes"] == {InputMode.FILE_UPLOAD}


def test_realtime_url_always_uses_transcription_intent_without_model() -> None:
    assert transport.build_realtime_url("https://api.oaipro.com/v1") == (
        "wss://api.oaipro.com/v1/realtime?intent=transcription"
    )
    url = transport.build_realtime_url(
        "https://gateway.example/oaipro/v1/realtime?model=wrong&tenant=one"
    )
    assert url == (
        "wss://gateway.example/oaipro/v1/realtime?tenant=one&intent=transcription"
    )
    assert "model=" not in url


def test_session_updates_are_model_specific_and_project_context() -> None:
    projection = {
        "prompt": "Bilingual dictation",
        "keywords": ["CapsWriter"],
        "languages": ["zh-cn", "en"],
    }
    live = transport.build_session_update(
        "gpt-live-transcribe", projection, delay="low"
    )
    file = transport.build_session_update("gpt-transcribe", projection, delay="low")
    live_input = live["session"]["audio"]["input"]
    file_input = file["session"]["audio"]["input"]
    assert live_input["format"] == {"type": "audio/pcm", "rate": 24_000}
    assert live_input["turn_detection"] is None
    assert live_input["transcription"] == {
        "model": "gpt-live-transcribe",
        **projection,
        "delay": "low",
    }
    assert file_input["transcription"] == {
        "model": "gpt-transcribe",
        **projection,
    }


def test_oaipro_profile_filters_invalid_keywords_and_languages() -> None:
    provider = OAIProProvider()
    model = _model("gpt-live-transcribe", InputMode.LIVE_AUDIO)
    extensions = provider.prepare_request_extensions(
        model,
        RecognitionContext(
            background="A bilingual dictation.",
            hotwords=(
                HotwordHint("CapsWriter"),
                HotwordHint("bad\nvalue"),
                HotwordHint("CapsWriter"),
            ),
            language_hints=("zh-cn", "en", "fr"),
        ),
        RecognitionOptions(),
    )
    payload = dict(extensions.backend_projections[0].payload)
    assert payload == {
        "prompt": "A bilingual dictation.",
        "keywords": ["CapsWriter"],
        "languages": ["zh-cn", "en"],
    }
    assert "hotwords" in extensions.backend_projections[0].report.omitted
    assert "language_hints" in extensions.backend_projections[0].report.omitted


def test_oaipro_profile_bounds_prompt_for_session_update() -> None:
    provider = OAIProProvider()
    model = _model("gpt-live-transcribe", InputMode.LIVE_AUDIO)
    extensions = provider.prepare_request_extensions(
        model,
        RecognitionContext(background="x" * 2_000),
        RecognitionOptions(),
    )
    projection = extensions.backend_projections[0]
    assert len(projection.payload["prompt"]) == 1_024
    assert projection.report.truncated == ("background",)


def test_live_session_waits_for_update_chunks_once_commits_once_and_uses_item_ids(
    monkeypatch,
) -> None:
    websocket = _WebSocket(_successful_events("gpt-live-transcribe"))
    connect_call: dict[str, Any] = {}
    revisions: list[TranscriptionRevision] = []

    async def connect(url: str, **kwargs):
        connect_call.update(url=url, **kwargs)
        return websocket

    async def revision_sink(revision: TranscriptionRevision) -> None:
        revisions.append(revision)

    monkeypatch.setattr(transport.websockets, "connect", connect)

    async def run():
        model = _model(
            "gpt-live-transcribe",
            InputMode.LIVE_AUDIO,
            extra={"delay": "low"},
        )
        provider = OAIProProvider()
        session = provider.create_bound_streaming_session(
            model,
            "task-live",
            1.0,
            context=RecognitionContext(
                background="Bilingual dictation",
                hotwords=(HotwordHint("CapsWriter"),),
                language_hints=("zh-cn", "en"),
            ),
            revision_sink=revision_sink,
        )
        await session.start()
        await session.send_audio(np.full((9_600, 2), 0.25, dtype=np.float32))
        return await session.finish()

    result = asyncio.run(run())
    assert connect_call["url"] == (
        "wss://api.oaipro.com/v1/realtime?intent=transcription"
    )
    assert connect_call["extra_headers"] == {"Authorization": "Bearer test-key"}
    assert [message["type"] for message in websocket.sent] == [
        "session.update",
        "input_audio_buffer.append",
        "input_audio_buffer.commit",
    ]
    transcription = websocket.sent[0]["session"]["audio"]["input"]["transcription"]
    assert transcription == {
        "model": "gpt-live-transcribe",
        "prompt": "Bilingual dictation",
        "keywords": ["CapsWriter"],
        "languages": ["zh-cn", "en"],
        "delay": "low",
    }
    assert len(base64.b64decode(websocket.sent[1]["audio"])) == 9_600
    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "Hello, world!"
    assert result.transport["item_id"] == "item-a"
    assert result.transport["provider"] == "oaipro"
    assert revisions[0].text == "Hello"
    assert websocket.closed is True


def test_completed_result_is_not_blocked_by_close_handshake(monkeypatch) -> None:
    websocket = _HangingCloseWebSocket(
        [
            {"type": "session.created", "session": {"type": "transcription"}},
            {"type": "session.updated", "session": {}},
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "item-finished",
                "transcript": "Finished",
            },
        ]
    )

    async def connect(url: str, **kwargs):
        del url, kwargs
        return websocket

    monkeypatch.setattr(transport.websockets, "connect", connect)
    monkeypatch.setattr(transport, "get_close_timeout_seconds", lambda: 0.01)

    async def run():
        model = _model("gpt-live-transcribe", InputMode.LIVE_AUDIO)
        with use_resolved_model(model):
            session = transport.OAIProStreamingSession.from_request(
                StreamingTranscriptionRequest("task-close-timeout", 1.0, model)
            )
            await session.start()
            return await asyncio.wait_for(session.finish(), timeout=0.2)

    result = asyncio.run(run())
    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "Finished"
    assert websocket.close_started is True
    assert websocket.transport.aborted is True
    assert result.transport["close_timed_out"] is True
    assert result.transport["close_elapsed_ms"] < 100


def test_missing_oaipro_credential_does_not_fall_back_to_openai(monkeypatch) -> None:
    monkeypatch.delenv("OAIPRO_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-used")

    async def run():
        model = _model("gpt-live-transcribe", InputMode.LIVE_AUDIO, api_key=None)
        with use_resolved_model(model):
            session = transport.OAIProStreamingSession.from_request(
                StreamingTranscriptionRequest("task-missing", 1.0, model)
            )
            await session.start()
            return await session.finish()

    result = asyncio.run(run())
    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.code is FailureCode.MISSING_CREDENTIAL
    assert result.transport["pcm_bytes"] == 0


def test_session_update_provider_error_is_structured(monkeypatch) -> None:
    websocket = _WebSocket(
        [
            {"type": "session.created", "session": {"type": "transcription"}},
            {
                "type": "error",
                "error": {"code": "invalid_value", "message": "bad model"},
            },
        ]
    )

    async def connect(url: str, **kwargs):
        del url, kwargs
        return websocket

    monkeypatch.setattr(transport.websockets, "connect", connect)

    async def run():
        model = _model("gpt-transcribe", InputMode.FILE_UPLOAD)
        with use_resolved_model(model):
            session = transport.OAIProStreamingSession(
                "task-error", 1.0, model=model.upstream_model
            )
            await session.start()
            return await session.finish()

    result = asyncio.run(run())
    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.code is FailureCode.PROVIDER_ERROR
    assert result.failure.provider_code == "invalid_value"
    assert [message["type"] for message in websocket.sent] == ["session.update"]


def test_empty_completed_turn_is_not_a_protocol_failure(monkeypatch) -> None:
    websocket = _WebSocket(
        [
            {"type": "session.created", "session": {"type": "transcription"}},
            {"type": "session.updated", "session": {}},
            {"type": "input_audio_buffer.committed", "item_id": "item-empty"},
            {"type": "conversation.item.done", "item": {"id": "item-empty"}},
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "item-empty",
                "transcript": "",
            },
        ]
    )

    async def connect(url: str, **kwargs):
        del url, kwargs
        return websocket

    monkeypatch.setattr(transport.websockets, "connect", connect)

    async def run():
        model = _model("gpt-live-transcribe", InputMode.LIVE_AUDIO)
        with use_resolved_model(model):
            session = transport.OAIProStreamingSession.from_request(
                StreamingTranscriptionRequest("task-empty", 1.0, model)
            )
            await session.start()
            return await session.finish()

    result = asyncio.run(run())
    assert result.outcome is TranscriptionOutcome.EMPTY
    assert result.transport["item_id"] == "item-empty"
    assert result.transport["completed"] is True


def test_cancel_while_waiting_for_completed_returns_cancelled(monkeypatch) -> None:
    websocket = _BlockingWebSocket(
        [
            {"type": "session.created", "session": {"type": "transcription"}},
            {"type": "session.updated", "session": {}},
        ]
    )

    async def connect(url: str, **kwargs):
        del url, kwargs
        return websocket

    monkeypatch.setattr(transport.websockets, "connect", connect)

    async def run():
        model = _model("gpt-live-transcribe", InputMode.LIVE_AUDIO)
        with use_resolved_model(model):
            session = transport.OAIProStreamingSession.from_request(
                StreamingTranscriptionRequest("task-cancel", 1.0, model)
            )
            await session.start()
            task = asyncio.create_task(session.finish())
            await asyncio.sleep(0)
            task.cancel()
            return await task

    result = asyncio.run(run())
    assert result.outcome is TranscriptionOutcome.CANCELLED
    assert websocket.closed is True


def _wav_bytes(*, sample_rate: int = 48_000, channels: int = 2) -> bytes:
    output = io.BytesIO()
    samples = np.full((sample_rate // 10, channels), 0.25, dtype=np.float32)
    pcm = (samples * 32767.0).astype("<i2").tobytes()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm)
    return output.getvalue()


def test_wav_file_upload_becomes_24khz_mono_pcm_and_uses_same_ws_turn(
    monkeypatch,
) -> None:
    websocket = _WebSocket(_successful_events("gpt-transcribe"))

    async def connect(url: str, **kwargs):
        del url, kwargs
        return websocket

    monkeypatch.setattr(transport.websockets, "connect", connect)

    async def run():
        model = _model("gpt-transcribe", InputMode.FILE_UPLOAD)
        request = TranscriptionRequest(
            payload_buf=io.BytesIO(_wav_bytes()),
            payload_mime="audio/wav",
            task_id="task-file",
            time_start=1.0,
            record_stop=1.1,
            max_retries=1,
            base_delay=0,
            model=model,
        )
        return await OAIProProvider().transcribe_request(request)

    result = asyncio.run(run())
    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert websocket.sent[0]["session"]["audio"]["input"]["transcription"] == {
        "model": "gpt-transcribe"
    }
    append_messages = [
        message
        for message in websocket.sent
        if message["type"] == "input_audio_buffer.append"
    ]
    assert len(append_messages) == 1
    assert len(base64.b64decode(append_messages[0]["audio"])) == 4_800
    assert (
        sum(
            message["type"] == "input_audio_buffer.commit" for message in websocket.sent
        )
        == 1
    )


def test_invalid_file_fails_before_connect(monkeypatch) -> None:
    connected = False

    async def connect(url: str, **kwargs):
        nonlocal connected
        del url, kwargs
        connected = True
        raise AssertionError("must not connect")

    async def fail_decode(payload: bytes) -> bytes:
        del payload
        raise transport.AudioPreparationError("unsupported payload")

    monkeypatch.setattr(transport.websockets, "connect", connect)
    monkeypatch.setattr(transport, "_prepare_with_ffmpeg", fail_decode)

    async def run():
        model = _model("gpt-transcribe", InputMode.FILE_UPLOAD)
        request = TranscriptionRequest(
            payload_buf=io.BytesIO(b"not audio"),
            payload_mime="application/octet-stream",
            task_id="task-invalid",
            time_start=1.0,
            record_stop=1.1,
            max_retries=1,
            base_delay=0,
            model=model,
        )
        return await OAIProProvider().transcribe_request(request)

    result = asyncio.run(run())
    assert connected is False
    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.code is FailureCode.INVALID_INPUT
    assert result.transport["via"] == "local-audio-preparation"
