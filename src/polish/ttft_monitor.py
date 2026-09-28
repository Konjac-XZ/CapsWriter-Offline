"""Warn about slow first useful text from foreground polish requests."""

from __future__ import annotations

import logging
import math
import statistics
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from src.infra.gui_output import gui_log_event
from src.infra.runtime_logging import log_event

_LOGGER = logging.getLogger("capswriter.polish.ttft")
_GUI_HARD_WARNING_COOLDOWN_SECONDS = 600.0


@dataclass(frozen=True, slots=True)
class TtftMonitorSettings:
    enabled: bool = True
    hard_limit_ms: float = 5000.0
    slow_threshold_ms: float = 4000.0
    window_size: int = 12
    window_seconds: float = 1800.0
    min_samples: int = 8
    warning_fraction: float = 0.4
    recovery_fraction: float = 0.2

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any]) -> TtftMonitorSettings:
        raw = cfg.get("ttft_monitor")
        if not isinstance(raw, Mapping):
            return cls()
        try:
            settings = cls(
                enabled=raw.get("enabled", True),
                hard_limit_ms=float(raw.get("hard_limit_ms", 5000.0)),
                slow_threshold_ms=float(raw.get("slow_threshold_ms", 4000.0)),
                window_size=int(raw.get("window_size", 12)),
                window_seconds=float(raw.get("window_seconds", 1800.0)),
                min_samples=int(raw.get("min_samples", 8)),
                warning_fraction=float(raw.get("warning_fraction", 0.4)),
                recovery_fraction=float(raw.get("recovery_fraction", 0.2)),
            )
            if (
                not isinstance(settings.enabled, bool)
                or not math.isfinite(settings.hard_limit_ms)
                or not 0 < settings.slow_threshold_ms < settings.hard_limit_ms
                or not math.isfinite(settings.slow_threshold_ms)
                or not math.isfinite(settings.window_seconds)
                or settings.window_seconds <= 0
                or settings.window_size < 1
                or not 1 <= settings.min_samples <= settings.window_size
                or not 0 < settings.warning_fraction <= 1
                or not 0 <= settings.recovery_fraction < settings.warning_fraction
            ):
                raise ValueError("invalid polish TTFT monitor settings")
        except (TypeError, ValueError, OverflowError) as exc:
            log_event(
                _LOGGER,
                "WARNING",
                "polish.ttft_monitor_config_invalid",
                "润色 TTFT 监控配置无效，使用默认值",
                error_type=type(exc).__name__,
            )
            return cls()
        return settings


@dataclass(frozen=True, slots=True)
class PolishTtftKey:
    provider: str
    model: str
    endpoint: str


@dataclass(slots=True)
class _WindowState:
    samples: deque[tuple[float, float]] = field(default_factory=deque)
    degraded: bool = False
    last_gui_hard_warning_at: float | None = None


class PolishTtftMonitor:
    def __init__(self, settings: TtftMonitorSettings) -> None:
        self.settings = settings
        self._windows: dict[PolishTtftKey, _WindowState] = {}

    def hard_limit_reached(
        self,
        key: PolishTtftKey,
        *,
        elapsed_ms: float,
        task_id: str | None = None,
        now: float | None = None,
    ) -> None:
        now = time.monotonic() if now is None else now
        state = self._windows.setdefault(key, _WindowState())
        fields = {
            "provider": key.provider,
            "model": key.model,
            "task_id": task_id,
            "elapsed_ms": round(elapsed_ms, 1),
            "hard_limit_ms": self.settings.hard_limit_ms,
        }
        message = f"润色首字等待已达 {self.settings.hard_limit_ms / 1000:g} 秒"
        event_id = log_event(
            _LOGGER,
            "WARNING",
            "polish.ttft_hard_limit_reached",
            message,
            forward_to_gui=False,
            **fields,
        )
        if (
            state.last_gui_hard_warning_at is None
            or now - state.last_gui_hard_warning_at
            >= _GUI_HARD_WARNING_COOLDOWN_SECONDS
        ):
            state.last_gui_hard_warning_at = now
            gui_log_event(
                "WARNING", "polish.ttft_hard_limit_reached", message, event_id, **fields
            )

    def record(
        self,
        key: PolishTtftKey,
        ttft_ms: float,
        *,
        task_id: str | None = None,
        now: float | None = None,
    ) -> None:
        if not math.isfinite(ttft_ms) or ttft_ms < 0:
            return
        now = time.monotonic() if now is None else now
        state = self._windows.setdefault(key, _WindowState())
        cutoff = now - self.settings.window_seconds
        while state.samples and state.samples[0][0] < cutoff:
            state.samples.popleft()
        state.samples.append((now, ttft_ms))
        while len(state.samples) > self.settings.window_size:
            state.samples.popleft()
        if len(state.samples) < self.settings.min_samples:
            state.degraded = False
            return

        values = [sample for _, sample in state.samples]
        slow_count = sum(value >= self.settings.slow_threshold_ms for value in values)
        slow_fraction = slow_count / len(values)
        degraded = state.degraded
        if not degraded and slow_fraction >= self.settings.warning_fraction:
            state.degraded = True
            level, event = "WARNING", "polish.ttft_window_slow"
            message = "最近润色首字响应偏慢"
        elif degraded and slow_fraction <= self.settings.recovery_fraction:
            state.degraded = False
            level, event = "INFO", "polish.ttft_window_recovered"
            message = "最近润色首字响应已恢复"
        else:
            return
        fields = {
            "provider": key.provider,
            "model": key.model,
            "task_id": task_id,
            "latest_ttft_ms": round(ttft_ms, 1),
            "median_ttft_ms": round(statistics.median(values), 1),
            "sample_count": len(values),
            "slow_count": slow_count,
            "slow_fraction": round(slow_fraction, 3),
            "slow_threshold_ms": self.settings.slow_threshold_ms,
            "window_seconds": self.settings.window_seconds,
        }
        event_id = log_event(
            _LOGGER, level, event, message, forward_to_gui=False, **fields
        )
        gui_log_event(level, event, message, event_id, **fields)


_active_monitor: PolishTtftMonitor | None = None


def get_ttft_monitor(settings: TtftMonitorSettings) -> PolishTtftMonitor:
    """Replace the in-memory window when monitor settings change."""
    global _active_monitor
    if _active_monitor is None or _active_monitor.settings != settings:
        _active_monitor = PolishTtftMonitor(settings)
    return _active_monitor
