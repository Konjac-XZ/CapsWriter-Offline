from __future__ import annotations

import asyncio
import base64
import json
from types import MappingProxyType
from typing import Any, cast

import numpy as np
import yaml

from src.provider.domain import (
    InputMode,
    ModelRef,
    ResolvedModel,
    StreamingTranscriptionRequest,
    TranscriptionOutcome,
)
from src.provider.provider_config import ProviderManager
from src.provider.provider_settings import use_resolved_model
from src.transcribe.contracts import RecognitionContext
from src.transcribe.openai import openai_transcribe_http, openai_transcribe_ws
from src.transcribe.providers import (
    CloudflareAIGatewayProvider,
    VercelAIGatewayProvider,
    make_provider,
)
from src.transcribe.vercel_ai_gateway import vercel_transcribe


def _model(
    provider_id: str,
    adapter_type: str,
    upstream_model: str,
    mode: InputMode,
    settings: dict[str, Any],
) -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef(provider_id, upstream_model.rsplit("/", 1)[-1]),
        provider_name=provider_id,
        adapter_type=adapter_type,
        model_name=upstream_model,
        upstream_model=upstream_model,
        input_mode=mode,
        input_modes=frozenset({mode}),
        incremental_output=True,
        settings=MappingProxyType({**settings, "model": upstream_model}),
    )


def test_gateway_provider_registry_uses_dedicated_adapters() -> None:
    assert isinstance(make_provider("vercel"), VercelAIGatewayProvider)
    assert isinstance(make_provider("cloudflare"), CloudflareAIGatewayProvider)


def test_cloudflare_openai_gateway_headers_and_urls() -> None:
    model = _model(
        "cloudflare-ai-gateway",
        "cloudflare-ai-gateway",
        "gpt-live-transcribe",
        InputMode.LIVE_AUDIO,
        {
            "api_key": "openai-key",
            "base_url": "https://gateway.ai.cloudflare.com/v1/acct/gateway/openai",
            "cf_aig_authorization": "cloudflare-token",
            "openai_beta": "realtime=v1",
            "realtime_url": (
                "wss://gateway.ai.cloudflare.com/v1/acct/gateway/openai"
                "?model=gpt-live-transcribe"
            ),
        },
    )

    with use_resolved_model(model):
        assert openai_transcribe_http.build_headers() == {
            "Accept": "application/json",
            "Authorization": "Bearer openai-key",
            "cf-aig-authorization": "Bearer cloudflare-token",
            "OpenAI-Beta": "realtime=v1",
        }
        assert openai_transcribe_ws.build_headers() == {
            "Authorization": "Bearer openai-key",
            "cf-aig-authorization": "Bearer cloudflare-token",
            "OpenAI-Beta": "realtime=v1",
        }
        assert openai_transcribe_ws.get_realtime_url().endswith(
            "/openai?model=gpt-live-transcribe"
        )

    plan = CloudflareAIGatewayProvider().resolve_execution_plan(model)
    assert plan.adapter_type == "cloudflare-ai-gateway"
    assert plan.targets[0].profile_id == "openai"


def test_vercel_gateway_request_shapes_match_ai_sdk_v4() -> None:
    model = _model(
        "vercel-ai-gateway",
        "vercel-ai-gateway",
        "openai/gpt-realtime-whisper",
        InputMode.LIVE_AUDIO,
        {
            "api_key": "gateway-key",
            "base_url": "https://ai-gateway.vercel.sh/v4/ai",
            "team_id_or_slug": "caps writer",
        },
    )

    with use_resolved_model(model):
        assert (
            vercel_transcribe.build_transcription_url(vercel_transcribe.get_base_url())
            == "https://ai-gateway.vercel.sh/v4/ai/transcription-model"
        )
        assert vercel_transcribe.build_websocket_url(
            vercel_transcribe.get_base_url(), vercel_transcribe.get_model()
        ) == (
            "wss://ai-gateway.vercel.sh/v4/ai/transcription-model"
            "?ai-model-id=openai%2Fgpt-realtime-whisper"
        )
        assert vercel_transcribe.build_gateway_headers(
            vercel_transcribe.get_model()
        ) == {
            "Accept": "application/json",
            "Authorization": "Bearer gateway-key",
            "ai-gateway-auth-method": "api-key",
            "ai-gateway-protocol-version": "0.0.1",
            "ai-model-id": "openai/gpt-realtime-whisper",
            "ai-transcription-model-specification-version": "4",
            "x-vercel-ai-gateway-team": "caps writer",
        }
        assert vercel_transcribe.build_websocket_protocols(
            "gateway-key", "caps writer"
        ) == [
            "ai-gateway-transcription.v1",
            "ai-gateway-auth.gateway-key",
            "ai-gateway-team.Y2FwcyB3cml0ZXI",
        ]
        body = vercel_transcribe.build_file_request_body(b"audio", "audio/wav")
    assert body == {
        "audio": base64.b64encode(b"audio").decode("ascii"),
        "mediaType": "audio/wav",
    }


class _FakeVercelWebSocket:
    def __init__(self) -> None:
        self.sent: list[str | bytes] = []
        self.events: asyncio.Queue[str] = asyncio.Queue()
        self.closed = False

    async def send(self, value: str | bytes) -> None:
        self.sent.append(value)
        if isinstance(value, str) and json.loads(value).get("type") == (
            "transcription-stream.audio-done"
        ):
            await self.events.put(
                json.dumps({"type": "transcript-delta", "delta": "Hello"})
            )
            await self.events.put(
                json.dumps(
                    {
                        "type": "finish",
                        "text": "Hello, world!",
                        "segments": [],
                    }
                )
            )

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.events.get()

    async def close(self) -> None:
        self.closed = True


def test_vercel_live_transcription_uses_gateway_stream_envelope(monkeypatch) -> None:
    fake_websocket = _FakeVercelWebSocket()
    connect_call: dict[str, Any] = {}
    emitted = []

    async def fake_connect(url: str, **kwargs):
        connect_call.update({"url": url, **kwargs})
        return fake_websocket

    async def revision_sink(revision) -> None:
        emitted.append(revision)

    model = _model(
        "vercel-ai-gateway",
        "vercel-ai-gateway",
        "openai/gpt-realtime-whisper",
        InputMode.LIVE_AUDIO,
        {
            "api_key": "gateway-key",
            "base_url": "https://ai-gateway.vercel.sh/v4/ai",
            "delay": "low",
            "languages": ["zh-cn", "en"],
            "realtime_chunk_ms": 100,
            "realtime_emit_deltas": True,
            "realtime_timeout_seconds": 5,
        },
    )
    monkeypatch.setattr(vercel_transcribe.websockets, "connect", fake_connect)

    async def run_session():
        provider = VercelAIGatewayProvider()
        context = RecognitionContext(language_hints=("zh-cn", "en"))
        request = StreamingTranscriptionRequest(
            task_id="task-vercel-live",
            time_start=1.0,
            model=model,
            context=context,
            revision_sink=revision_sink,
        )
        plan = provider.resolve_execution_plan(model)
        prepared = request.with_prepared_extensions(
            plan,
            provider.prepare_request_extensions(model, context, request.options, plan),
        )
        with use_resolved_model(model):
            session = provider.create_prepared_streaming_session(prepared)
            await session.start()
            await session.send_audio(np.full((4_800, 2), 0.25, dtype=np.float32))
            return await session.finish()

    result = asyncio.run(run_session())

    assert connect_call["url"].endswith(
        "/transcription-model?ai-model-id=openai%2Fgpt-realtime-whisper"
    )
    assert connect_call["subprotocols"] == [
        "ai-gateway-transcription.v1",
        "ai-gateway-auth.gateway-key",
    ]
    assert json.loads(cast(str, fake_websocket.sent[0])) == {
        "type": "transcription-stream.start",
        "inputAudioFormat": {"type": "audio/pcm", "rate": 24_000},
        "providerOptions": {"openai": {"languages": ["zh-cn", "en"], "delay": "low"}},
    }
    assert isinstance(fake_websocket.sent[1], bytes)
    assert len(fake_websocket.sent[1]) == 4_800
    assert json.loads(cast(str, fake_websocket.sent[2])) == {
        "type": "transcription-stream.audio-done"
    }
    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "Hello, world!"
    assert result.transport["via"] == "ai-sdk-v4-transcription-websocket"
    assert emitted[0].text == "Hello"
    assert fake_websocket.closed is True


def test_gateway_catalog_preserves_targets_and_vercel_fallback(tmp_path) -> None:
    config_dir = tmp_path / "providers"
    config_dir.mkdir()
    vercel = {
        "schema_version": 2,
        "name": "Vercel AI Gateway",
        "type": "vercel-ai-gateway",
        "settings": {"base_url": "https://ai-gateway.vercel.sh/v4/ai"},
        "models": {
            "gpt-live-transcribe": {
                "name": "GPT Live Transcribe",
                "upstream_model": "openai/gpt-realtime-whisper",
                "default_mode": "live_audio",
                "modes": {"live_audio": {}},
            },
            "gpt-transcribe": {
                "name": "GPT Transcribe",
                "upstream_model": "openai/gpt-transcribe",
                "modes": {"file_upload": {}},
            },
        },
    }
    cloudflare = {
        "schema_version": 2,
        "name": "Cloudflare AI Gateway",
        "type": "cloudflare-ai-gateway",
        "settings": {"base_url": "https://gateway.example/openai"},
        "models": {
            "gpt-live-transcribe": {
                "name": "GPT Live Transcribe",
                "upstream_model": "gpt-live-transcribe",
                "default_mode": "live_audio",
                "modes": {"live_audio": {}},
            },
            "gpt-transcribe": {
                "name": "GPT Transcribe",
                "upstream_model": "gpt-transcribe",
                "modes": {"file_upload": {}},
            },
        },
    }
    (config_dir / "vercel-ai-gateway.yaml").write_text(
        yaml.safe_dump(vercel, sort_keys=False), encoding="utf-8"
    )
    (config_dir / "cloudflare-ai-gateway.yaml").write_text(
        yaml.safe_dump(cloudflare, sort_keys=False), encoding="utf-8"
    )

    manager = ProviderManager(config_dir, tmp_path / "state.yaml")
    labels = {item["ref"].key: item["label"] for item in manager.list_models()}
    assert labels == {
        "cloudflare-ai-gateway/gpt-live-transcribe": (
            "GPT Live Transcribe · Cloudflare AI Gateway"
        ),
        "cloudflare-ai-gateway/gpt-transcribe": (
            "GPT Transcribe · Cloudflare AI Gateway"
        ),
        "vercel-ai-gateway/gpt-live-transcribe": (
            "GPT Live Transcribe · Vercel AI Gateway"
        ),
        "vercel-ai-gateway/gpt-transcribe": "GPT Transcribe · Vercel AI Gateway",
    }
    assert (
        manager.resolve_model(
            ModelRef("vercel-ai-gateway", "gpt-live-transcribe")
        ).upstream_model
        == "openai/gpt-realtime-whisper"
    )
    assert (
        manager.resolve_model(
            ModelRef("cloudflare-ai-gateway", "gpt-live-transcribe")
        ).upstream_model
        == "gpt-live-transcribe"
    )
