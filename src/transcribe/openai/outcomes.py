from __future__ import annotations

import time

import httpx

from src.provider.domain import (
    FailureCategory,
    FailureCode,
    TranscriptionFailure,
    TranscriptionTiming,
)


def timing(
    started_at: float,
    submitted_at: float | None,
    completed_at: float | None = None,
) -> TranscriptionTiming:
    """Build a valid timing record without inventing a submit timestamp."""
    completed = time.time() if completed_at is None else completed_at
    return TranscriptionTiming(
        started_at=min(started_at, completed),
        submitted_at=(
            None
            if submitted_at is None
            else min(max(submitted_at, started_at), completed)
        ),
        completed_at=completed,
    )


def failure_for_http_status(
    status: int,
    *,
    provider_code: str | None = None,
    log_id: str | None = None,
) -> TranscriptionFailure:
    if status == 401:
        category = FailureCategory.AUTHENTICATION
        code = FailureCode.AUTHENTICATION_FAILED
        message = "OpenAI 身份验证失败，请检查 API 密钥"
        retryable = False
    elif status == 403:
        category = FailureCategory.AUTHORIZATION
        code = FailureCode.PERMISSION_DENIED
        message = "OpenAI 拒绝了当前模型或账户的访问"
        retryable = False
    elif status == 408:
        category = FailureCategory.TIMEOUT
        code = FailureCode.TIMED_OUT
        message = "OpenAI 转录请求超时"
        retryable = True
    elif status == 429:
        category = FailureCategory.RATE_LIMIT
        code = FailureCode.RATE_LIMITED
        message = "OpenAI 请求过于频繁，请稍后重试"
        retryable = True
    elif status >= 500:
        category = FailureCategory.HTTP
        code = FailureCode.UPSTREAM_UNAVAILABLE
        message = "OpenAI 转录服务暂时不可用"
        retryable = True
    else:
        category = FailureCategory.HTTP
        code = FailureCode.HTTP_ERROR
        message = "OpenAI 转录请求被拒绝"
        retryable = False
    return TranscriptionFailure.create(
        category,
        code,
        message,
        retryable=retryable,
        http_status=status,
        provider_code=provider_code,
        log_id=log_id,
    )


def failure_for_exception(exc: BaseException) -> TranscriptionFailure:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        return failure_for_http_status(exc.response.status_code)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return TranscriptionFailure.create(
            FailureCategory.TIMEOUT,
            FailureCode.TIMED_OUT,
            "OpenAI 转录请求超时",
            retryable=True,
        )
    if isinstance(exc, (httpx.RemoteProtocolError,)):
        return TranscriptionFailure.create(
            FailureCategory.PROTOCOL,
            FailureCode.PROTOCOL_ERROR,
            "OpenAI 转录连接协议异常",
            retryable=True,
        )
    if isinstance(exc, (httpx.NetworkError, OSError)):
        return TranscriptionFailure.create(
            FailureCategory.CONNECTION,
            FailureCode.CONNECT_FAILED,
            "无法连接 OpenAI 转录服务",
            retryable=True,
        )
    return TranscriptionFailure.create(
        FailureCategory.INTERNAL,
        FailureCode.INTERNAL_ERROR,
        "OpenAI 转录处理失败",
        retryable=False,
    )


def response_failure() -> TranscriptionFailure:
    return TranscriptionFailure.create(
        FailureCategory.RESPONSE,
        FailureCode.RESPONSE_PARSE_ERROR,
        "OpenAI 返回了无法解析的转录结果",
        retryable=False,
    )


def provider_failure(
    *,
    provider_code: str | None = None,
    retryable: bool = False,
) -> TranscriptionFailure:
    return TranscriptionFailure.create(
        FailureCategory.PROVIDER,
        FailureCode.PROVIDER_ERROR,
        "OpenAI 转录服务返回错误",
        retryable=retryable,
        provider_code=provider_code,
    )
