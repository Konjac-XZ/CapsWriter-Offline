from __future__ import annotations

import asyncio

import httpx

from src.infra.transport_warmup import origin_url, warm_http_transport


def test_origin_url_removes_provider_path_query_and_fragment() -> None:
    assert (
        origin_url("https://example.test:8443/v1/chat?secret=value#fragment")
        == "https://example.test:8443/"
    )


def test_warm_http_transport_sends_anonymous_head_to_origin() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(405, request=request)

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
        ) as client:
            return await warm_http_transport(
                client,
                "https://example.test/v1/chat/completions?token=hidden",
            )

    result = asyncio.run(exercise())

    assert result.supported is True
    assert result.completed is True
    assert len(requests) == 1
    assert requests[0].method == "HEAD"
    assert str(requests[0].url) == "https://example.test/"
    assert "authorization" not in requests[0].headers
    assert requests[0].content == b""


def test_warm_http_transport_reports_transport_failure() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
        ) as client:
            return await warm_http_transport(client, "https://example.test/v1")

    result = asyncio.run(exercise())

    assert result.supported is True
    assert result.completed is False
    assert result.error_type == "ConnectError"
