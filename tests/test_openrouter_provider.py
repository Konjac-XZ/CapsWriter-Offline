import asyncio
import base64
from types import MappingProxyType
from typing import Any, cast

from src.provider.domain import InputMode, ModelRef, ResolvedModel
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    HotwordHint,
    ProjectionReport,
    RecognitionContext,
    RecognitionOptions,
    RouteDeterminism,
)
from src.transcribe.openrouter import openrouter_transcribe_http as openrouter
from src.transcribe.provider_profiles.openrouter import (
    OPENROUTER_PROFILES,
    profile_id_for_backend,
    resolve_openrouter_execution_plan,
)
from src.transcribe.providers import OpenRouterProvider, make_provider


def _resolved_model(upstream_model: str = "openai/whisper-large-v3") -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef("openrouter", "test"),
        provider_name="OpenRouter",
        adapter_type="openrouter",
        model_name="OpenRouter test",
        upstream_model=upstream_model,
        input_mode=InputMode.FILE_UPLOAD,
        input_modes=frozenset({InputMode.FILE_UPLOAD}),
        incremental_output=True,
        settings=MappingProxyType({"model": upstream_model}),
    )


def test_make_provider_supports_openrouter():
    assert isinstance(make_provider("openrouter"), OpenRouterProvider)
    assert isinstance(make_provider("open-router"), OpenRouterProvider)


def test_infer_audio_format_from_mime(monkeypatch):
    monkeypatch.setattr(openrouter, "get_configured_audio_format", lambda: "auto")

    assert openrouter.infer_audio_format("audio/wav") == "wav"
    assert openrouter.infer_audio_format("audio/x-wav") == "wav"
    assert openrouter.infer_audio_format("audio/mpeg") == "mp3"
    assert openrouter.infer_audio_format("application/octet-stream") == "wav"


def test_infer_audio_format_prefers_configured_value(monkeypatch):
    monkeypatch.setattr(openrouter, "get_configured_audio_format", lambda: "flac")

    assert openrouter.infer_audio_format("audio/wav") == "flac"


def test_build_request_body_includes_openrouter_audio_shape(monkeypatch):
    monkeypatch.setattr(openrouter, "get_model", lambda: "google/chirp-3")
    monkeypatch.setattr(openrouter, "get_language", lambda: None)
    monkeypatch.setattr(openrouter, "get_temperature", lambda: 0.0)
    monkeypatch.setattr(openrouter, "get_configured_audio_format", lambda: "auto")
    monkeypatch.setattr(openrouter, "should_send_prompt", lambda: False)

    audio_b64 = base64.b64encode(b"audio").decode("ascii")
    body = openrouter.build_request_body("audio/wav", audio_b64)

    assert body == {
        "model": "google/chirp-3",
        "input_audio": {
            "data": audio_b64,
            "format": "wav",
        },
        "stream": True,
        "temperature": 0.0,
    }


def test_build_request_body_uses_google_vertex_route_projection(monkeypatch):
    monkeypatch.setattr(openrouter, "get_model", lambda: "google/chirp-3")
    monkeypatch.setattr(openrouter, "get_language", lambda: "zh")
    monkeypatch.setattr(openrouter, "get_temperature", lambda: 0.0)
    monkeypatch.setattr(openrouter, "get_configured_audio_format", lambda: "auto")
    target = BackendTarget(
        gateway="openrouter",
        endpoint="file_upload",
        provider_slug="google-vertex",
        profile_id="openrouter.google-vertex",
    )
    projection = OPENROUTER_PROFILES["openrouter.google-vertex"].project(
        target,
        _resolved_model("google/chirp-3"),
        RecognitionContext(hotwords=(HotwordHint("OpenRouter"), HotwordHint("API"))),
        RecognitionOptions(),
    )

    audio_b64 = base64.b64encode(b"audio").decode("ascii")
    body = openrouter.build_request_body(
        "audio/wav",
        audio_b64,
        backend_projections=(projection,),
    )

    assert body["provider"] == {
        "options": {
            "google-vertex": {
                "config": {
                    "features": {
                        "customPromptConfig": {
                            "customPrompt": "Expected vocabulary: OpenRouter, API",
                        }
                    }
                }
            }
        }
    }
    assert body["language"] == "zh"


def test_build_google_speech_v2_options_omits_decoding_and_language_without_prompt():
    assert openrouter.build_google_speech_v2_options() == {}


def test_model_prefix_never_selects_provider_options_backend(monkeypatch):
    monkeypatch.setattr(openrouter, "get_model", lambda: "openai/whisper-large-v3")
    monkeypatch.setattr(openrouter, "get_language", lambda: "zh")
    monkeypatch.setattr(openrouter, "get_temperature", lambda: 0.0)
    monkeypatch.setattr(openrouter, "get_configured_audio_format", lambda: "auto")
    target = BackendTarget(
        gateway="openrouter",
        endpoint="file_upload",
        provider_slug="groq",
        profile_id="openrouter.groq",
    )
    projection = OPENROUTER_PROFILES["openrouter.groq"].project(
        target,
        _resolved_model(),
        RecognitionContext(
            background="A coding meeting.",
            hotwords=(HotwordHint("OpenRouter"), HotwordHint("API")),
        ),
        RecognitionOptions(),
    )

    audio_b64 = base64.b64encode(b"audio").decode("ascii")
    body = openrouter.build_request_body(
        "audio/mpeg",
        audio_b64,
        backend_projections=(projection,),
    )

    assert body["provider"] == {
        "options": {
            "groq": {
                "prompt": (
                    "Context: A coding meeting.\n\nExpected vocabulary: OpenRouter, API"
                ),
            }
        }
    }
    assert body["language"] == "zh"


def test_unknown_target_projection_fails_closed(monkeypatch):
    monkeypatch.setattr(openrouter, "get_model", lambda: "openai/gpt-transcribe")
    monkeypatch.setattr(openrouter, "get_temperature", lambda: None)
    monkeypatch.setattr(openrouter, "get_configured_audio_format", lambda: "auto")
    target = BackendTarget(
        gateway="openrouter",
        endpoint="file_upload",
        provider_slug="future-provider",
        profile_id="openrouter.unknown",
    )
    projection = BackendProjection(
        target=target,
        report=ProjectionReport(unsupported=("background", "hotwords")),
    )

    body = openrouter.build_request_body(
        "audio/wav",
        "YXVkaW8=",
        backend_projections=(projection,),
    )

    assert "provider" not in body
    assert "language" not in body


def test_provider_options_ignore_projection_for_a_different_gateway():
    projection = BackendProjection(
        target=BackendTarget(
            gateway="direct",
            endpoint="file_upload",
            provider_slug="groq",
            profile_id="openrouter.groq",
        ),
        payload={"prompt": "must not leak into OpenRouter"},
    )

    assert openrouter.build_provider_options_from_projections((projection,)) == {}


def test_request_body_preserves_route_controls_while_merging_projection(monkeypatch):
    monkeypatch.setattr(openrouter, "get_model", lambda: "openai/whisper-large-v3")
    monkeypatch.setattr(openrouter, "get_language", lambda: None)
    monkeypatch.setattr(openrouter, "get_temperature", lambda: None)
    monkeypatch.setattr(openrouter, "get_configured_audio_format", lambda: "auto")
    projection = BackendProjection(
        target=BackendTarget(
            gateway="openrouter",
            endpoint="file_upload",
            provider_slug="groq",
            profile_id="openrouter.groq",
        ),
        payload={"prompt": "Expected vocabulary: CapsWriter"},
    )

    body = openrouter.build_request_body(
        "audio/wav",
        "YXVkaW8=",
        backend_projections=(projection,),
        provider_routing={
            "provider": {
                "only": ["groq"],
                "order": ["groq"],
                "allow_fallbacks": False,
                "options": {"groq": {"prompt": "stale prompt"}},
            }
        },
    )

    assert body["provider"] == {
        "only": ["groq"],
        "order": ["groq"],
        "allow_fallbacks": False,
        "options": {"groq": {"prompt": "Expected vocabulary: CapsWriter"}},
    }


def test_execution_plan_is_pinned_only_for_exclusive_single_backend():
    plan = resolve_openrouter_execution_plan(
        {"routing": {"only": ["groq"], "allow_fallbacks": False}}
    )

    assert plan.determinism is RouteDeterminism.PINNED
    assert plan.unknown_target_possible is False
    assert plan.targets[0].provider_slug == "groq"
    assert plan.targets[0].profile_id == "openrouter.groq"


def test_execution_plan_keeps_multiple_backend_candidates_unpinned():
    plan = resolve_openrouter_execution_plan(
        {
            "provider": {
                "order": ["groq", "google-vertex"],
                "allow_fallbacks": False,
            }
        }
    )

    assert plan.determinism is RouteDeterminism.UNPINNED
    assert plan.unknown_target_possible is False
    assert [target.provider_slug for target in plan.targets] == [
        "groq",
        "google-vertex",
    ]


def test_provider_options_slug_does_not_claim_to_pin_routing():
    plan = resolve_openrouter_execution_plan(
        {"prompt_provider_slug": "groq", "model": "openai/whisper-large-v3"}
    )

    assert plan.determinism is RouteDeterminism.UNKNOWN
    assert plan.unknown_target_possible is True
    assert plan.targets[0].provider_slug == "groq"


def test_unconfigured_route_has_fail_closed_unknown_target():
    plan = resolve_openrouter_execution_plan({"model": "openai/whisper-large-v3"})

    assert plan.determinism is RouteDeterminism.UNKNOWN
    assert plan.unknown_target_possible is True
    assert plan.targets[0].provider_slug is None
    assert plan.targets[0].profile_id == "openrouter.unknown"


def test_backend_profile_override_is_keyed_by_actual_slug():
    settings = {
        "model": "openai/whisper-large-v3",
        "backend_profiles": {"groq": "openrouter.groq-custom"},
    }

    assert profile_id_for_backend("groq", settings) == "openrouter.groq-custom"
    assert profile_id_for_backend("future", settings) == "openrouter.unknown"


def test_openai_gpt_transcribe_shape_is_selected_only_after_slug_resolution():
    settings = {"model": "openai/gpt-transcribe"}

    assert (
        profile_id_for_backend("openai", settings) == "openrouter.openai-gpt-transcribe"
    )
    assert profile_id_for_backend("groq", settings) == "openrouter.groq"


def test_openai_gpt_transcribe_profile_projects_context_lists():
    target = BackendTarget(
        gateway="openrouter",
        endpoint="file_upload",
        provider_slug="openai",
        profile_id="openrouter.openai-gpt-transcribe",
    )
    projection = OPENROUTER_PROFILES["openrouter.openai-gpt-transcribe"].project(
        target,
        _resolved_model("openai/gpt-transcribe"),
        RecognitionContext(
            background="A coding meeting.",
            hotwords=(HotwordHint("OpenRouter"), HotwordHint("API")),
            language_hints=("zh-cn", "en"),
        ),
        RecognitionOptions(),
    )

    assert dict(projection.payload) == {
        "prompt": "Context: A coding meeting.",
        "keywords": ["OpenRouter", "API"],
        "languages": ["zh-cn", "en"],
    }


def test_extract_stream_text_supports_openai_transcript_events():
    assert openrouter._extract_stream_text(
        {"type": "transcript.text.delta", "delta": "hello"}
    ) == ("hello", True)
    assert openrouter._extract_stream_text(
        {"type": "transcript.text.done", "text": "hello world"}
    ) == ("hello world", False)


def test_emit_transcript_delta_marks_append_only_stream(monkeypatch):
    class _Queue:
        def __init__(self):
            self.messages = []

        async def put(self, message):
            self.messages.append(message)

    queue = _Queue()
    monkeypatch.setattr(openrouter.Cosmic, "queue_out", queue, raising=False)

    asyncio.run(openrouter._emit_transcript_delta("task", "hello", 1.0, 2.0, 3.0))

    assert queue.messages == [
        {
            "task_id": "task",
            "is_final": False,
            "text": "hello",
            "time_start": 1.0,
            "time_stop": 2.0,
            "time_submit": 3.0,
            "time_complete": queue.messages[0]["time_complete"],
            "source": "mic",
            "is_transcript_delta": True,
            "stream": True,
        }
    ]


def test_stream_transcribe_emits_the_complete_accumulated_delta_text(monkeypatch):
    class _Queue:
        def __init__(self):
            self.messages = []

        async def put(self, message):
            self.messages.append(message)

    class _Response:
        status_code = 200
        http_version = "HTTP/2"

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def aiter_lines(self):
            for line in (
                'data: {"type":"transcript.text.delta","delta":"hello"}',
                'data: {"type":"transcript.text.delta","delta":" world"}',
                'data: {"type":"transcript.text.done","text":"hello world"}',
                "data: [DONE]",
            ):
                yield line

    class _Client:
        def stream(self, method, url, headers=None, json=None):
            return _Response()

    queue = _Queue()
    monkeypatch.setattr(openrouter.Cosmic, "queue_out", queue, raising=False)

    result = asyncio.run(
        openrouter.stream_transcribe(
            cast(Any, _Client()),
            "https://example.test",
            {},
            {"stream": True},
            "task",
            1.0,
            2.0,
        )
    )

    assert result[0] == "hello world"
    assert result[1] == 200
    assert result[4] is True
    assert queue.messages[-1]["text"] == "hello world"


def test_build_prompt_provider_options_supports_flat_prompt(monkeypatch):
    monkeypatch.setattr(openrouter, "get_prompt_option_shape", lambda: "flat")

    assert openrouter.build_prompt_provider_options("vocab") == {"prompt": "vocab"}


def test_safe_request_summary_does_not_log_context_or_keywords():
    summary = openrouter._safe_request_summary(
        {
            "model": "openai/gpt-transcribe",
            "provider": {
                "options": {
                    "openai": {
                        "prompt": "private meeting context",
                        "keywords": ["secret-product", "AC-42"],
                        "languages": ["zh-cn", "en"],
                    }
                }
            },
        }
    )

    assert summary["provider"] == {
        "options": {
            "openai": {
                "keys": ["keywords", "languages", "prompt"],
                "keywords_count": 2,
            }
        }
    }
    assert "private meeting context" not in str(summary)
    assert "secret-product" not in str(summary)


def test_build_headers_adds_optional_openrouter_metadata(monkeypatch):
    monkeypatch.setattr(openrouter, "get_site_url", lambda: "https://example.com")
    monkeypatch.setattr(openrouter, "get_site_name", lambda: "CapsWriter")

    headers = openrouter.build_headers("sk-test")

    assert headers["Authorization"] == "Bearer sk-test"
    assert headers["Content-Type"] == "application/json"
    assert headers["HTTP-Referer"] == "https://example.com"
    assert headers["X-OpenRouter-Title"] == "CapsWriter"


def test_build_headers_omits_empty_optional_metadata(monkeypatch):
    monkeypatch.setattr(openrouter, "get_site_url", lambda: None)
    monkeypatch.setattr(openrouter, "get_site_name", lambda: None)

    headers = openrouter.build_headers("sk-test")

    assert "HTTP-Referer" not in headers
    assert "X-OpenRouter-Title" not in headers
