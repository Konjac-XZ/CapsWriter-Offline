"""Best-effort transport warm-up without provider payloads or credentials."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx


@dataclass(frozen=True, slots=True)
class TransportWarmupResult:
    supported: bool
    completed: bool
    elapsed_ms: float
    error_type: str | None = None

    @classmethod
    def unsupported(cls) -> "TransportWarmupResult":
        return cls(False, False, 0.0)


def origin_url(value: str) -> str:
    parsed = urlsplit(str(value or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("transport warm-up requires an HTTP origin")
    return f"{parsed.scheme}://{parsed.netloc}/"


async def warm_http_transport(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    timeout_s: float = 2.0,
) -> TransportWarmupResult:
    """Populate one client's connection pool using an anonymous HEAD request."""
    started = time.perf_counter()
    try:
        await client.head(
            origin_url(base_url),
            timeout=httpx.Timeout(timeout_s),
            follow_redirects=False,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return TransportWarmupResult(
            True,
            False,
            (time.perf_counter() - started) * 1000.0,
            type(exc).__name__,
        )
    return TransportWarmupResult(
        True,
        True,
        (time.perf_counter() - started) * 1000.0,
    )
