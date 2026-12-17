from __future__ import annotations

import asyncio
import time
from typing import Any

from src.polish import foreground, llm_polish, ttft_monitor
from src.polish.llm_polish import PolishRequestContext
from src.polish.providers.base import PolishCompletionResult
from src.polish.ttft_monitor import (
    PolishTtftKey,
    PolishTtftMonitor,
    TtftMonitorSettings,
)


def test_window_warns_and_recovers_without_repeating(monkeypatch) -> None:
    emitted: list[tuple[str, str, dict[str, Any]]] = []

    def capture_log(_logger, level, event, _message, **fields):
        emitted.append((level, event, fields))
        return event

    monkeypatch.setattr(ttft_monitor, "log_event", capture_log)
    monkeypatch.setattr(ttft_monitor, "gui_log_event", lambda *_args, **_kw: None)
    monitor = PolishTtftMonitor(TtftMonitorSettings())
    key = PolishTtftKey("openai", "openai/model-a", "https://example.test")

    for index, value in enumerate([4500.0] * 4 + [1000.0] * 4):
        monitor.record(key, value, now=float(index))
    assert [event for _, event, _ in emitted] == ["polish.ttft_window_slow"]
    assert emitted[0][2]["sample_count"] == 8
    assert emitted[0][2]["slow_fraction"] == 0.5

    for index in range(8, 20):
        monitor.record(key, 1000.0, now=float(index))
    assert [event for _, event, _ in emitted] == [
        "polish.ttft_window_slow",
        "polish.ttft_window_recovered",
    ]
    assert emitted[-1][2]["sample_count"] == 12
    assert emitted[-1][2]["slow_fraction"] <= 0.2


def test_window_expires_and_is_separate_per_model(monkeypatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(
        ttft_monitor,
        "log_event",
        lambda _logger, _level, event, _message, **_fields: (
            events.append(event) or event
        ),
    )
    monkeypatch.setattr(ttft_monitor, "gui_log_event", lambda *_args, **_kw: None)
    monitor = PolishTtftMonitor(TtftMonitorSettings())
    first = PolishTtftKey("openai", "openai/model-a", "https://example.test")
    second = PolishTtftKey("openai", "openai/model-b", "https://example.test")

    for index in range(8):
        monitor.record(first, 4500.0, now=float(index))
        monitor.record(second, 1000.0, now=float(index))
    assert events == ["polish.ttft_window_slow"]

    monitor.record(first, 1000.0, now=1808.0)
    assert len(monitor._windows[first].samples) == 1
    assert monitor._windows[first].degraded is False
    assert events == ["polish.ttft_window_slow"]


def test_hard_warning_is_logged_each_time_and_gui_is_rate_limited(
    monkeypatch,
) -> None:
    logged: list[str] = []
    forwarded: list[bool] = []
    gui: list[str] = []

    def capture_log(_logger, _level, event, _message, **fields):
        logged.append(event)
        forwarded.append(fields.pop("forward_to_gui"))
        return event

    monkeypatch.setattr(ttft_monitor, "log_event", capture_log)
    monkeypatch.setattr(
        ttft_monitor,
        "gui_log_event",
        lambda _level, event, _message, _event_id, **_fields: gui.append(event),
    )
    monitor = PolishTtftMonitor(TtftMonitorSettings())
    key = PolishTtftKey("openai", "openai/model-a", "https://example.test")

    for now in (0.0, 100.0, 601.0):
        monitor.hard_limit_reached(key, elapsed_ms=5000.0, now=now)
    assert logged == ["polish.ttft_hard_limit_reached"] * 3
    assert forwarded == [False] * 3
    assert gui == ["polish.ttft_hard_limit_reached"] * 2


def test_invalid_monitor_settings_fall_back_to_defaults(monkeypatch) -> None:
    monkeypatch.setattr(ttft_monitor, "log_event", lambda *_args, **_kw: "event")
    assert (
        TtftMonitorSettings.from_config({"ttft_monitor": {"slow_threshold_ms": 6000}})
        == TtftMonitorSettings()
    )


def test_live_warning_fires_before_first_text(monkeypatch) -> None:
    events: list[str] = []
    visible_text: list[str] = []
    warning = asyncio.Event()
    release = asyncio.Event()

    def record_event(_logger, _level, event, _message, **_fields):
        events.append(event)
        if event == "polish.ttft_hard_limit_reached":
            warning.set()
        return event

    delay_after_text = False

    class FakeProvider:
        async def complete(self, _request, *, on_text=None, **_kwargs):
            await release.wait()
            assert on_text is not None
            await on_text("完成")
            if delay_after_text:
                await asyncio.sleep(0.06)
            return PolishCompletionResult("完成", 200)

    async def fake_get_provider(_config):
        return FakeProvider()

    async def no_preferences(**_kwargs):
        return None

    settings = {
        "enabled": True,
        "hard_limit_ms": 30,
        "slow_threshold_ms": 20,
        "window_size": 1,
        "window_seconds": 60,
        "min_samples": 1,
        "warning_fraction": 0.4,
        "recovery_fraction": 0.2,
    }
    context = PolishRequestContext(
        cfg={"enabled": True, "ttft_monitor": settings},
        provider_name="openai",
        provider_options={"reuse_client": True},
        base_url="https://example.test",
        api_key="test-key",
        model="openai/test-model",
        timeout_s=5,
        temperature=0,
        max_output_tokens=100,
        prompt="校对",
        session_constraint="",
        captured_textbox_context=None,
        textbox_context=None,
        textbox_context_has_position=False,
        active_textbox_state=None,
        vision_context=None,
        history=[],
        asr_history=[],
        lexicon_message=None,
        prepared_at=time.time(),
        timing={},
    )
    monkeypatch.setattr(llm_polish, "should_polish_text", lambda _text: True)
    monkeypatch.setattr(llm_polish, "get_polish_model_name", lambda: context.model)
    monkeypatch.setattr(
        "src.polish.config_cache.get_polish_config", lambda: context.cfg
    )
    monkeypatch.setattr(foreground, "get_polish_provider", fake_get_provider)
    monkeypatch.setattr(ttft_monitor, "_active_monitor", None)
    monkeypatch.setattr(
        "src.personalization.retrieval.retrieve_rule_message",
        no_preferences,
    )
    monkeypatch.setattr(ttft_monitor, "log_event", record_event)
    monkeypatch.setattr(ttft_monitor, "gui_log_event", lambda *_args, **_kw: None)

    async def exercise() -> None:
        nonlocal delay_after_text
        request = asyncio.create_task(
            llm_polish.polish_text(
                "原文",
                prepared_context=context,
                on_text=visible_text.append,
            )
        )
        await asyncio.wait_for(warning.wait(), timeout=3)
        assert "polish.ttft_hard_limit_reached" in events
        assert visible_text == []
        release.set()
        assert await request == "完成"
        assert visible_text == ["完成"]
        assert events.count("polish.ttft_hard_limit_reached") == 1
        assert "polish.ttft_window_slow" in events

        delay_after_text = True
        assert (
            await llm_polish.polish_text(
                "原文", prepared_context=context, on_text=visible_text.append
            )
            == "完成"
        )
        assert events.count("polish.ttft_hard_limit_reached") == 1

    asyncio.run(exercise())
