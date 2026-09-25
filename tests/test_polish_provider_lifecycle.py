from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import cast

import pytest

from src.polish.providers import PolishProviderConfig
from src.polish.llm_polish import PolishRequestContext


class _FakeProvider:
    def __init__(self, config: PolishProviderConfig) -> None:
        self.config = config
        self.closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_provider_pool(monkeypatch):
    import src.polish.providers as providers

    created: list[_FakeProvider] = []

    def create(config: PolishProviderConfig) -> _FakeProvider:
        provider = _FakeProvider(config)
        created.append(provider)
        return provider

    asyncio.run(providers.close_polish_provider())
    monkeypatch.setattr(providers, "_create_provider", create)
    yield created
    asyncio.run(providers.close_polish_provider())


def _config(**changes) -> PolishProviderConfig:
    config = PolishProviderConfig(
        name="openai_compatible",
        api_key="test-key",
        base_url="https://example.test/v1",
        timeout_s=30.0,
        options={"reuse_client": True},
    )
    return replace(config, **changes)


def test_provider_pool_isolates_transport_configurations(_reset_provider_pool) -> None:
    import src.polish.providers as providers

    async def exercise():
        foreground = await providers.get_polish_provider(_config(timeout_s=30.0))
        reflection = await providers.get_polish_provider(_config(timeout_s=600.0))
        foreground_again = await providers.get_polish_provider(_config(timeout_s=30.0))
        return foreground, reflection, foreground_again

    foreground, reflection, foreground_again = asyncio.run(exercise())

    assert foreground is foreground_again
    assert reflection is not foreground
    assert cast(_FakeProvider, foreground).closed is False
    assert cast(_FakeProvider, reflection).closed is False
    assert len(_reset_provider_pool) == 2


def test_getting_foreground_provider_does_not_close_inflight_reflection(
    _reset_provider_pool,
) -> None:
    import src.polish.providers as providers

    async def exercise():
        reflection = cast(
            _FakeProvider,
            await providers.get_polish_provider(_config(timeout_s=600.0)),
        )
        reflection_started = asyncio.Event()
        release_reflection = asyncio.Event()

        async def inflight_reflection() -> None:
            reflection_started.set()
            await release_reflection.wait()
            assert reflection.closed is False

        request = asyncio.create_task(inflight_reflection())
        await reflection_started.wait()
        foreground = await providers.get_polish_provider(_config(timeout_s=30.0))
        assert foreground is not reflection
        assert reflection.closed is False
        release_reflection.set()
        await request

    asyncio.run(exercise())


def test_nonreused_provider_does_not_replace_or_close_cached_provider(
    _reset_provider_pool,
) -> None:
    import src.polish.providers as providers

    async def exercise():
        cached = await providers.get_polish_provider(_config())
        temporary = await providers.get_polish_provider(
            _config(options={"reuse_client": False})
        )
        cached_again = await providers.get_polish_provider(_config())
        return cached, temporary, cached_again

    cached, temporary, cached_again = asyncio.run(exercise())

    assert cached is cached_again
    assert temporary is not cached
    assert cast(_FakeProvider, cached).closed is False
    assert cast(_FakeProvider, temporary).closed is False
    assert len(_reset_provider_pool) == 2


def test_close_polish_provider_closes_every_cached_configuration(
    _reset_provider_pool,
) -> None:
    import src.polish.providers as providers

    async def exercise():
        foreground = await providers.get_polish_provider(_config(timeout_s=30.0))
        reflection = await providers.get_polish_provider(_config(timeout_s=600.0))
        await providers.close_polish_provider()
        return foreground, reflection

    foreground, reflection = asyncio.run(exercise())

    assert cast(_FakeProvider, foreground).closed is True
    assert cast(_FakeProvider, reflection).closed is True


def test_concurrent_gets_create_one_provider_per_key(_reset_provider_pool) -> None:
    import src.polish.providers as providers

    async def exercise():
        return await asyncio.gather(
            *(providers.get_polish_provider(_config()) for _ in range(8))
        )

    results = asyncio.run(exercise())

    assert len({id(provider) for provider in results}) == 1
    assert len(_reset_provider_pool) == 1


def test_polish_warmup_closes_nonreused_provider(monkeypatch) -> None:
    from src.audio import send_audio
    from src.infra.transport_warmup import TransportWarmupResult

    class TemporaryProvider:
        def __init__(self) -> None:
            self.closed = False

        async def warm_transport(self) -> TransportWarmupResult:
            return TransportWarmupResult.unsupported()

        async def close(self) -> None:
            self.closed = True

    provider = TemporaryProvider()

    async def get_provider(_config):
        return provider

    monkeypatch.setattr(send_audio, "get_polish_provider", get_provider)
    context = PolishRequestContext(
        cfg={},
        provider_name="openai_compatible",
        provider_options={"reuse_client": False},
        api_key="test-key",
        base_url="https://example.test/v1",
        model="test-model",
        timeout_s=30.0,
        temperature=None,
        max_output_tokens=None,
        prompt="",
        session_constraint="",
        captured_textbox_context=None,
        textbox_context=None,
        textbox_context_has_position=False,
        active_textbox_state=None,
        vision_context=None,
        history=[],
        asr_history=[],
        lexicon_message=None,
        prepared_at=0.0,
        timing={},
    )

    async def exercise() -> TransportWarmupResult:
        async def provide_context() -> PolishRequestContext | None:
            return context

        context_task = asyncio.create_task(provide_context())
        return await send_audio._warm_polish_transport(context_task)

    result = asyncio.run(exercise())

    assert result.supported is False
    assert provider.closed is True
