from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import random
import time
from collections.abc import Iterable, Mapping
from typing import Any, Optional

import httpx

from src.infra.user_lexicon import load_words
from src.provider.domain import (
    FailureCategory,
    FailureCode,
    RevisionSink,
    RevisionStability,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.provider.provider_settings import (
    get_float as ps_get_float,
    get_context_prompt as ps_get_context_prompt,
    get_prompt as ps_get_prompt,
    get_str as ps_get_str,
    get_value as ps_get_value,
)
from src.transcribe.contracts import BackendProjection

_HTTP_CLIENT: Optional[httpx.AsyncClient] = None
_HTTP2_ENABLED = True
_REQUEST_SEQ = 0
_LOGGER = logging.getLogger("capswriter.transcribe.openrouter")


def _clean_base_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def get_api_key() -> str:
    return ps_get_str("api_key", env="OPENROUTER_API_KEY", default="") or ""


def get_model() -> str:
    return (
        ps_get_str("model", env="OPENROUTER_TRANSCRIBE_MODEL", default="google/chirp-3")
        or "google/chirp-3"
    )


def get_base_url() -> str:
    default = "https://openrouter.ai"
    return _clean_base_url(
        ps_get_str("base_url", env="OPENROUTER_BASE_URL", default=default) or default
    )


def get_language() -> str | None:
    return ps_get_str("language", env="OPENROUTER_TRANSCRIBE_LANGUAGE", default=None)


def get_temperature() -> float | None:
    return ps_get_float(
        "temperature", env="OPENROUTER_TRANSCRIBE_TEMPERATURE", default=None
    )


def get_timeout_seconds() -> float:
    raw = ps_get_float(
        "timeout_seconds", env="OPENROUTER_TIMEOUT_SECONDS", default=30.0
    )
    try:
        return min(30.0, max(1.0, float(raw or 30.0)))
    except Exception:
        return 30.0


def get_site_url() -> str | None:
    return ps_get_str("site_url", env="OPENROUTER_SITE_URL", default=None)


def get_site_name() -> str | None:
    return ps_get_str("site_name", env="OPENROUTER_SITE_NAME", default=None)


def get_configured_audio_format() -> str | None:
    return ps_get_str("audio_format", env="OPENROUTER_AUDIO_FORMAT", default="auto")


def get_prompt_provider_slug() -> str:
    return (
        ps_get_str(
            "prompt_provider_slug",
            env="OPENROUTER_PROMPT_PROVIDER_SLUG",
            default="google-vertex",
        )
        or "google-vertex"
    )


def should_send_prompt() -> bool:
    raw = ps_get_str("send_prompt", env="OPENROUTER_SEND_PROMPT", default="true")
    return (raw or "").strip().lower() in {"1", "true", "yes", "on"}


def get_prompt_option_shape() -> str:
    shape = ps_get_str(
        "prompt_option_shape",
        env="OPENROUTER_PROMPT_OPTION_SHAPE",
        default="auto",
    )
    return (shape or "auto").strip().lower()


def infer_prompt_option_shape(
    model: str | None = None, provider_slug: str | None = None
) -> str:
    """Resolve only explicitly configured or backend-slug-specific shapes.

    ``model`` remains accepted for source compatibility but is deliberately
    ignored: an OpenRouter model namespace is not evidence of the backend that
    will execute the transcription.
    """

    del model
    shape = get_prompt_option_shape()
    if shape != "auto":
        return shape

    slug = (provider_slug or get_prompt_provider_slug()).strip().lower()
    if slug in {"openai", "groq"}:
        return "openai_transcription"
    if slug == "google-vertex":
        return "google_speech_v2"
    return "flat"


def _merge_nested_dict(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge_nested_dict(base[key], value)
        else:
            base[key] = value
    return base


def build_google_speech_v2_options(prompt: str | None = None) -> dict[str, Any]:
    config: dict[str, Any] = {}
    if prompt:
        config["features"] = {
            "customPromptConfig": {
                "customPrompt": prompt,
            }
        }
    return {"config": config} if config else {}


def build_prompt_provider_options(prompt: str) -> dict[str, Any]:
    shape = infer_prompt_option_shape()
    if shape in {
        "prompt",
        "flat",
        "simple",
        "openai",
        "openai_transcription",
        "openai_transcriptions",
    }:
        return {"prompt": prompt}
    if shape in {"custom_prompt", "customprompt"}:
        return {"customPrompt": prompt}
    if shape in {"custom_prompt_config", "custompromptconfig"}:
        return {"customPromptConfig": {"customPrompt": prompt}}

    return build_google_speech_v2_options(prompt)


def get_context_languages() -> list[str]:
    raw = ps_get_value("languages", env=None, default=["zh-cn", "en"])
    if isinstance(raw, str):
        values = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        values = raw
    else:
        return []
    return [str(value).strip().lower() for value in values if str(value).strip()]


def get_context_keywords() -> list[str]:
    keywords: list[str] = []
    for value in load_words():
        keyword = str(value).strip()
        if keyword and not any(char in keyword for char in "<>\r\n"):
            keywords.append(keyword)
    return list(dict.fromkeys(keywords))


def build_gpt_transcribe_context_options() -> dict[str, Any]:
    options: dict[str, Any] = {}
    if should_send_prompt():
        prompt = ps_get_context_prompt().strip()
        if prompt:
            options["prompt"] = prompt
        keywords = get_context_keywords()
        if keywords:
            options["keywords"] = keywords
    languages = get_context_languages()
    if languages:
        options["languages"] = languages
    return options


def build_provider_options() -> dict[str, Any] | None:
    shape = infer_prompt_option_shape()
    if shape == "gpt_transcribe_context":
        return build_gpt_transcribe_context_options() or None

    options: dict[str, Any] = {}
    if shape == "google_speech_v2":
        options = build_google_speech_v2_options()

    if should_send_prompt():
        prompt = ps_get_prompt()
        if prompt:
            _merge_nested_dict(options, build_prompt_provider_options(prompt))

    return options or None


def build_headers(api_key: str) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    site_url = get_site_url()
    if site_url:
        headers["HTTP-Referer"] = site_url
    site_name = get_site_name()
    if site_name:
        headers["X-OpenRouter-Title"] = site_name
    return headers


def build_limits() -> httpx.Limits:
    return httpx.Limits(max_keepalive_connections=5, max_connections=10)


def get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None:
        _HTTP_CLIENT = httpx.AsyncClient(
            http2=_HTTP2_ENABLED,
            timeout=httpx.Timeout(get_timeout_seconds()),
            limits=build_limits(),
        )
    return _HTTP_CLIENT


async def close_http_client() -> None:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is not None:
        await _HTTP_CLIENT.aclose()
        _HTTP_CLIENT = None


def _next_request_id() -> str:
    global _REQUEST_SEQ
    _REQUEST_SEQ += 1
    return f"or-{_REQUEST_SEQ:05d}"


def _encode_audio(payload_buf: io.BytesIO) -> str:
    if hasattr(payload_buf, "seek"):
        payload_buf.seek(0)
    raw = payload_buf.read()
    return base64.b64encode(raw).decode("ascii")


def infer_audio_format(payload_mime: str) -> str:
    mime = (payload_mime or "").strip().lower()
    configured = (get_configured_audio_format() or "auto").strip().lower()
    if configured and configured != "auto":
        return configured
    if mime in {"audio/mpeg", "audio/mp3", "audio/x-mpeg"}:
        return "mp3"
    if mime in {"audio/wav", "audio/wave", "audio/x-wav"}:
        return "wav"
    return "wav"


def build_provider_options_from_projections(
    projections: Iterable[BackendProjection],
) -> dict[str, dict[str, Any]]:
    """Build ``provider.options`` strictly from matching route projections."""

    options_by_slug: dict[str, dict[str, Any]] = {}
    for projection in projections:
        if projection.target.gateway != "openrouter":
            continue
        slug = (projection.target.provider_slug or "").strip()
        if not slug or not projection.payload:
            continue
        existing = options_by_slug.setdefault(slug, {})
        _merge_nested_dict(existing, dict(projection.payload))
    return options_by_slug


def build_provider_route_envelope(
    routing_settings: Mapping[str, Any] | None,
    projections: Iterable[BackendProjection],
) -> dict[str, Any]:
    """Preserve explicit route controls and merge projected backend options.

    Existing ``provider.options`` values are intentionally not copied: semantic
    controls have one source of truth in the prepared route projections.
    """

    source: Mapping[str, Any] = routing_settings or {}
    nested_routing = source.get("routing")
    nested_provider = source.get("provider")
    if isinstance(nested_routing, Mapping):
        source = nested_routing
    elif isinstance(nested_provider, Mapping):
        source = nested_provider

    envelope: dict[str, Any] = {}
    for key in ("only", "order"):
        raw = source.get(key)
        if isinstance(raw, str):
            values = [item.strip() for item in raw.split(",") if item.strip()]
        elif isinstance(raw, (list, tuple)):
            values = [str(item).strip() for item in raw if str(item).strip()]
        else:
            values = []
        if values:
            envelope[key] = list(dict.fromkeys(values))

    allow_fallbacks = source.get("allow_fallbacks")
    if isinstance(allow_fallbacks, bool):
        envelope["allow_fallbacks"] = allow_fallbacks

    provider_options = build_provider_options_from_projections(projections)
    if provider_options:
        envelope["options"] = provider_options
    return envelope


def build_request_body(
    payload_mime: str,
    audio_b64: str,
    *,
    model: str | None = None,
    backend_projections: Iterable[BackendProjection] = (),
    common_fields: Mapping[str, Any] | None = None,
    provider_routing: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    resolved_model = model or get_model()
    body: dict[str, Any] = {
        "model": resolved_model,
        "input_audio": {
            "data": audio_b64,
            "format": infer_audio_format(payload_mime),
        },
        "stream": True,
    }

    temperature = get_temperature()
    if temperature is not None:
        body["temperature"] = float(temperature)

    if resolved_model.strip().lower() != "openai/gpt-transcribe":
        language = get_language()
        if language:
            body["language"] = language

    if common_fields:
        for key, value in common_fields.items():
            if key not in {"model", "input_audio", "provider"} and value is not None:
                body[key] = value

    provider_envelope = build_provider_route_envelope(
        provider_routing,
        backend_projections,
    )
    if provider_envelope:
        body["provider"] = provider_envelope

    return body


def _extract_stream_text(event: Any) -> tuple[str | None, bool]:
    """Return (text, is_append_only_delta) from an OpenRouter STT event."""
    if isinstance(event, str):
        return event, False
    if not isinstance(event, dict):
        return None, False

    event_type = str(event.get("type") or "")
    if event_type == "error" or event_type.endswith(".failed"):
        return None, False
    if event_type == "transcript.text.delta" and isinstance(event.get("delta"), str):
        return event["delta"], True
    if event_type == "transcript.text.done" and isinstance(event.get("text"), str):
        return event["text"], False
    if isinstance(event.get("delta"), str):
        return event["delta"], True
    if isinstance(event.get("text"), str):
        return event["text"], False
    return None, False


async def _emit_transcript_revision(
    revision_sink: RevisionSink | None,
    text: str,
) -> None:
    if revision_sink is None or not text.strip():
        return
    await revision_sink(
        TranscriptionRevision(
            text=text,
            stability=RevisionStability.APPEND_ONLY,
        )
    )


def _timing(
    started_at: float,
    submitted_at: float | None,
    completed_at: float | None = None,
) -> TranscriptionTiming:
    return TranscriptionTiming(
        started_at=started_at,
        submitted_at=submitted_at,
        completed_at=completed_at if completed_at is not None else time.time(),
    )


def _transport(*, http_status: int | None, http2: bool) -> dict[str, Any]:
    return {
        "provider": "openrouter",
        "http_status": http_status,
        "http2": http2,
    }


def _http_failure(status_code: int) -> TranscriptionFailure:
    if status_code == 401:
        return TranscriptionFailure.create(
            FailureCategory.AUTHENTICATION,
            FailureCode.AUTHENTICATION_FAILED,
            "OpenRouter 身份验证失败",
            retryable=False,
            http_status=status_code,
        )
    if status_code == 403:
        return TranscriptionFailure.create(
            FailureCategory.AUTHORIZATION,
            FailureCode.PERMISSION_DENIED,
            "OpenRouter 拒绝了当前请求",
            retryable=False,
            http_status=status_code,
        )
    if status_code == 408:
        return TranscriptionFailure.create(
            FailureCategory.TIMEOUT,
            FailureCode.TIMED_OUT,
            "OpenRouter 转录请求超时",
            retryable=True,
            http_status=status_code,
        )
    if status_code == 429:
        return TranscriptionFailure.create(
            FailureCategory.RATE_LIMIT,
            FailureCode.RATE_LIMITED,
            "OpenRouter 请求过于频繁，请稍后重试",
            retryable=True,
            http_status=status_code,
        )
    if status_code >= 500:
        return TranscriptionFailure.create(
            FailureCategory.HTTP,
            FailureCode.UPSTREAM_UNAVAILABLE,
            "OpenRouter 转录服务暂时不可用",
            retryable=True,
            http_status=status_code,
        )
    return TranscriptionFailure.create(
        FailureCategory.HTTP,
        FailureCode.HTTP_ERROR,
        "OpenRouter 转录请求失败",
        retryable=False,
        http_status=status_code,
    )


def _provider_code(value: Any) -> str | None:
    if not isinstance(value, Mapping):
        return None
    for key in ("code", "type"):
        code = value.get(key)
        if code is not None and str(code).strip():
            return str(code)
    return None


def _provider_failure(
    value: Any,
    *,
    http_status: int | None,
) -> TranscriptionFailure:
    code = _provider_code(value)
    normalized_code = (code or "").strip().lower().replace("-", "_")
    retryable = http_status is not None and http_status >= 500
    retryable = retryable or any(
        token in normalized_code
        for token in (
            "rate_limit",
            "timeout",
            "temporarily_unavailable",
            "upstream_unavailable",
            "overloaded",
            "internal_error",
        )
    )
    return TranscriptionFailure.create(
        FailureCategory.PROVIDER,
        FailureCode.PROVIDER_ERROR,
        "OpenRouter 转录服务返回错误",
        retryable=retryable,
        http_status=http_status,
        provider_code=code,
    )


def _exception_failure(exc: BaseException) -> TranscriptionFailure:
    if isinstance(exc, httpx.TimeoutException):
        return TranscriptionFailure.create(
            FailureCategory.TIMEOUT,
            FailureCode.TIMED_OUT,
            "OpenRouter 转录请求超时",
            retryable=True,
        )
    if isinstance(exc, httpx.RemoteProtocolError):
        return TranscriptionFailure.create(
            FailureCategory.PROTOCOL,
            FailureCode.PROTOCOL_ERROR,
            "OpenRouter 转录连接协议错误",
            retryable=True,
        )
    if isinstance(exc, (httpx.NetworkError, OSError)):
        return TranscriptionFailure.create(
            FailureCategory.CONNECTION,
            FailureCode.CONNECT_FAILED,
            "无法连接 OpenRouter 转录服务",
            retryable=True,
        )
    return TranscriptionFailure.create(
        FailureCategory.INTERNAL,
        FailureCode.INTERNAL_ERROR,
        "OpenRouter 转录处理失败",
        retryable=False,
    )


def _response_failure(
    failure: TranscriptionFailure,
    timing: TranscriptionTiming,
    *,
    http_status: int | None,
    http2: bool,
) -> TranscriptionResult:
    return TranscriptionResult.failure(
        failure,
        timing,
        transport=_transport(http_status=http_status, http2=http2),
    )


async def stream_transcribe(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    request_body: dict[str, Any],
    time_start: float,
    *,
    revision_sink: RevisionSink | None = None,
) -> TranscriptionResult:
    t_submit = time.time()
    current_text = ""
    last_emit = 0.0
    last_emitted_text = ""
    saw_delta = False
    saw_terminal = False
    status_code: int | None = None
    http2_flag = False

    try:
        async with client.stream(
            "POST", url, headers=headers, json=request_body
        ) as resp:
            status_code = resp.status_code
            http2_flag = resp.http_version == "HTTP/2"
            if not 200 <= status_code < 300:
                await resp.aread()
                timing = _timing(time_start, t_submit)
                return _response_failure(
                    _http_failure(status_code),
                    timing,
                    http_status=status_code,
                    http2=http2_flag,
                )

            async for raw_line in resp.aiter_lines():
                line = raw_line.strip()
                if not line or line.startswith(":") or line.startswith("event:"):
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                if line in {"[DONE]", "DONE"}:
                    saw_terminal = True
                    break
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    failure = TranscriptionFailure.create(
                        FailureCategory.RESPONSE,
                        FailureCode.RESPONSE_PARSE_ERROR,
                        "OpenRouter 转录响应无法解析",
                        retryable=False,
                        http_status=status_code,
                    )
                    return _response_failure(
                        failure,
                        _timing(time_start, t_submit),
                        http_status=status_code,
                        http2=http2_flag,
                    )

                event_type = (
                    str(event.get("type") or "") if isinstance(event, Mapping) else ""
                )
                error_value = event.get("error") if isinstance(event, Mapping) else None
                if (
                    event_type == "error"
                    or event_type.endswith(".failed")
                    or error_value is not None
                ):
                    return _response_failure(
                        _provider_failure(
                            error_value if error_value is not None else event,
                            http_status=status_code,
                        ),
                        _timing(time_start, t_submit),
                        http_status=status_code,
                        http2=http2_flag,
                    )

                if event_type == "transcript.text.done" and not isinstance(
                    event.get("text"), str
                ):
                    failure = TranscriptionFailure.create(
                        FailureCategory.RESPONSE,
                        FailureCode.RESPONSE_PARSE_ERROR,
                        "OpenRouter 转录响应缺少最终文本",
                        retryable=False,
                        http_status=status_code,
                    )
                    return _response_failure(
                        failure,
                        _timing(time_start, t_submit),
                        http_status=status_code,
                        http2=http2_flag,
                    )

                text_part, is_delta = _extract_stream_text(event)
                if event_type == "transcript.text.done":
                    saw_terminal = True
                if text_part is None:
                    continue
                saw_delta = saw_delta or is_delta
                current_text = current_text + text_part if is_delta else text_part

                now = time.time()
                if is_delta and current_text and now - last_emit >= 0.05:
                    last_emit = now
                    await _emit_transcript_revision(revision_sink, current_text)
                    last_emitted_text = current_text

            if not saw_terminal:
                failure = TranscriptionFailure.create(
                    FailureCategory.PROTOCOL,
                    FailureCode.PROTOCOL_ERROR,
                    "OpenRouter 转录流未正常完成",
                    retryable=True,
                    http_status=status_code,
                )
                return _response_failure(
                    failure,
                    _timing(time_start, t_submit),
                    http_status=status_code,
                    http2=http2_flag,
                )

            if saw_delta and current_text and current_text != last_emitted_text:
                await _emit_transcript_revision(revision_sink, current_text)

        timing = _timing(time_start, t_submit)
        transport = _transport(http_status=status_code, http2=http2_flag)
        if current_text.strip():
            return TranscriptionResult.success(
                current_text,
                timing,
                transport=transport,
            )
        return TranscriptionResult.empty(timing, transport=transport)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        failure = _exception_failure(exc)
        log = _LOGGER.debug if failure.retryable else _LOGGER.error
        log(
            "OpenRouter transcription transport failed request_error_type=%s",
            type(exc).__name__,
            exc_info=True,
        )
        return _response_failure(
            failure,
            _timing(time_start, t_submit),
            http_status=status_code,
            http2=http2_flag,
        )


def _compact_json(value: Any, max_chars: int = 4000) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except Exception:
        text = str(value)
    if len(text) > max_chars:
        return text[: max_chars - 3] + "..."
    return text


def _safe_request_summary(request_body: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "model": request_body.get("model"),
        "language": request_body.get("language"),
    }
    input_audio = request_body.get("input_audio")
    if isinstance(input_audio, dict):
        data = input_audio.get("data")
        summary["input_audio"] = {
            "format": input_audio.get("format"),
            "data_b64_len": len(data) if isinstance(data, str) else None,
        }
    if "provider" in request_body:
        provider = request_body.get("provider")
        option_summary: dict[str, Any] = {}
        if isinstance(provider, dict) and isinstance(provider.get("options"), dict):
            for slug, options in provider["options"].items():
                if not isinstance(options, dict):
                    continue
                option_summary[str(slug)] = {
                    "keys": sorted(str(key) for key in options),
                    "keywords_count": (
                        len(options.get("keywords", []))
                        if isinstance(options.get("keywords"), list)
                        else 0
                    ),
                }
        summary["provider"] = {"options": option_summary}
    if "temperature" in request_body:
        summary["temperature"] = request_body.get("temperature")
    return summary


def _with_attempt_count(
    result: TranscriptionResult,
    attempts: int,
) -> TranscriptionResult:
    transport = dict(result.transport)
    transport["attempts"] = attempts
    return TranscriptionResult(
        result.outcome,
        result.text,
        result.timing,
        _failure=result.failure,
        cancellation=result.cancellation,
        transport=transport,
        model=result.model,
    )


async def transcribe_with_retries(
    payload_buf: io.BytesIO,
    payload_mime: str,
    task_id: str,
    time_start: float,
    record_stop: float,
    max_retries: int,
    base_delay: float,
    *,
    revision_sink: RevisionSink | None = None,
    model: str | None = None,
    backend_projections: Iterable[BackendProjection] = (),
    common_fields: Mapping[str, Any] | None = None,
    provider_routing: Mapping[str, Any] | None = None,
) -> TranscriptionResult:
    api_key = get_api_key()
    now = time.time()
    if not api_key:
        failure = TranscriptionFailure.create(
            FailureCategory.CONFIGURATION,
            FailureCode.MISSING_CREDENTIAL,
            "OpenRouter API key 未配置",
            retryable=False,
        )
        return TranscriptionResult.failure(
            failure,
            _timing(time_start, None, now),
            transport={"provider": "openrouter", "attempts": 0, "http2": False},
        )

    try:
        url = f"{get_base_url()}/api/v1/audio/transcriptions"
        audio_b64 = _encode_audio(payload_buf)
        request_body = build_request_body(
            payload_mime,
            audio_b64,
            model=model,
            backend_projections=backend_projections,
            common_fields=common_fields,
            provider_routing=provider_routing,
        )
        headers = build_headers(api_key)
    except Exception as exc:
        _LOGGER.exception(
            "OpenRouter transcription request preparation failed error_type=%s",
            type(exc).__name__,
        )
        failure = TranscriptionFailure.create(
            FailureCategory.INPUT,
            FailureCode.INVALID_INPUT,
            "OpenRouter 转录输入无效",
            retryable=False,
        )
        return TranscriptionResult.failure(
            failure,
            _timing(time_start, None),
            transport={"provider": "openrouter", "attempts": 0, "http2": False},
        )

    last_revision_text = ""

    async def emit_revision(revision: TranscriptionRevision) -> None:
        nonlocal last_revision_text
        if revision_sink is None:
            return
        stability = revision.stability
        if last_revision_text and not revision.text.startswith(last_revision_text):
            stability = RevisionStability.REVISABLE
        last_revision_text = revision.text
        await revision_sink(
            TranscriptionRevision(
                text=revision.text,
                stability=stability,
                emitted_at=revision.emitted_at,
            )
        )

    retry_count = max(1, int(max_retries))
    for attempt in range(retry_count):
        request_id = _next_request_id()
        try:
            client = get_http_client()
            result = await stream_transcribe(
                client,
                url,
                headers,
                request_body,
                time_start,
                revision_sink=emit_revision if revision_sink is not None else None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.exception(
                "OpenRouter transcription attempt setup failed "
                "request_id=%s task_id=%s attempt=%d error_type=%s",
                request_id,
                task_id,
                attempt + 1,
                type(exc).__name__,
            )
            result = TranscriptionResult.failure(
                _exception_failure(exc),
                _timing(time_start, None),
                transport=_transport(http_status=None, http2=False),
            )

        if result.failure is None or not result.failure.retryable:
            return _with_attempt_count(result, attempt + 1)

        if attempt + 1 < retry_count:
            try:
                await close_http_client()
            except Exception as exc:
                _LOGGER.warning(
                    "OpenRouter HTTP client cleanup failed request_id=%s error_type=%s",
                    request_id,
                    type(exc).__name__,
                    exc_info=True,
                )
            delay = base_delay * (2**attempt) + random.uniform(0.0, 0.1)
            _LOGGER.debug(
                "OpenRouter transcription retry scheduled "
                "request_id=%s task_id=%s attempt=%d/%d category=%s code=%s",
                request_id,
                task_id,
                attempt + 1,
                retry_count,
                result.failure.category.value,
                result.failure.code.value,
            )
            await asyncio.sleep(delay)
            continue

        return _with_attempt_count(result, attempt + 1)

    raise AssertionError("OpenRouter retry loop did not produce a result")


def http2_enabled() -> bool:
    return _HTTP2_ENABLED
