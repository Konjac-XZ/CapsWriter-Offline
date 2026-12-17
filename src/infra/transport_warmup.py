"""Best-effort transport warm-up without provider payloads or credentials."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from src.infra.async_submission import consume_detached_task

logger = logging.getLogger("capswriter.transport_warmup")


@dataclass(frozen=True, slots=True)
class TransportWarmupResult:
    supported: bool
    completed: bool
    elapsed_ms: float
    error_type: str | None = None

    @classmethod
    def unsupported(cls) -> "TransportWarmupResult":
        return cls(False, False, 0.0)


async def cancel_warmup_before_request(
    task: asyncio.Task[Any] | None,
    *,
    stage: str,
) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
        task.add_done_callback(consume_detached_task)
        logger.debug("Transport warm-up yielded to real request stage=%s", stage)
        # Give cancellation one event-loop turn to release any connection-pool
        # lease without waiting for a network timeout.
        await asyncio.sleep(0)
        return
    try:
        result = task.result()
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.debug(
            "Transport warm-up failed stage=%s error_type=%s",
            stage,
            type(exc).__name__,
        )
        return
    if isinstance(result, TransportWarmupResult):
        logger.debug(
            "Transport warm-up completed stage=%s supported=%s completed=%s elapsed_ms=%.1f error_type=%s",
            stage,
            result.supported,
            result.completed,
            result.elapsed_ms,
            result.error_type,
        )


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
