from __future__ import annotations

import asyncio
import base64
import io
import json
from types import MappingProxyType
from typing import Any, cast

import numpy as np
import yaml

from src.infra.cosmic import Cosmic
from src.provider.domain import (
    InputMode,
    ModelRef,
    ResolvedModel,
    TranscriptionRequest,
)
from src.provider.provider_config import ProviderManager
from src.transcribe.contracts import HotwordHint, RecognitionContext
from src.transcribe.openai import openai_transcribe_http as openai_http
from src.transcribe.openai import openai_transcribe_ws as openai_ws
from src.transcribe.providers import OpenAIProvider


def _resolved_model(
    upstream_model: str,
    mode: InputMode,
    *,
    input_modes: frozenset[InputMode] | None = None,
) -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef("openai", upstream_model),
        provider_name="OpenAI",
        adapter_type="openai",
        model_name=upstream_model,
        upstream_model=upstream_model,
        input_mode=mode,
        input_modes=input_modes or frozenset({mode}),
        incremental_output=True,
        settings=MappingProxyType(
            {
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
        ),
    )


def test_realtime_url_derives_from_openai_compatible_http_base() -> None:
    assert (
        openai_ws.build_realtime_url("https://api.openai.com", "gpt-live-transcribe")
        == "wss://api.openai.com/v1/realtime?model=gpt-live-transcribe"
    )
    assert openai_ws.build_realtime_url(
        "https://gateway.example/openai/v1", "gpt-live-transcribe"
    ) == ("wss://gateway.example/openai/v1/realtime?model=gpt-live-transcribe")
    assert (
        openai_http.build_transcriptions_url("https://gateway.example/openai/v1")
        == "https://gateway.example/openai/v1/audio/transcriptions"
    )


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
        )
        captured["url"] = url
        captured["form"] = openai_http.apply_request_extensions(
            data_form_base, extensions
        )
        return "测试", 200, 2.0, 3.0, True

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


def test_gpt_live_transcribe_uses_realtime_transcription_session(
    monkeypatch,
) -> None:
    fake_websocket = _FakeWebSocket()
    connect_call: dict[str, Any] = {}
    emitted: list[dict[str, Any]] = []

    async def fake_connect(url: str, **kwargs):
        connect_call.update({"url": url, **kwargs})
        return fake_websocket

    class _Queue:
        async def put(self, message: dict[str, Any]) -> None:
            emitted.append(message)

    original_queue = getattr(Cosmic, "queue_out", None)
    Cosmic.queue_out = cast(Any, _Queue())
    monkeypatch.setattr(openai_ws.websockets, "connect", fake_connect)

    async def run_session():
        model = _resolved_model("gpt-live-transcribe", InputMode.LIVE_AUDIO)
        session = OpenAIProvider().create_bound_streaming_session(
            model,
            "task-live",
            1.0,
            context=RecognitionContext(
                background="A bilingual CapsWriter dictation.",
                hotwords=(HotwordHint("CapsWriter"),),
                language_hints=("zh-cn", "en"),
            ),
        )
        await session.start()
        await session.send_audio(np.full((4_800, 2), 0.25, dtype=np.float32))
        return await session.finish()

    try:
        text, status, _, _, metadata = asyncio.run(run_session())
    finally:
        if original_queue is None:
            del Cosmic.queue_out
        else:
            Cosmic.queue_out = original_queue

    assert connect_call["url"] == (
        "wss://api.openai.com/v1/realtime?model=gpt-live-transcribe"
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
    assert text == "Hello, world!"
    assert status == 200
    assert metadata["sample_rate"] == 24_000
    assert metadata["emitted_deltas"] is True
    assert emitted[0]["text"] == "Hello"
    assert emitted[0]["is_transcript_delta"] is True
    assert fake_websocket.closed is True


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
