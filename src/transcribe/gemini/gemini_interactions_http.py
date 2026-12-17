"""Gemini 3.5 Transcribe file upload through the Interactions API."""

from __future__ import annotations

import asyncio
import io
import logging
import time
from typing import Any

import httpx

from src.transcribe.retry import attempt_limit, can_retry
from src.provider.domain import (
    FailureCategory,
    FailureCode,
    TranscriptionFailure,
    TranscriptionResult,
    TranscriptionTiming,
)
from src.provider.provider_settings import get_float as ps_get_float
from src.transcribe.contracts import BackendProjection
from src.transcribe.gemini.gemini_transcribe_http import (
    _failure_for_exception,
    _failure_for_status,
    _provider_error_code,
    _transport_metadata,
    build_headers,
    get_api_key,
    get_base_url,
    get_http_client,
)

_LOGGER = logging.getLogger(__name__)


def _timeout() -> httpx.Timeout:
    value = ps_get_float("interactions_timeout_seconds", default=300.0)
    return httpx.Timeout(max(1.0, float(value or 300.0)))


def _response_failure(response: httpx.Response) -> TranscriptionFailure:
    return _failure_for_status(
        response.status_code, provider_code=_provider_error_code(response)
    )


def _invalid_response(message: str) -> TranscriptionFailure:
    return TranscriptionFailure.create(
        FailureCategory.RESPONSE,
        FailureCode.RESPONSE_PARSE_ERROR,
        message,
        retryable=False,
    )


async def _upload_audio(
    client: httpx.AsyncClient,
    base_url: str,
    api_key: str,
    audio: bytes,
    mime: str,
) -> tuple[str, str]:
    start = await client.post(
        f"{base_url}/upload/v1beta/files",
        headers={
            "x-goog-api-key": api_key,
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(len(audio)),
            "X-Goog-Upload-Header-Content-Type": mime,
            "Content-Type": "application/json",
        },
        json={"file": {"display_name": "CapsWriter recording"}},
        timeout=_timeout(),
    )
    if start.status_code >= 400:
        raise _UploadFailure(_response_failure(start), start.status_code)
    upload_url = start.headers.get("x-goog-upload-url", "")
    if not upload_url.startswith("https://") and not upload_url.startswith(
        f"{base_url}/"
    ):
        raise _UploadFailure(_invalid_response("Gemini 未返回有效的上传地址"), 0)

    finalized = await client.post(
        upload_url,
        headers={
            "Content-Type": mime,
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
        },
        content=audio,
        timeout=_timeout(),
    )
    if finalized.status_code >= 400:
        raise _UploadFailure(_response_failure(finalized), finalized.status_code)
    try:
        file_data = finalized.json()["file"]
        uri = file_data["uri"]
        name = file_data["name"]
        if not isinstance(uri, str) or not uri or not isinstance(name, str):
            raise ValueError("missing file URI or name")
        if not name.startswith("files/"):
            raise ValueError("unexpected file name")
    except (KeyError, TypeError, ValueError):
        raise _UploadFailure(
            _invalid_response("Gemini 上传响应缺少文件信息"), 0
        ) from None
    return uri, name


class _UploadFailure(Exception):
    def __init__(self, failure: TranscriptionFailure, status: int) -> None:
        super().__init__(failure.safe_message)
        self.failure = failure
        self.status = status


async def _delete_audio(
    client: httpx.AsyncClient, base_url: str, api_key: str, name: str
) -> None:
    try:
        response = await client.delete(
            f"{base_url}/v1beta/{name}",
            headers={"x-goog-api-key": api_key},
            timeout=_timeout(),
        )
        if response.status_code >= 400:
            _LOGGER.debug(
                "Gemini uploaded file cleanup failed status=%s", response.status_code
            )
    except Exception:
        _LOGGER.debug("Gemini uploaded file cleanup failed", exc_info=True)


def _interaction_text(data: Any) -> str | None:
    if not isinstance(data, dict) or data.get("status") not in (None, "completed"):
        return None
    text = data.get("output_text")
    if isinstance(text, str):
        return text
    # Some REST responses present the transcript in model-output steps only.
    steps = data.get("steps")
    if not isinstance(steps, list):
        return None
    parts: list[str] = []
    found_text = False
    for step in steps:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        content = step.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                value = item.get("text")
                if isinstance(value, str):
                    parts.append(value)
                    found_text = True
    return "".join(parts) if found_text else None


def _word_annotations(data: dict[str, Any]) -> list[dict[str, str]]:
    words: list[dict[str, str]] = []
    steps = data.get("steps")
    if not isinstance(steps, list):
        return words
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("content"), list):
            continue
        for content in step["content"]:
            if not isinstance(content, dict) or not isinstance(
                content.get("annotations"), list
            ):
                continue
            for annotation in content["annotations"]:
                if (
                    not isinstance(annotation, dict)
                    or annotation.get("type") != "word_info"
                ):
                    continue
                words.append(
                    {
                        key: value
                        for key in ("text", "speaker", "start_offset", "end_offset")
                        if isinstance((value := annotation.get(key)), str)
                    }
                )
    return words


async def transcribe_with_retries(
    payload_buf: io.BytesIO,
    payload_mime: str,
    time_start: float,
    max_retries: int,
    base_delay: float,
    model: str,
    projection: BackendProjection,
) -> TranscriptionResult:
    """Upload audio, retry transient failures, then delete the file."""
    limit = attempt_limit(max_retries)
    api_key = get_api_key()
    if not api_key:
        return TranscriptionResult.failure(
            TranscriptionFailure.create(
                FailureCategory.CONFIGURATION,
                FailureCode.MISSING_CREDENTIAL,
                "Gemini API 密钥未配置",
                retryable=False,
            ),
            TranscriptionTiming.from_wall_clock(time_start, None, time.time()),
            transport=_transport_metadata(0, False, 0),
        )
    payload_buf.seek(0)
    audio = payload_buf.read()
    if not audio:
        return TranscriptionResult.failure(
            TranscriptionFailure.create(
                FailureCategory.INPUT,
                FailureCode.INVALID_INPUT,
                "没有可转录的音频数据",
                retryable=False,
            ),
            TranscriptionTiming.from_wall_clock(time_start, None, time.time()),
            transport=_transport_metadata(0, False, 0),
        )

    client = get_http_client()
    base_url = get_base_url()
    uploaded_name = ""
    last_status = 0
    http2 = False
    submitted_at: float | None = None
    attempts = 0
    try:
        uri = ""
        for upload_attempt in range(limit):
            if submitted_at is None:
                submitted_at = time.time()
            try:
                uri, uploaded_name = await _upload_audio(
                    client, base_url, api_key, audio, payload_mime
                )
                break
            except _UploadFailure as exc:
                failure, status = exc.failure, exc.status
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failure, status = _failure_for_exception(exc), 0
            if can_retry(upload_attempt, limit, retryable=failure.retryable):
                await asyncio.sleep(base_delay * (2**upload_attempt))
                continue
            return TranscriptionResult.failure(
                failure,
                TranscriptionTiming.from_wall_clock(
                    time_start, submitted_at, time.time()
                ),
                transport=_transport_metadata(status, False, 0),
            )

        config = projection.payload.get("transcription_config")
        if not isinstance(config, dict):
            # The profile produces a plain dict, but callers may pass any Mapping.
            config = dict(config) if config is not None else {}
        body = {
            "model": model,
            "input": [{"type": "audio", "uri": uri, "mime_type": payload_mime}],
            "generation_config": {"transcription_config": config},
        }
        for attempt in range(limit):
            attempts = attempt + 1
            try:
                response = await client.post(
                    f"{base_url}/v1beta/interactions",
                    headers=build_headers(api_key),
                    json=body,
                    timeout=_timeout(),
                )
                last_status = response.status_code
                http2 = response.http_version == "HTTP/2"
                if last_status == 200:
                    data: Any = None
                    try:
                        data = response.json()
                        result_text = _interaction_text(data)
                    except (TypeError, ValueError):
                        result_text = None
                    timing = TranscriptionTiming.from_wall_clock(
                        time_start, submitted_at, time.time()
                    )
                    metadata = _transport_metadata(last_status, http2, attempts)
                    if result_text is None:
                        return TranscriptionResult.failure(
                            _invalid_response("Gemini 响应缺少转录结果"),
                            timing,
                            transport=metadata,
                        )
                    if isinstance(data, dict):
                        annotations = _word_annotations(data)
                        if annotations:
                            metadata["word_annotations"] = annotations
                    return TranscriptionResult.success(
                        result_text, timing, transport=metadata
                    )
                failure = _response_failure(response)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failure = _failure_for_exception(exc)
                last_status = 0
                _LOGGER.debug(
                    "Gemini interaction attempt failed attempt=%d/%d type=%s",
                    attempts,
                    limit,
                    type(exc).__name__,
                    exc_info=True,
                )
            if can_retry(attempt, limit, retryable=failure.retryable):
                await asyncio.sleep(base_delay * (2**attempt))
                continue
            return TranscriptionResult.failure(
                failure,
                TranscriptionTiming.from_wall_clock(
                    time_start, submitted_at, time.time()
                ),
                transport=_transport_metadata(last_status, http2, attempts),
            )
    finally:
        if uploaded_name:
            await _delete_audio(client, base_url, api_key, uploaded_name)

    raise AssertionError("Gemini interaction retry loop did not terminate")
