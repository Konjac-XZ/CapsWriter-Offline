"""Shared foreground model options, request profiles and provider lifetime."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from src.polish.model_profiles import apply_model_request_profile
from src.polish.providers import PolishProviderConfig, get_polish_provider
from src.polish.providers.base import PolishCompletionRequest, PolishProvider


def _get_env(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def _get_bool_env(name: str, default: bool) -> bool:
    value = _get_env(name)
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def _default_foreground_reasoning_effort(model: str) -> str | None:
    try:
        from litellm import supports_reasoning

        if supports_reasoning(model=model):
            return "none"
    except Exception:
        pass
    return None


def provider_options(cfg: Mapping[str, Any]) -> tuple[str | None, dict[str, Any]]:
    raw_options = cfg.get("litellm", {})
    options = dict(raw_options) if isinstance(raw_options, Mapping) else {}
    base_url = options.pop("api_base", None) or _get_env("LLM_POLISH_BASE_URL")
    options.setdefault(
        "reuse_client", _get_bool_env("LLM_POLISH_REUSE_HTTP_CLIENT", True)
    )
    return base_url, options


def build_foreground_request(
    *,
    model: str,
    messages: list[dict[str, str]],
    temperature: Any,
    max_output_tokens: Any,
    source_text: str | None,
    options: Mapping[str, Any],
) -> PolishCompletionRequest:
    request = PolishCompletionRequest(
        model=model,
        messages=messages,
        temperature=float(temperature) if temperature is not None else None,
        max_output_tokens=int(max_output_tokens)
        if max_output_tokens is not None
        else None,
        source_text=source_text,
        reasoning_effort=_default_foreground_reasoning_effort(model),
    )
    return apply_model_request_profile(request, options, "foreground")


@asynccontextmanager
async def foreground_provider(
    config: PolishProviderConfig,
) -> AsyncIterator[PolishProvider]:
    provider = await get_polish_provider(config)
    try:
        yield provider
    finally:
        if not bool(config.options.get("reuse_client", True)):
            await provider.close()
