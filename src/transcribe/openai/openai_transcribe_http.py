import atexit
import io
import json
import logging
import os
import random
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import cast
from urllib.parse import urlsplit, urlunsplit

import httpx
from src.provider.domain import (
    RevisionSink,
    RevisionStability,
    TranscriptionResult,
    TranscriptionRevision,
)
from src.transcribe.contracts import PreparedRequestExtensions
from src.infra.response_parse import (
    extract_text_from_body,
    extract_json_from_labeled_line,
)

from src.infra.cosmic import console
from src.infra.runtime_logging import log_exception
from src.provider.provider_settings import (
    get_str as ps_get_str,
    get_prompt as ps_get_prompt,
    get_bool as ps_get_bool,
    get_float as ps_get_float,
)
from src.transcribe.openai.compatibility import adjust_transcription_form
from src.transcribe.openai.outcomes import (
    failure_for_exception,
    failure_for_http_status,
    provider_failure,
    response_failure,
    timing,
)
from src.transcribe.openai.request_headers import get_openai_gateway_headers


# 全局可复用 HTTP 客户端，启用 keep-alive/可选 HTTP/2，减少重复握手
_HTTP_CLIENT: httpx.AsyncClient | None = None
_HTTP2_ENABLED: bool = False
_CLIENT_GEN: int = 0
_REQUEST_SEQ: int = 0
_LOGGER = logging.getLogger("capswriter.transcribe.openai.http")


class OpenAIStreamProviderError(RuntimeError):
    def __init__(self, message: str, *, provider_code: str | None = None) -> None:
        super().__init__(message)
        self.provider_code = provider_code


class OpenAIResponseParseError(RuntimeError):
    pass


def _structured_transcript(value: Mapping[str, object]) -> str | None:
    for key in ("text", "transcript"):
        text = value.get(key)
        if isinstance(text, str):
            return text
    choices = value.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            first_mapping = cast(dict[str, object], first)
            for key in ("text", "transcript"):
                text = first_mapping.get(key)
                if isinstance(text, str):
                    return text
            message = first_mapping.get("message")
            if isinstance(message, dict):
                content = cast(dict[str, object], message).get("content")
                if isinstance(content, str):
                    return content
    return None


def get_api_base() -> str:
    base_url = ps_get_str("base_url", env="OPENAI_BASE_URL", default="") or ""
    return base_url.rstrip("/")


def build_transcriptions_url(base_url: str) -> str:
    """Build the strict OpenAI transcription endpoint without duplicating v1."""
    normalized = str(base_url or "https://api.openai.com").strip().rstrip("/")
    parts = urlsplit(normalized)
    if not parts.netloc:
        raise ValueError(f"Invalid OpenAI base URL: {base_url!r}")
    path = parts.path.rstrip("/")
    if path.endswith("/audio/transcriptions"):
        endpoint_path = path
    elif path.endswith("/v1"):
        endpoint_path = f"{path}/audio/transcriptions"
    else:
        endpoint_path = f"{path}/v1/audio/transcriptions"
    return urlunsplit((parts.scheme, parts.netloc, endpoint_path, parts.query, ""))


def _is_dashscope_compatible_base() -> bool:
    base = get_api_base().lower()
    return "dashscope.aliyuncs.com" in base or "aliyuncs.com/compatible-mode" in base


def get_api_key() -> str:
    api_key = ps_get_str("api_key", env="OPENAI_API_KEY")
    if not api_key:
        # Fail fast: require the API key to be provided via environment variable
        raise RuntimeError(
            "OPENAI_API_KEY environment variable is required but not set"
        )
    return api_key


def get_model() -> str:
    return (
        ps_get_str("model", env="TRANSCRIBE_MODEL", default="gpt-4o-transcribe")
        or "gpt-4o-transcribe"
    )


def get_prompt() -> str:
    return ps_get_prompt()


def get_temperature() -> float | None:
    val = ps_get_float("temperature", env="TRANSCRIBE_TEMPERATURE", default=None)
    return None if val is None else float(val)


def get_language() -> str:
    return (
        ps_get_str("language", env="OPENAI_TRANSCRIBE_LANGUAGE", default="zh") or "zh"
    )


def apply_request_extensions(
    data_form: dict[str, object],
    extensions: PreparedRequestExtensions | None,
) -> dict[str, object]:
    """Overlay the typed OpenAI projection on a multipart request form."""
    prepared = dict(data_form)
    if extensions is not None:
        for projection in extensions.backend_projections:
            if projection.target.profile_id.strip().lower() == "openai":
                prepared.update(projection.payload)
    return adjust_transcription_form(prepared)


def is_incremental_results_enabled() -> bool:
    return ps_get_bool("stream", env="OPENAI_TRANSCRIBE_STREAM", default=True)


def is_streaming_enabled() -> bool:
    """Backward-compatible alias for incremental transcript responses."""
    return is_incremental_results_enabled()


def should_reuse_http_client() -> bool:
    if (
        ps_get_str("reuse_http_client", env="OPENAI_REUSE_HTTP_CLIENT", default=None)
        is not None
    ):
        return ps_get_bool(
            "reuse_http_client", env="OPENAI_REUSE_HTTP_CLIENT", default=True
        )
    return True


def should_use_http2() -> bool:
    if ps_get_str("http2", env="OPENAI_HTTP2", default=None) is not None:
        return ps_get_bool("http2", env="OPENAI_HTTP2", default=True)
    return True


def build_limits() -> httpx.Limits:
    keepalive_expiry = float(os.getenv("OPENAI_KEEPALIVE_EXPIRY", "90"))
    return httpx.Limits(
        max_keepalive_connections=5,
        max_connections=10,
        keepalive_expiry=keepalive_expiry,
    )


def build_headers() -> dict:
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {get_api_key()}",
    }
    headers.update(get_openai_gateway_headers())
    if not should_reuse_http_client():
        headers["Connection"] = "close"
    return headers


def _log_persistent_established():
    console.print("持久连接已建立")


def _log_incremental_results_status():
    status = "开" if is_incremental_results_enabled() else "关"
    console.print(f"增量转录结果：{status}")


def _log_persistent_closed(reason: str):
    console.print("持久连接已关闭")


def _next_request_id() -> str:
    global _REQUEST_SEQ
    _REQUEST_SEQ += 1
    return f"oai-{_REQUEST_SEQ:05d}"


def _client_label(client: httpx.AsyncClient | None) -> str:
    if client is None:
        return "none"
    if _HTTP_CLIENT is client:
        return f"shared#{id(client)}"
    return f"oneshot#{id(client)}"


def _log_request_event(
    request_id: str,
    event: str,
    *,
    client: httpx.AsyncClient | None = None,
    url: str | None = None,
    attempt: int | None = None,
    incremental_results: bool | None = None,
    status: int | None = None,
    elapsed_ms: float | None = None,
    detail: str | None = None,
) -> None:
    parts = [f"[openai:{request_id}]", event]
    if attempt is not None:
        parts.append(f"attempt={attempt}")
    if client is not None:
        parts.append(f"client={_client_label(client)}")
    parts.append(f"reuse={should_reuse_http_client()}")
    parts.append(f"http2={_HTTP2_ENABLED}")
    if incremental_results is not None:
        parts.append(f"incremental_results={incremental_results}")
    if status is not None:
        parts.append(f"status={status}")
    if elapsed_ms is not None:
        parts.append(f"elapsed_ms={elapsed_ms:.1f}")
    if url:
        endpoint_path = urlsplit(url).path or "/"
        parts.append(f"endpoint={endpoint_path}")
    if detail:
        parts.append(f"detail={detail}")
    console.print(" ".join(parts), style="bright_black")


async def close_http_client(reason: str = "manual"):
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None:
        return
    try:
        _log_persistent_closed(reason)
    except Exception:
        pass
    try:
        await _HTTP_CLIENT.aclose()
    except Exception:
        pass
    _HTTP_CLIENT = None


async def get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT, _HTTP2_ENABLED, _CLIENT_GEN
    reuse_client = should_reuse_http_client()
    if reuse_client and _HTTP_CLIENT is not None:
        return _HTTP_CLIENT
    headers = build_headers()
    http2 = should_use_http2()
    _HTTP2_ENABLED = http2
    limits = build_limits()
    # Allow overriding request timeout via env, capped to keep stuck requests bounded.
    try:
        timeout_s = min(30.0, max(1.0, float(os.getenv("OPENAI_HTTP_TIMEOUT", "30"))))
    except Exception:
        timeout_s = 30.0
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_s), headers=headers, http2=http2, limits=limits
    )
    _CLIENT_GEN += 1
    if reuse_client:
        _HTTP_CLIENT = client
        _log_persistent_established()
    else:
        console.print("当前端点已禁用持久连接复用", style="bright_yellow")
    _log_incremental_results_status()
    return client


def _atexit_close_client():
    # Best-effort close of the persistent AsyncClient on process exit.
    # This tries to avoid complaints if the loop is already closed.
    try:
        client = globals().get("_HTTP_CLIENT")
        if client is None:
            return
        loop = None
        try:
            import asyncio

            loop = asyncio.get_event_loop()
        except Exception:
            loop = None
        # Log before attempting close
        try:
            _log_persistent_closed("process-exit")
        except Exception:
            pass
        if loop and loop.is_running():
            try:
                loop.create_task(client.aclose())
            except Exception:
                pass
        elif loop and not loop.is_closed():
            try:
                loop.run_until_complete(client.aclose())
            except Exception:
                pass
    except Exception:
        pass


# Register best-effort cleanup
atexit.register(_atexit_close_client)


async def emit_transcript_delta(
    revision_sink: RevisionSink | None,
    new_text: str,
    stability: RevisionStability,
) -> None:
    """Emit a provider-neutral full transcript revision."""
    if revision_sink is None or not new_text.strip():
        return
    await revision_sink(
        TranscriptionRevision(
            text=new_text,
            stability=stability,
        )
    )


async def sse_transcribe_incremental_results(
    client: httpx.AsyncClient,
    url: str,
    data_form: dict,
    files: dict,
    request_id: str,
    attempt: int,
    revision_sink: RevisionSink | None,
) -> tuple[str, int, float]:
    """Request incremental transcript responses and emit transcript deltas.

    Returns (final_text, status_code, t_complete).
    """
    t_submit = time.time()
    current_text = ""
    emitted_text = ""
    last_emit = 0.0
    status_code = 0
    saw_completion = False
    _log_request_event(
        request_id,
        "sse_open",
        client=client,
        url=url,
        attempt=attempt,
        incremental_results=True,
    )
    async with client.stream("POST", url, data=data_form, files=files) as resp:
        status_code = resp.status_code
        _log_request_event(
            request_id,
            "sse_headers",
            client=client,
            url=url,
            attempt=attempt,
            incremental_results=True,
            status=status_code,
        )
        if status_code >= 400:
            raise httpx.HTTPStatusError(
                "非成功状态码", request=resp.request, response=resp
            )
        async for line in resp.aiter_lines():
            if not line:
                continue
            s = line.strip()
            if s.startswith(":"):
                continue
            if s.startswith("data:"):
                s = s[5:].strip()
            if s in ("[DONE]", "DONE"):
                saw_completion = True
                break
            new_text = None
            try:
                # First try strict JSON
                obj = json.loads(s)
            except json.JSONDecodeError:
                obj = extract_json_from_labeled_line(s)
                if obj is None:
                    raise OpenAIResponseParseError(
                        "OpenAI transcription stream contained invalid JSON"
                    )

            if isinstance(obj, dict):
                if obj.get("type") == "error":
                    error = obj.get("error")
                    provider_code = None
                    if isinstance(error, Mapping):
                        provider_code_value = error.get("code") or error.get("type")
                        if provider_code_value is not None:
                            provider_code = str(provider_code_value)
                    raise OpenAIStreamProviderError(
                        "OpenAI transcription stream returned an error",
                        provider_code=provider_code,
                    )
                event_type = str(obj.get("type") or "")
                if event_type.endswith(".completed") or event_type.endswith(".done"):
                    saw_completion = True
                if "delta" in obj and isinstance(obj["delta"], str):
                    current_text += obj["delta"]
                    new_text = current_text
                elif "text" in obj and isinstance(obj["text"], str):
                    current_text = obj["text"]
                    new_text = current_text
                elif "transcript" in obj and isinstance(obj["transcript"], str):
                    current_text = obj["transcript"]
                    new_text = current_text
                elif "choices" in obj:
                    try:
                        delta = obj["choices"][0]["delta"].get("content")
                        if isinstance(delta, str):
                            current_text += delta
                            new_text = current_text
                    except (IndexError, KeyError, TypeError, AttributeError):
                        pass
            elif isinstance(obj, str):
                current_text = obj
                new_text = current_text

            now = time.time()
            if new_text is not None and (now - last_emit >= 0.05) and len(new_text) > 0:
                last_emit = now
                stability = (
                    RevisionStability.APPEND_ONLY
                    if new_text.startswith(emitted_text)
                    else RevisionStability.REVISABLE
                )
                await emit_transcript_delta(revision_sink, new_text, stability)
                emitted_text = new_text

    if not saw_completion:
        raise OpenAIResponseParseError(
            "OpenAI transcription stream ended without a completion marker"
        )

    t_complete = time.time()
    _log_request_event(
        request_id,
        "sse_done",
        client=client,
        url=url,
        attempt=attempt,
        incremental_results=True,
        status=status_code,
        elapsed_ms=(t_complete - t_submit) * 1000,
        detail=f"text_len={len(current_text)}",
    )
    return current_text, status_code, t_complete


async def nonstream_transcribe(
    client: httpx.AsyncClient,
    url: str,
    data_form: dict,
    files: dict,
    request_id: str,
    attempt: int,
) -> tuple[str, int, float]:
    """Perform one non-streaming transcription request."""
    t0 = time.time()
    _log_request_event(
        request_id,
        "post_begin",
        client=client,
        url=url,
        attempt=attempt,
        incremental_results=False,
    )
    resp = await client.post(url, data=data_form, files=files)
    t_complete = time.time()
    status_code = resp.status_code
    _log_request_event(
        request_id,
        "post_done",
        client=client,
        url=url,
        attempt=attempt,
        incremental_results=False,
        status=status_code,
        elapsed_ms=(t_complete - t0) * 1000,
    )
    if resp.status_code >= 400:
        raise httpx.HTTPStatusError(
            "OpenAI transcription returned an error status",
            request=resp.request,
            response=resp,
        )
    # Parse plain-text, JSON, or labeled JSON bodies to extract transcript text
    body = resp.text
    parsed: str | None = None
    try:
        parsed = extract_text_from_body(body)
    except Exception:
        parsed = None
    try:
        structured_body = json.loads(body) if body.strip() else None
    except json.JSONDecodeError:
        structured_body = None
    if isinstance(structured_body, Mapping):
        structured_text = _structured_transcript(structured_body)
        if structured_text is None:
            raise OpenAIResponseParseError(
                "OpenAI transcription response omitted transcript text"
            )
        text_result = structured_text
    else:
        text_result = parsed if isinstance(parsed, str) and parsed.strip() else body
    # Some providers return quoted plain text (e.g., "你好")
    if (
        len(text_result) >= 2
        and text_result.startswith('"')
        and text_result.endswith('"')
    ):
        text_result = text_result[1:-1]
    return text_result, status_code, t_complete


async def transcribe_with_retries(
    payload_buf: io.BytesIO,
    payload_mime: str,
    data_form_base: dict,
    url: str,
    enable_incremental_results: bool,
    task_id: str,
    time_start: float,
    record_stop: float,
    max_retries: int,
    base_delay: float,
    extensions: PreparedRequestExtensions | None = None,
    revision_sink: RevisionSink | None = None,
) -> TranscriptionResult:
    """Run an OpenAI file transcription and return one typed terminal outcome."""
    import asyncio

    fname = "mic.mp3" if payload_mime == "audio/mpeg" else "mic.wav"
    t_submit: float | None = None
    try:
        prepared_data_form = apply_request_extensions(data_form_base, extensions)
    except Exception as exc:
        failure = failure_for_exception(exc)
        event_id = log_exception(
            _LOGGER,
            "ERROR",
            "transcription.request_prepare_failed",
            "OpenAI transcription request preparation failed",
            exc,
            task_id=task_id,
        )
        return TranscriptionResult.failure(
            replace(failure, event_id=event_id),
            timing(time_start, None),
            transport={"provider": "openai", "attempts": 0},
        )
    attempts = max(1, int(max_retries))
    last_failure = None

    for attempt in range(attempts):
        try:
            payload_buf.seek(0)
        except Exception as exc:
            completed = time.time()
            failure = failure_for_exception(exc)
            event_id = log_exception(
                _LOGGER,
                "ERROR",
                "transcription.payload_seek_failed",
                "OpenAI transcription audio payload could not be read",
                exc,
                task_id=task_id,
            )
            return TranscriptionResult.failure(
                replace(failure, event_id=event_id),
                timing(time_start, t_submit, completed),
                transport={"provider": "openai", "attempts": attempt},
            )

        if attempt > 0:
            try:
                await close_http_client(reason=f"retry-recreate:{attempt}")
            except Exception:
                pass
        client: httpx.AsyncClient | None = None
        close_after_request = False
        request_id = _next_request_id()
        attempt_incremental_results = enable_incremental_results and attempt <= 1
        data_form = dict(prepared_data_form)
        data_form["stream"] = "true" if attempt_incremental_results else "false"
        files = {"file": (fname, payload_buf, payload_mime)}
        try:
            client = await get_http_client()
            close_after_request = not should_reuse_http_client()
            t_submit = time.time()
            _log_request_event(
                request_id,
                "dispatch",
                client=client,
                url=url,
                attempt=attempt + 1,
                incremental_results=attempt_incremental_results,
                detail=f"task_id={task_id} mime={payload_mime}",
            )
            if attempt_incremental_results:
                (
                    text_result,
                    status_code,
                    t_complete,
                ) = await sse_transcribe_incremental_results(
                    client,
                    url,
                    data_form,
                    files,
                    request_id,
                    attempt + 1,
                    revision_sink,
                )
            else:
                text_result, status_code, t_complete = await nonstream_transcribe(
                    client, url, data_form, files, request_id, attempt + 1
                )
            _log_request_event(
                request_id,
                "success",
                client=client,
                url=url,
                attempt=attempt + 1,
                incremental_results=attempt_incremental_results,
                status=status_code,
                elapsed_ms=(t_complete - t_submit) * 1000,
                detail=f"text_len={len(text_result)}",
            )
            request_timing = timing(time_start, t_submit, t_complete)
            transport = {
                "provider": "openai",
                "http2": _HTTP2_ENABLED,
                "attempts": attempt + 1,
                "incremental_results": attempt_incremental_results,
                "http_status": status_code,
            }
            if text_result.strip():
                return TranscriptionResult.success(
                    text_result,
                    request_timing,
                    transport=transport,
                )
            return TranscriptionResult.empty(request_timing, transport=transport)
        except asyncio.CancelledError:
            completed = time.time()
            from src.provider.domain import CancellationReason

            return TranscriptionResult.cancelled(
                CancellationReason.INPUT_CANCELLED,
                timing(time_start, t_submit, completed),
                transport={
                    "provider": "openai",
                    "http2": _HTTP2_ENABLED,
                    "attempts": attempt + 1,
                },
            )
        except Exception as exc:
            t_complete = time.time()
            if isinstance(exc, OpenAIStreamProviderError):
                last_failure = provider_failure(
                    provider_code=exc.provider_code,
                    retryable=False,
                )
            elif isinstance(exc, OpenAIResponseParseError):
                last_failure = response_failure()
            elif isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
                last_failure = failure_for_http_status(exc.response.status_code)
            else:
                last_failure = failure_for_exception(exc)
            event_id = log_exception(
                _LOGGER,
                "WARNING" if last_failure.retryable else "ERROR",
                "transcription.request_failed",
                "OpenAI transcription request failed",
                exc,
                request_id=request_id,
                attempt=attempt + 1,
                failure_code=last_failure.code.value,
                provider_code=last_failure.provider_code,
                http_status=last_failure.http_status,
            )
            last_failure = replace(last_failure, event_id=event_id)
            _log_request_event(
                request_id,
                "exception",
                client=client,
                url=url,
                attempt=attempt + 1,
                incremental_results=attempt_incremental_results,
                status=last_failure.http_status,
                elapsed_ms=(t_complete - t_submit) * 1000 if t_submit else None,
                detail=exc.__class__.__name__,
            )
            console.print(
                f"OpenAI 转录失败（第 {attempt + 1}/{attempts} 次，"
                f"{last_failure.code.value}，事件 {last_failure.event_id}）",
                style="bright_yellow",
            )
            try:
                await close_http_client(reason=f"error:{exc.__class__.__name__}")
            except Exception:
                pass
            if not last_failure.retryable or attempt + 1 >= attempts:
                return TranscriptionResult.failure(
                    last_failure,
                    timing(time_start, t_submit, t_complete),
                    transport={
                        "provider": "openai",
                        "http2": _HTTP2_ENABLED,
                        "attempts": attempt + 1,
                        "incremental_results": attempt_incremental_results,
                        "http_status": last_failure.http_status,
                    },
                )
            delay = base_delay * (2**attempt) + random.uniform(0.0, 0.1)
            await asyncio.sleep(delay)
        finally:
            if close_after_request and client is not None:
                _log_request_event(
                    request_id,
                    "client_close",
                    client=client,
                    url=url,
                    attempt=attempt + 1,
                    incremental_results=attempt_incremental_results,
                )
                try:
                    await client.aclose()
                except Exception:
                    pass

    completed = time.time()
    return TranscriptionResult.failure(
        last_failure or response_failure(),
        timing(time_start, t_submit, completed),
        transport={
            "provider": "openai",
            "http2": _HTTP2_ENABLED,
            "attempts": attempts,
        },
    )


def http2_enabled() -> bool:
    return _HTTP2_ENABLED
