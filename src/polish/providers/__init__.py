from __future__ import annotations

import asyncio
import threading
from typing import Any

from src.polish.providers.base import PolishProvider, PolishProviderConfig
from src.polish.providers.openai_compatible import OpenAICompatiblePolishProvider
from src.polish.providers.openrouter import OpenRouterPolishProvider


_PROVIDERS: dict[tuple[Any, ...], PolishProvider] = {}
_PROVIDERS_LOCK = threading.Lock()


def normalize_provider_name(value: object) -> str:
    name = str(value or "openai_compatible").strip().lower().replace("-", "_")
    aliases = {
        "openai": "openai_compatible",
        "openai_compat": "openai_compatible",
        "openrouter_sdk": "openrouter",
    }
    return aliases.get(name, name)


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return tuple(sorted((str(key), _freeze(item)) for key, item in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


async def get_polish_provider(config: PolishProviderConfig) -> PolishProvider:
    loop_id = id(asyncio.get_running_loop())
    key = (
        normalize_provider_name(config.name),
        config.api_key,
        config.base_url.rstrip("/"),
        float(config.timeout_s),
        _freeze(dict(config.options)),
        loop_id,
    )
    reuse_provider = bool(config.options.get("reuse_client", True))
    if not reuse_provider:
        return _create_provider(config)

    # Different polish workloads can intentionally use different transport
    # settings (for example, a short foreground timeout and a long reflection
    # timeout). Keep those clients isolated: replacing a single global provider
    # would close a client that can still have an in-flight request.
    with _PROVIDERS_LOCK:
        provider = _PROVIDERS.get(key)
        if provider is None:
            provider = _create_provider(config)
            _PROVIDERS[key] = provider
        return provider


def _create_provider(config: PolishProviderConfig) -> PolishProvider:
    provider_name = normalize_provider_name(config.name)
    if provider_name == "openrouter":
        return OpenRouterPolishProvider(config)
    if provider_name == "openai_compatible":
        return OpenAICompatiblePolishProvider(config)
    raise ValueError(f"Unsupported LLM polish provider: {config.name}")


async def close_polish_provider() -> None:
    with _PROVIDERS_LOCK:
        providers = tuple(_PROVIDERS.values())
        _PROVIDERS.clear()
    if providers:
        await asyncio.gather(
            *(provider.close() for provider in providers),
            return_exceptions=True,
        )


__all__ = [
    "PolishProviderConfig",
    "close_polish_provider",
    "get_polish_provider",
    "normalize_provider_name",
]
