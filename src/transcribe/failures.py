"""Shared ASR transport classification. Adapters retain provider-specific messages."""

import httpx

from src.provider.domain import FailureCategory, FailureCode, TranscriptionFailure


def classify_http_status(status: int) -> tuple[FailureCategory, FailureCode, bool]:
    if status == 401:
        return FailureCategory.AUTHENTICATION, FailureCode.AUTHENTICATION_FAILED, False
    if status == 403:
        return FailureCategory.AUTHORIZATION, FailureCode.PERMISSION_DENIED, False
    if status == 408:
        return FailureCategory.TIMEOUT, FailureCode.TIMED_OUT, True
    if status == 429:
        return FailureCategory.RATE_LIMIT, FailureCode.RATE_LIMITED, True
    if status >= 500:
        return FailureCategory.HTTP, FailureCode.UPSTREAM_UNAVAILABLE, True
    return FailureCategory.HTTP, FailureCode.HTTP_ERROR, False


def transport_failure(
    exc: httpx.TransportError | OSError | httpx.HTTPStatusError,
) -> TranscriptionFailure:
    status = None
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        category, code, retryable = classify_http_status(status)
    elif isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        category, code, retryable = FailureCategory.TIMEOUT, FailureCode.TIMED_OUT, True
    elif isinstance(exc, httpx.ProtocolError):
        category, code, retryable = (
            FailureCategory.PROTOCOL,
            FailureCode.PROTOCOL_ERROR,
            isinstance(exc, httpx.RemoteProtocolError),
        )
    elif isinstance(exc, httpx.UnsupportedProtocol):
        category, code, retryable = (
            FailureCategory.CONFIGURATION,
            FailureCode.INVALID_CONFIGURATION,
            False,
        )
    else:
        category, code, retryable = (
            FailureCategory.CONNECTION,
            FailureCode.CONNECT_FAILED,
            True,
        )
    return TranscriptionFailure.create(
        category,
        code,
        "转录请求超时"
        if category is FailureCategory.TIMEOUT
        else "转录请求失败，请检查服务连接和配置",
        retryable=retryable,
        http_status=status,
        provider_code=type(exc).__name__,
    )
