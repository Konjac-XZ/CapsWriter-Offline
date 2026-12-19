from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import pytest
import yaml

from src.provider.domain import (
    InputMode,
    ModelRef,
    ResolvedModel,
    StreamingTranscriptionRequest,
    TranscriptionRequest,
    TranscriptionOutcome,
    TranscriptionResult,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.provider.provider_config import ProviderManager
from src.provider.provider_settings import use_resolved_model
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    HotwordHint,
    PreparedRequestExtensions,
    RecognitionContext,
)
from src.transcribe.openai import openai_transcribe_http as openai_http
from src.transcribe.openai import openai_transcribe_ws as openai_ws
from src.transcribe.providers import OpenAIProvider


def _resolved_model(
    upstream_model: str,
    mode: InputMode,
    *,
    input_modes: frozenset[InputMode] | None = None,
    settings_extra: dict[str, Any] | None = None,
) -> ResolvedModel:
    settings = {
        "api_key": "test-key",
        "base_url": "https://api.openai.com",
        "delay": "low",
        "languages": ["zh-cn", "en"],
        "model": upstream_model,
        "openai_omit_response_format": True,
        "realtime_chunk_ms": 100,
        "realtime_emit_deltas": True,
        "realtime_timeout_seconds": 5,
        "stream": True,
    }
    settings.update(settings_extra or {})
    return ResolvedModel(
        ref=ModelRef("openai", upstream_model),
        provider_name="OpenAI",
        adapter_type="openai",
        model_name=upstream_model,
        upstream_model=upstream_model,
        input_mode=mode,
        input_modes=input_modes or frozenset({mode}),
        incremental_output=True,
        settings=MappingProxyType(settings),
    )


def test_realtime_url_derives_from_openai_compatible_http_base() -> None:
    assert (
        openai_ws.build_realtime_url("https://api.openai.com", "gpt-live-transcribe")
        == "wss://api.openai.com/v1/realtime?intent=transcription"
    )
    assert openai_ws.build_realtime_url(
        "https://gateway.example/openai/v1", "gpt-live-transcribe"
    ) == ("wss://gateway.example/openai/v1/realtime?model=gpt-live-transcribe")
    assert (
        openai_http.build_transcriptions_url("https://gateway.example/openai/v1")
        == "https://gateway.example/openai/v1/audio/transcriptions"
    )


def test_normal_gpt_transcribe_realtime_path_has_no_oaipro_adjustments() -> None:
    model = _resolved_model("gpt-transcribe", InputMode.LIVE_AUDIO)

    with use_resolved_model(model):
        assert openai_ws.get_realtime_url() == (
            "wss://api.openai.com/v1/realtime?intent=transcription"
        )
        assert openai_ws.get_delay() == "low"


def test_official_transcription_url_removes_conversation_model() -> None:
    assert (
        openai_ws.build_realtime_url(
            "https://api.openai.com/v1/realtime?model=wrong&tenant=one",
            "gpt-live-transcribe",
        )
        == "wss://api.openai.com/v1/realtime?tenant=one&intent=transcription"
    )


def test_official_catalog_exposes_both_models_without_selecting_them(tmp_path) -> None:
    config_dir = tmp_path / "providers"
    config_dir.mkdir()
    existing = {
        "name": "Existing",
        "type": "openai",
        "models": {"existing": {"modes": {"file_upload": {}}}},
    }
    (config_dir / "existing.yaml").write_text(
        yaml.safe_dump(existing), encoding="utf-8"
    )
    manager = ProviderManager(config_dir, state_path=tmp_path / "state.yaml")
    selected = ModelRef("existing", "existing")
    assert manager.set_active_model(selected)
    state_before = manager.state_path.read_bytes()
    template = Path(__file__).resolve().parents[1] / "docs" / "examples" / "openai.yaml"
    (config_dir / "openai.yaml").write_bytes(template.read_bytes())
    manager.load_providers()
    models = {item["ref"].key: item for item in manager.list_models()}
    assert models["openai/gpt-transcribe"]["input_modes"] == {InputMode.FILE_UPLOAD}
    assert models["openai/gpt-live-transcribe"]["input_modes"] == {InputMode.LIVE_AUDIO}
    official = manager.get_provider("openai")
    assert official is not None
    assert official.settings["base_url"] == "https://api.openai.com/v1"
    assert official.settings["api_key"] == "${OPENAI_API_KEY}"
    for model_id, name in (
        ("gpt-transcribe", "GPT Transcribe"),
        ("gpt-live-transcribe", "GPT Live Transcribe"),
    ):
        item = models[f"openai/{model_id}"]
        assert item["name"] == name
        assert item["provider_name"] == "OpenAI"
        assert manager.resolve_model(item["ref"]).upstream_model == model_id
    assert manager.get_active_model_ref() == selected
    assert manager.state_path.read_bytes() == state_before
    reloaded = ProviderManager(config_dir, state_path=manager.state_path)
    assert reloaded.get_active_model_ref() == selected


def test_gpt_transcribe_file_request_uses_current_context_fields(
    monkeypatch,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_transcribe_with_retries(
        payload_buf,
        payload_mime,
        data_form_base,
        url,
        enable_incremental_results,
        task_id,
        time_start,
        record_stop,
        max_retries,
        base_delay,
        extensions,
        revision_sink=None,
    ):
        del (
            payload_buf,
            payload_mime,
            enable_incremental_results,
            task_id,
            time_start,
            record_stop,
            max_retries,
            base_delay,
            revision_sink,
        )
        captured["url"] = url
        captured["form"] = openai_http.apply_request_extensions(
            data_form_base, extensions
        )
        return TranscriptionResult.success(
            "测试",
            TranscriptionTiming(1.0, 2.0, 3.0),
            transport={"http2": True},
        )

    monkeypatch.setattr(
        openai_http,
        "transcribe_with_retries",
        fake_transcribe_with_retries,
    )
    model = _resolved_model("gpt-transcribe", InputMode.FILE_UPLOAD)
    request = TranscriptionRequest(
        payload_buf=io.BytesIO(b"audio"),
        payload_mime="audio/wav",
        task_id="task-file",
        time_start=1.0,
        record_stop=1.5,
        max_retries=1,
        base_delay=0.0,
        model=model,
        context=RecognitionContext(
            background="A CapsWriter dictation.",
            hotwords=(HotwordHint("CapsWriter"),),
            language_hints=("zh-cn", "en"),
        ),
    )

    result = asyncio.run(OpenAIProvider().transcribe_request(request))

    assert result.text == "测试"
    assert captured["url"] == "https://api.openai.com/v1/audio/transcriptions"
    assert captured["form"] == {
        "model": "gpt-transcribe",
        "prompt": "A CapsWriter dictation.",
        "keywords": ["CapsWriter"],
        "languages": ["zh-cn", "en"],
    }
    assert "language" not in captured["form"]


def test_normal_gpt_transcribe_request_preserves_projected_response_format() -> None:
    extensions = PreparedRequestExtensions(
        backend_projections=(
            BackendProjection(
                target=BackendTarget(
                    gateway="direct",
                    endpoint="file_upload",
                    provider_slug="openai",
                    profile_id="openai",
                ),
                payload={"response_format": "verbose_json"},
            ),
        )
    )
    model = _resolved_model("gpt-transcribe", InputMode.FILE_UPLOAD)
    with use_resolved_model(model):
        assert openai_http.apply_request_extensions(
            {"model": "gpt-transcribe"},
            extensions,
        ) == {
            "model": "gpt-transcribe",
            "response_format": "verbose_json",
        }


class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.events: asyncio.Queue[str] = asyncio.Queue()
        self.closed = False

    async def send(self, raw: str) -> None:
        payload = json.loads(raw)
        self.sent.append(payload)
        if payload.get("type") == "input_audio_buffer.commit":
            await self.events.put(
                json.dumps(
                    {
                        "type": ("conversation.item.input_audio_transcription.delta"),
                        "item_id": "item-1",
                        "delta": "Hello",
                    }
                )
            )
            await self.events.put(
                json.dumps(
                    {
                        "type": (
                            "conversation.item.input_audio_transcription.completed"
                        ),
                        "item_id": "item-1",
                        "transcript": "Hello, world!",
                    }
                )
            )

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.events.get()

    async def close(self) -> None:
        self.closed = True


class _TransientErrorWebSocket(_FakeWebSocket):
    async def send(self, raw: str) -> None:
        payload = json.loads(raw)
        self.sent.append(payload)
        if payload.get("type") == "input_audio_buffer.append":
            await self.events.put(
                json.dumps(
                    {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": "上游渠道暂时不可用，请稍后再试",
                        },
                    },
                    ensure_ascii=False,
                )
            )


class _ProviderErrorWebSocket(_FakeWebSocket):
    async def send(self, raw: str) -> None:
        payload = json.loads(raw)
        self.sent.append(payload)
        if payload.get("type") == "input_audio_buffer.commit":
            await self.events.put(
                json.dumps(
                    {
                        "type": "error",
                        "error": {
                            "code": "invalid_audio",
                            "message": "raw provider detail",
                        },
                    }
                )
            )


def test_gpt_live_transcribe_uses_realtime_transcription_session(
    monkeypatch,
) -> None:
    fake_websocket = _FakeWebSocket()
    connect_call: dict[str, Any] = {}
    emitted: list[TranscriptionRevision] = []

    async def fake_connect(url: str, **kwargs):
        connect_call.update({"url": url, **kwargs})
        return fake_websocket

    async def revision_sink(revision: TranscriptionRevision) -> None:
        emitted.append(revision)

    monkeypatch.setattr(openai_ws.websockets, "connect", fake_connect)

    async def run_session():
        model = _resolved_model("gpt-live-transcribe", InputMode.LIVE_AUDIO)
        with use_resolved_model(model):
            session = openai_ws.create_prepared_streaming_session(
                StreamingTranscriptionRequest(
                    task_id="task-live",
                    time_start=1.0,
                    model=model,
                    revision_sink=revision_sink,
                    extensions=PreparedRequestExtensions(
                        backend_projections=(
                            BackendProjection(
                                target=BackendTarget(
                                    gateway="direct",
                                    endpoint="live_audio",
                                    provider_slug="openai",
                                    profile_id="openai",
                                ),
                                payload={
                                    "prompt": "A bilingual CapsWriter dictation.",
                                    "keywords": ["CapsWriter"],
                                    "languages": ["zh-cn", "en"],
                                },
                            ),
                        )
                    ),
                ),
            )
            await session.start()
            await session.send_audio(np.full((4_800, 2), 0.25, dtype=np.float32))
            return await session.finish()

    result = asyncio.run(run_session())

    assert connect_call["url"] == (
        "wss://api.openai.com/v1/realtime?intent=transcription"
    )
    assert connect_call["extra_headers"] == {"Authorization": "Bearer test-key"}
    assert fake_websocket.sent[0] == {
        "type": "session.update",
        "session": {
            "type": "transcription",
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24_000},
                    "transcription": {
                        "model": "gpt-live-transcribe",
                        "prompt": "A bilingual CapsWriter dictation.",
                        "keywords": ["CapsWriter"],
                        "languages": ["zh-cn", "en"],
                        "delay": "low",
                    },
                    "turn_detection": None,
                }
            },
        },
    }
    assert fake_websocket.sent[1]["type"] == "input_audio_buffer.append"
    assert len(base64.b64decode(fake_websocket.sent[1]["audio"])) == 4_800
    assert fake_websocket.sent[2] == {"type": "input_audio_buffer.commit"}
    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "Hello, world!"
    assert result.transport["sample_rate"] == 24_000
    assert result.transport["emitted_deltas"] is True
    assert emitted[0].text == "Hello"
    assert fake_websocket.closed is True


def test_replay_spills_without_dropping_samples_and_releases_after_one_use(monkeypatch):
    monkeypatch.setattr(openai_ws, "_REPLAY_RAM_BYTES", 8)

    async def exercise():
        session = openai_ws.OpenAIStreamingSession("replay", 1.0)
        session._chunk_bytes = 7
        sent = []

        async def start():
            pass

        async def send(frame):
            sent.append(frame)

        monkeypatch.setattr(session, "start", start)
        monkeypatch.setattr(session, "_send_frame", send)
        data = bytes(range(256)) * 600
        await session._append_pcm(data[:8])
        await session._append_pcm(data[8:])
        assert session._audio_history.name is not None
        sent.clear()
        await session._restart_and_replay()
        assert b"".join(sent) == data
        assert session._audio_history.closed
        await session._append_pcm(b"next")
        assert session._history_bytes == len(data)

    asyncio.run(exercise())


def test_replay_deadline_covers_the_whole_transfer(monkeypatch):
    monkeypatch.setattr(openai_ws, "get_timeout_seconds", lambda: 0.1)

    async def exercise():
        session = openai_ws.OpenAIStreamingSession("replay", 1.0)
        session._chunk_bytes = 4
        session._audio_history.write(b"1234" * 20)
        session._history_bytes = 80

        async def start():
            pass

        async def slow_send(frame):
            await asyncio.sleep(0.03)

        monkeypatch.setattr(session, "start", start)
        monkeypatch.setattr(session, "_send_frame", slow_send)
        with pytest.raises(TimeoutError):
            await session._restart_and_replay()
        assert session._audio_history.closed

    asyncio.run(exercise())


def test_gpt_live_transcribe_reconnects_and_replays_transient_failure(
    monkeypatch,
) -> None:
    first_websocket = _TransientErrorWebSocket()
    second_websocket = _FakeWebSocket()
    web_socket_sequence = iter((first_websocket, second_websocket))

    async def fake_connect(url: str, **kwargs):
        del url, kwargs
        return next(web_socket_sequence)

    monkeypatch.setattr(openai_ws.websockets, "connect", fake_connect)

    async def run_session():
        model = _resolved_model(
            "gpt-live-transcribe",
            InputMode.LIVE_AUDIO,
            settings_extra={"realtime_emit_deltas": False},
        )
        with use_resolved_model(model):
            session = openai_ws.create_prepared_streaming_session(
                StreamingTranscriptionRequest(
                    task_id="task-live-retry",
                    time_start=1.0,
                    model=model,
                )
            )
            await session.start()
            chunk = np.full((4_800, 2), 0.25, dtype=np.float32)
            await session.send_audio(chunk)
            for _ in range(20):
                await asyncio.sleep(0)
            await session.send_audio(chunk)
            return await session.finish()

    result = asyncio.run(run_session())

    assert first_websocket.closed is True
    assert [item["type"] for item in second_websocket.sent] == [
        "session.update",
        "input_audio_buffer.append",
        "input_audio_buffer.append",
        "input_audio_buffer.commit",
    ]
    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "Hello, world!"
    assert result.transport["reconnect_attempted"] is True


def test_gpt_live_transcribe_provider_error_is_not_transcript(
    monkeypatch,
) -> None:
    websocket = _ProviderErrorWebSocket()
    revisions: list[TranscriptionRevision] = []

    async def fake_connect(url: str, **kwargs):
        del url, kwargs
        return websocket

    async def revision_sink(revision: TranscriptionRevision) -> None:
        revisions.append(revision)

    monkeypatch.setattr(openai_ws.websockets, "connect", fake_connect)

    async def run_session():
        model = _resolved_model("gpt-live-transcribe", InputMode.LIVE_AUDIO)
        with use_resolved_model(model):
            session = openai_ws.create_prepared_streaming_session(
                StreamingTranscriptionRequest(
                    task_id="task-live-error",
                    time_start=1.0,
                    model=model,
                    revision_sink=revision_sink,
                )
            )
            await session.start()
            return await session.finish()

    result = asyncio.run(run_session())

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.provider_code == "invalid_audio"
    assert revisions == []
    assert "error" not in result.transport
    assert websocket.closed is True


def test_realtime_cancel_gathers_already_faulted_receiver(monkeypatch) -> None:
    gathered: list[asyncio.Task[str]] = []
    original_gather = asyncio.gather

    async def gather_spy(*tasks, **kwargs):
        gathered.extend(tasks)
        return await original_gather(*tasks, **kwargs)

    monkeypatch.setattr(openai_ws.asyncio, "gather", gather_spy)

    async def run_session() -> asyncio.Task[str]:
        async def fail() -> str:
            raise RuntimeError("receiver failed")

        session = openai_ws.OpenAIStreamingSession("task-fault", 1.0)
        receiver = asyncio.create_task(fail())
        await asyncio.sleep(0)
        assert receiver.done()
        session._receiver = receiver
        await session.cancel()
        return receiver

    receiver = asyncio.run(run_session())

    assert gathered == [receiver]


def test_current_and_legacy_provider_groups_are_distinct(tmp_path) -> None:
    config_dir = tmp_path / "providers"
    config_dir.mkdir()
    current = {
        "schema_version": 2,
        "name": "OpenAI",
        "type": "openai",
        "settings": {"base_url": "https://api.openai.com"},
        "models": {
            "gpt-transcribe": {
                "name": "GPT Transcribe",
                "upstream_model": "gpt-transcribe",
                "modes": {"file_upload": {}},
            },
            "gpt-live-transcribe": {
                "name": "GPT Live Transcribe",
                "upstream_model": "gpt-live-transcribe",
                "default_mode": "live_audio",
                "modes": {"live_audio": {}},
            },
        },
    }
    legacy = {
        "schema_version": 2,
        "name": "OpenAI Legacy",
        "type": "openai",
        "settings": {"base_url": "https://api.openai.com"},
        "models": {
            "gpt-4o-transcribe": {
                "name": "GPT-4o Transcribe",
                "upstream_model": "gpt-4o-transcribe",
                "modes": {"file_upload": {}},
            }
        },
    }
    (config_dir / "openai.yaml").write_text(
        yaml.safe_dump(current, sort_keys=False), encoding="utf-8"
    )
    (config_dir / "openai-legacy.yaml").write_text(
        yaml.safe_dump(legacy, sort_keys=False), encoding="utf-8"
    )

    manager = ProviderManager(config_dir, tmp_path / "state.yaml")

    models = {item["ref"].key: item for item in manager.list_models()}
    assert models["openai/gpt-transcribe"]["provider_name"] == "OpenAI"
    assert models["openai/gpt-live-transcribe"]["input_modes"] == {InputMode.LIVE_AUDIO}
    assert models["openai-legacy/gpt-4o-transcribe"]["provider_name"] == "OpenAI Legacy"
