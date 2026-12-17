import asyncio
import base64
import io
from types import MappingProxyType
from typing import Any, cast

import httpx
import pytest

from src.provider.domain import (
    FailureCategory,
    FailureCode,
    InputMode,
    ModelRef,
    ResolvedModel,
    RevisionStability,
    TranscriptionFailure,
    TranscriptionOutcome,
    TranscriptionResult,
    TranscriptionRevision,
    TranscriptionTiming,
)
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


def test_empty_google_projection_omits_decoding_and_language():
    target = BackendTarget(
        gateway="openrouter",
        endpoint="file_upload",
        provider_slug="google-vertex",
        profile_id="openrouter.google-vertex",
    )
    projection = OPENROUTER_PROFILES["openrouter.google-vertex"].project(
        target,
        _resolved_model("google/chirp-3"),
        RecognitionContext(),
        RecognitionOptions(),
    )
    assert openrouter.build_provider_options_from_projections((projection,)) == {}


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


def test_emit_transcript_revision_marks_append_only_stream():
    revisions = []

    async def sink(revision):
        revisions.append(revision)

    asyncio.run(openrouter._emit_transcript_revision(sink, "hello"))

    assert len(revisions) == 1
    assert revisions[0].text == "hello"
    assert revisions[0].stability is RevisionStability.APPEND_ONLY


def test_stream_transcribe_emits_the_complete_accumulated_delta_text():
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

    revisions = []

    async def sink(revision):
        revisions.append(revision)

    result = asyncio.run(
        openrouter.stream_transcribe(
            cast(Any, _Client()),
            "https://example.test",
            {},
            {"stream": True},
            1.0,
            revision_sink=sink,
        )
    )

    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "hello world"
    assert result.failure is None
    assert result.transport["http_status"] == 200
    assert result.transport["http2"] is True
    assert revisions[-1].text == "hello world"
    assert revisions[-1].stability is RevisionStability.APPEND_ONLY


@pytest.mark.parametrize(
    ("status", "category", "code", "retryable"),
    [
        (401, FailureCategory.AUTHENTICATION, FailureCode.AUTHENTICATION_FAILED, False),
        (403, FailureCategory.AUTHORIZATION, FailureCode.PERMISSION_DENIED, False),
        (408, FailureCategory.TIMEOUT, FailureCode.TIMED_OUT, True),
        (429, FailureCategory.RATE_LIMIT, FailureCode.RATE_LIMITED, True),
        (500, FailureCategory.HTTP, FailureCode.UPSTREAM_UNAVAILABLE, True),
        (422, FailureCategory.HTTP, FailureCode.HTTP_ERROR, False),
    ],
)
def test_stream_transcribe_maps_http_failures(status, category, code, retryable):
    class _Response:
        status_code = status
        http_version = "HTTP/1.1"

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def aread(self):
            return b'{"error":{"message":"must not become transcript"}}'

    class _Client:
        def stream(self, method, url, headers=None, json=None):
            return _Response()

    result = asyncio.run(
        openrouter.stream_transcribe(
            cast(Any, _Client()),
            "https://example.test",
            {},
            {"stream": True},
            1.0,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is category
    assert result.failure.code is code
    assert result.failure.retryable is retryable
    assert result.failure.http_status == status


def test_stream_error_event_is_failure_and_never_a_revision():
    class _Response:
        status_code = 200
        http_version = "HTTP/2"

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def aiter_lines(self):
            yield (
                'data: {"type":"error","error":'
                '{"code":"gateway_error","message":"private upstream detail"}}'
            )
            yield "data: [DONE]"

    class _Client:
        def stream(self, method, url, headers=None, json=None):
            return _Response()

    revisions = []

    async def sink(revision):
        revisions.append(revision)

    result = asyncio.run(
        openrouter.stream_transcribe(
            cast(Any, _Client()),
            "https://example.test",
            {},
            {"stream": True},
            1.0,
            revision_sink=sink,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.PROVIDER
    assert result.failure.code is FailureCode.PROVIDER_ERROR
    assert result.failure.provider_code == "gateway_error"
    assert "private upstream detail" not in result.failure.safe_message
    assert revisions == []


def test_stream_transcribe_rejects_malformed_success_payload():
    class _Response:
        status_code = 200
        http_version = "HTTP/2"

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def aiter_lines(self):
            yield "data: not-json"
            yield "data: [DONE]"

    class _Client:
        def stream(self, method, url, headers=None, json=None):
            return _Response()

    result = asyncio.run(
        openrouter.stream_transcribe(
            cast(Any, _Client()),
            "https://example.test",
            {},
            {"stream": True},
            1.0,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.RESPONSE
    assert result.failure.code is FailureCode.RESPONSE_PARSE_ERROR


def test_stream_transcribe_rejects_done_event_without_text():
    class _Response:
        status_code = 200
        http_version = "HTTP/2"

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def aiter_lines(self):
            yield 'data: {"type":"transcript.text.done"}'

    class _Client:
        def stream(self, method, url, headers=None, json=None):
            return _Response()

    result = asyncio.run(
        openrouter.stream_transcribe(
            cast(Any, _Client()),
            "https://example.test",
            {},
            {"stream": True},
            1.0,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.code is FailureCode.RESPONSE_PARSE_ERROR


def test_stream_transcribe_distinguishes_confirmed_empty_from_missing_completion():
    class _Response:
        status_code = 200
        http_version = "HTTP/2"

        def __init__(self, lines):
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def aiter_lines(self):
            for line in self._lines:
                yield line

    class _Client:
        def __init__(self, lines):
            self._lines = lines

        def stream(self, method, url, headers=None, json=None):
            return _Response(self._lines)

    empty_result = asyncio.run(
        openrouter.stream_transcribe(
            cast(Any, _Client(["data: [DONE]"])),
            "https://example.test",
            {},
            {"stream": True},
            1.0,
        )
    )
    incomplete_result = asyncio.run(
        openrouter.stream_transcribe(
            cast(
                Any,
                _Client(['data: {"type":"transcript.text.delta","delta":"hi"}']),
            ),
            "https://example.test",
            {},
            {"stream": True},
            1.0,
        )
    )

    assert empty_result.outcome is TranscriptionOutcome.EMPTY
    assert incomplete_result.outcome is TranscriptionOutcome.FAILURE
    assert incomplete_result.text == ""
    assert incomplete_result.failure is not None
    assert incomplete_result.failure.code is FailureCode.PROTOCOL_ERROR


def test_stream_transcribe_maps_empty_network_exception_without_error_text(monkeypatch):
    from unittest.mock import Mock

    log = Mock()
    monkeypatch.setattr(openrouter._LOGGER, "debug", log)

    class _Response:
        async def __aenter__(self):
            raise httpx.ReadError("")

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _Client:
        def stream(self, method, url, headers=None, json=None):
            return _Response()

    result = asyncio.run(
        openrouter.stream_transcribe(
            cast(Any, _Client()),
            "https://example.test",
            {},
            {
                "stream": True,
                "provider": {
                    "options": {
                        "openai": {
                            "prompt": "private meeting context",
                            "keywords": ["secret-product"],
                        }
                    }
                },
            },
            1.0,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.CONNECTION
    assert result.failure.code is FailureCode.CONNECT_FAILED
    assert result.failure.safe_message
    log.assert_called_once()
    assert "private meeting context" not in str(log.call_args)
    assert "secret-product" not in str(log.call_args)


def test_transcribe_with_retries_returns_missing_credential_failure(monkeypatch):
    monkeypatch.setattr(openrouter, "get_api_key", lambda: "")

    result = asyncio.run(
        openrouter.transcribe_with_retries(
            io.BytesIO(b"audio"),
            "audio/wav",
            "task",
            1.0,
            2.0,
            2,
            0.0,
        )
    )

    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.text == ""
    assert result.failure is not None
    assert result.failure.category is FailureCategory.CONFIGURATION
    assert result.failure.code is FailureCode.MISSING_CREDENTIAL
    assert result.timing.submitted_at is None
    assert result.transport["attempts"] == 0


def test_transcribe_with_retries_marks_reset_revision_as_revisable(monkeypatch):
    monkeypatch.setattr(openrouter, "get_api_key", lambda: "key")
    monkeypatch.setattr(openrouter, "get_http_client", lambda: cast(Any, object()))
    monkeypatch.setattr(openrouter.random, "uniform", lambda start, stop: 0.0)

    async def close_client():
        return None

    monkeypatch.setattr(openrouter, "close_http_client", close_client)
    calls = 0

    async def stream_transcribe(
        client,
        url,
        headers,
        request_body,
        time_start,
        *,
        revision_sink=None,
    ):
        nonlocal calls
        calls += 1
        assert revision_sink is not None
        text = "first attempt" if calls == 1 else "second attempt"
        await revision_sink(
            TranscriptionRevision(text, RevisionStability.APPEND_ONLY, calls)
        )
        timing = TranscriptionTiming(time_start, time_start + 0.1, time_start + 0.2)
        if calls == 1:
            return TranscriptionResult.failure(
                TranscriptionFailure.create(
                    FailureCategory.HTTP,
                    FailureCode.UPSTREAM_UNAVAILABLE,
                    "OpenRouter 转录服务暂时不可用",
                    retryable=True,
                    http_status=503,
                ),
                timing,
                transport={"provider": "openrouter", "http_status": 503},
            )
        return TranscriptionResult.success(
            "second attempt completed",
            timing,
            transport={"provider": "openrouter", "http_status": 200},
        )

    monkeypatch.setattr(openrouter, "stream_transcribe", stream_transcribe)
    revisions = []

    async def sink(revision):
        revisions.append(revision)

    result = asyncio.run(
        openrouter.transcribe_with_retries(
            io.BytesIO(b"audio"),
            "audio/wav",
            "task",
            1.0,
            2.0,
            2,
            0.0,
            revision_sink=sink,
        )
    )

    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.transport["attempts"] == 2
    assert [revision.stability for revision in revisions] == [
        RevisionStability.APPEND_ONLY,
        RevisionStability.REVISABLE,
    ]


def test_flat_prompt_survives_route_projection():
    target = BackendTarget(
        gateway="openrouter",
        endpoint="file_upload",
        provider_slug="groq",
        profile_id="openrouter.groq",
    )
    projection = BackendProjection(target=target, payload={"prompt": "vocab"})
    assert openrouter.build_provider_options_from_projections((projection,)) == {
        "groq": {"prompt": "vocab"}
    }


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
