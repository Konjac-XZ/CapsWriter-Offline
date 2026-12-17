from __future__ import annotations

import asyncio
import io
import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from src.provider.domain import (
    FailureCode,
    ModelRef,
    TranscriptionOutcome,
    TranscriptionRequest,
)
from src.provider.provider_config import ProviderManager
from src.transcribe.contracts import (
    HotwordHint,
    RecognitionContext,
    RecognitionOptions,
    TimestampGranularity,
)
from src.transcribe.gemini import gemini_interactions_http as interactions
from src.transcribe.gemini import gemini_transcribe_http as legacy_gemini
from src.transcribe.providers import GeminiProvider


def _model(tmp_path: Path):
    config_dir = Path(__file__).resolve().parents[1] / "config" / "providers"
    manager = ProviderManager(config_dir, state_path=tmp_path / "state.yaml")
    assert ModelRef("gemini", "gemini-3.5-transcribe") in {
        item["ref"] for item in manager.list_models()
    }
    return manager.resolve_model(ModelRef("gemini", "gemini-3.5-transcribe"))


def _run_provider(model, *, context=None, options=None, attempts=1):
    started = time.time()
    request = TranscriptionRequest(
        payload_buf=io.BytesIO(b"audio bytes"),
        payload_mime="audio/mpeg",
        task_id="gemini-3.5-test",
        time_start=started,
        record_stop=started,
        max_retries=attempts,
        base_delay=0.0,
        model=model,
        context=context or RecognitionContext(),
        options=options or RecognitionOptions(),
    )
    return asyncio.run(GeminiProvider().transcribe_request(request))


def _mock_client(monkeypatch, handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(interactions, "get_api_key", lambda: "test-key")
    monkeypatch.setattr(interactions, "get_base_url", lambda: "https://gemini.test")
    monkeypatch.setattr(interactions, "get_http_client", lambda: client)
    return client


def test_custom_gemini_catalog_keeps_its_declared_models_and_visibility(
    tmp_path,
) -> None:
    config_dir = tmp_path / "providers"
    config_dir.mkdir()
    (config_dir / "gemini.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "Google Gemini",
                "type": "gemini",
                "hidden": True,
                "settings": {
                    "model": "gemini-3-flash-preview",
                    "base_url": "http://private-proxy.invalid",
                },
                "models": {
                    "default": {
                        "name": "Gemini Flash",
                        "upstream_model": "gemini-3-flash-preview",
                        "modes": {"file_upload": {}},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    manager = ProviderManager(config_dir, state_path=tmp_path / "state.yaml")

    assert manager.providers["gemini"].hidden is True
    assert manager.list_models() == []
    assert [
        item["ref"].model_id for item in manager.list_models(include_hidden=True)
    ] == ["default"]


def test_local_gemini_transcribe_model_uses_its_configured_settings(
    tmp_path,
) -> None:
    resolved = _model(tmp_path)

    assert resolved.upstream_model == "gemini-3.5-transcribe"
    assert resolved.settings["base_url"] == "https://generativelanguage.googleapis.com"
    assert resolved.settings["interactions_timeout_seconds"] == 300
    assert resolved.settings["transcription_mode"] == "smart"
    assert resolved.settings["custom_vocabulary_limit"] == 100
    assert resolved.settings["api_surface"] == "interactions"
    assert GeminiProvider().resolve_execution_plan(resolved).targets[0].profile_id == (
        "gemini_transcribe"
    )


def test_gemini_api_surface_routes_a_different_model_name(
    monkeypatch, tmp_path
) -> None:
    original = _model(tmp_path)
    renamed = replace(
        original,
        upstream_model="future-transcribe",
        settings={**original.settings, "model": "future-transcribe"},
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/upload/v1beta/files":
            return httpx.Response(
                200, headers={"x-goog-upload-url": "https://gemini.test/upload/session"}
            )
        if request.url.path == "/upload/session":
            return httpx.Response(
                200,
                json={"file": {"uri": "gs://audio/file", "name": "files/abc"}},
            )
        if request.url.path == "/v1beta/interactions":
            return httpx.Response(
                200, json={"status": "completed", "output_text": "Renamed model"}
            )
        if request.url.path == "/v1beta/files/abc":
            return httpx.Response(204)
        raise AssertionError(request.url)

    client = _mock_client(monkeypatch, handler)
    try:
        result = _run_provider(renamed)
    finally:
        asyncio.run(client.aclose())

    assert GeminiProvider().resolve_execution_plan(renamed).targets[0].profile_id == (
        "gemini_transcribe"
    )
    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "Renamed model"
    assert any(request.url.path == "/v1beta/interactions" for request in requests)


def test_gemini_rejects_unknown_api_surface(tmp_path) -> None:
    original = _model(tmp_path)
    invalid = replace(original, settings={**original.settings, "api_surface": "other"})

    with pytest.raises(ValueError, match="Unsupported Gemini API surface"):
        GeminiProvider().resolve_execution_plan(invalid)


def test_google_api_key_fallback_with_empty_gemini_setting(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "fallback-key")
    monkeypatch.setattr(legacy_gemini, "ps_get_str", lambda *_args, **_kwargs: "")

    assert legacy_gemini.get_api_key() == "fallback-key"


def test_transcribe_uses_native_fields_and_deletes_uploaded_audio(
    monkeypatch, tmp_path
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/upload/v1beta/files":
            return httpx.Response(
                200, headers={"x-goog-upload-url": "https://gemini.test/upload/session"}
            )
        if request.url.path == "/upload/session":
            return httpx.Response(
                200,
                json={"file": {"uri": "gs://audio/file", "name": "files/abc"}},
            )
        if request.url.path == "/v1beta/interactions":
            return httpx.Response(
                200, json={"status": "completed", "output_text": "Hello world"}
            )
        if request.url.path == "/v1beta/files/abc":
            return httpx.Response(204)
        raise AssertionError(request.url)

    client = _mock_client(monkeypatch, handler)
    try:
        result = _run_provider(
            _model(tmp_path),
            context=RecognitionContext(
                hotwords=(HotwordHint("CapsWriter"),),
                language_hints=("zh-cn", "en"),
                background="Do not send this as a prompt.",
            ),
        )
    finally:
        asyncio.run(client.aclose())

    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.text == "Hello world"
    assert result.model["upstream_model"] == "gemini-3.5-transcribe"
    assert [request.method for request in requests] == [
        "POST",
        "POST",
        "POST",
        "DELETE",
    ]
    assert requests[1].content == b"audio bytes"
    body = json.loads(requests[2].content)
    assert body == {
        "model": "gemini-3.5-transcribe",
        "input": [
            {"type": "audio", "uri": "gs://audio/file", "mime_type": "audio/mpeg"}
        ],
        "generation_config": {
            "transcription_config": {
                "language_codes": ["cmn-Hans-CN", "en-US"],
                "mode": "smart",
                "custom_vocabulary": ["CapsWriter"],
            }
        },
    }
    assert "Do not send this" not in requests[2].content.decode()


def test_timestamps_and_diarization_omit_incompatible_vocabulary(tmp_path) -> None:
    model = _model(tmp_path)
    provider = GeminiProvider()
    projection = provider.prepare_request_extensions(
        model,
        RecognitionContext(hotwords=(HotwordHint("CapsWriter"),)),
        RecognitionOptions(
            timestamps=TimestampGranularity.WORD,
            diarization=True,
            disfluency_removal=True,
        ),
    ).backend_projections[0]

    assert projection.payload["transcription_config"] == {
        "mode": {
            "type": "verbatim",
            "timestamp_granularities": ["word"],
            "diarization_mode": "speaker",
        }
    }
    assert "hotwords" in projection.report.omitted
    assert "disfluency_removal" in projection.report.unsupported


@pytest.mark.parametrize(
    ("interaction_payload", "expected"),
    [
        ({"status": "completed", "output_text": ""}, TranscriptionOutcome.EMPTY),
        (
            {
                "status": "completed",
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": "step transcript"}],
                    }
                ],
            },
            TranscriptionOutcome.SUCCESS,
        ),
        ({"status": "in_progress"}, TranscriptionOutcome.FAILURE),
    ],
)
def test_interaction_response_contract(
    monkeypatch, tmp_path, interaction_payload: dict[str, Any], expected
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/upload/v1beta/files":
            return httpx.Response(
                200, headers={"x-goog-upload-url": "https://gemini.test/upload/session"}
            )
        if request.url.path == "/upload/session":
            return httpx.Response(
                200, json={"file": {"uri": "gs://audio/file", "name": "files/abc"}}
            )
        if request.url.path == "/v1beta/interactions":
            return httpx.Response(200, json=interaction_payload)
        return httpx.Response(204)

    client = _mock_client(monkeypatch, handler)
    try:
        result = _run_provider(_model(tmp_path))
    finally:
        asyncio.run(client.aclose())
    assert result.outcome is expected
    if expected is TranscriptionOutcome.FAILURE:
        assert result.failure is not None
        assert result.failure.code is FailureCode.RESPONSE_PARSE_ERROR


def test_upload_auth_failure_is_structured_and_does_not_retry(
    monkeypatch, tmp_path
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED"}})

    client = _mock_client(monkeypatch, handler)
    try:
        result = _run_provider(_model(tmp_path))
    finally:
        asyncio.run(client.aclose())
    assert result.outcome is TranscriptionOutcome.FAILURE
    assert result.failure is not None
    assert result.failure.code is FailureCode.PERMISSION_DENIED
    assert len(requests) == 1


def test_interaction_retries_rate_limit_without_reupload(monkeypatch, tmp_path) -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/upload/v1beta/files":
            return httpx.Response(
                200, headers={"x-goog-upload-url": "https://gemini.test/upload/session"}
            )
        if request.url.path == "/upload/session":
            return httpx.Response(
                200, json={"file": {"uri": "gs://audio/file", "name": "files/abc"}}
            )
        if request.url.path == "/v1beta/interactions":
            if paths.count("/v1beta/interactions") == 1:
                return httpx.Response(
                    429, json={"error": {"status": "RESOURCE_EXHAUSTED"}}
                )
            return httpx.Response(
                200, json={"status": "completed", "output_text": "Done"}
            )
        return httpx.Response(204)

    client = _mock_client(monkeypatch, handler)
    try:
        result = _run_provider(_model(tmp_path), attempts=2)
    finally:
        asyncio.run(client.aclose())
    assert result.outcome is TranscriptionOutcome.SUCCESS
    assert result.transport["attempt_count"] == 2
    assert paths == [
        "/upload/v1beta/files",
        "/upload/session",
        "/v1beta/interactions",
        "/v1beta/interactions",
        "/v1beta/files/abc",
    ]


def test_word_annotations_are_preserved(monkeypatch, tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/upload/v1beta/files":
            return httpx.Response(
                200, headers={"x-goog-upload-url": "https://gemini.test/upload/session"}
            )
        if request.url.path == "/upload/session":
            return httpx.Response(
                200, json={"file": {"uri": "gs://audio/file", "name": "files/abc"}}
            )
        if request.url.path == "/v1beta/interactions":
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output_text": "Hello",
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "Hello",
                                    "annotations": [
                                        {
                                            "type": "word_info",
                                            "text": "Hello",
                                            "speaker": "spk_1",
                                            "start_offset": "0.100s",
                                            "end_offset": "0.450s",
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
            )
        return httpx.Response(204)

    client = _mock_client(monkeypatch, handler)
    try:
        result = _run_provider(
            _model(tmp_path),
            options=RecognitionOptions(timestamps=TimestampGranularity.WORD),
        )
    finally:
        asyncio.run(client.aclose())
    assert result.transport["word_annotations"] == [
        {
            "text": "Hello",
            "speaker": "spk_1",
            "start_offset": "0.100s",
            "end_offset": "0.450s",
        }
    ]


def test_upload_limit_includes_first_attempt(monkeypatch, tmp_path):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(503)

    client = _mock_client(monkeypatch, handler)
    try:
        result = _run_provider(_model(tmp_path), attempts=1)
    finally:
        asyncio.run(client.aclose())
    assert result.failure is not None and result.failure.retryable
    assert paths == ["/upload/v1beta/files"]
