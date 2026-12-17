"""Shared last-known-good settings for polish requests and committed history."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

import yaml

from src.infra.runtime_logging import log_event, log_exception

_LOGGER = logging.getLogger("capswriter.polish.llm")


def _get_root_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


def get_polish_config_path() -> Path:
    return _get_root_dir() / "config" / "polish" / "polish.yaml"


_polish_config_cache: dict[str, Any] = {}
_polish_config_mtime: float | None = None
_polish_config_has_last_known_good = False
_polish_config_degraded = False


def _report_config_failure(exc: BaseException, config_path: Path) -> None:
    global _polish_config_degraded
    if _polish_config_degraded:
        return
    _polish_config_degraded = True
    log_exception(
        _LOGGER,
        "WARNING",
        "polish.config_reload_failed",
        "润色配置加载失败，保留最近一次有效配置",
        exc,
        config_file=config_path.name,
        has_last_known_good=_polish_config_has_last_known_good,
    )


def _report_config_recovered() -> None:
    global _polish_config_degraded
    if not _polish_config_degraded:
        return
    _polish_config_degraded = False
    log_event(
        _LOGGER,
        "INFO",
        "polish.config_reload_recovered",
        "润色配置已恢复加载",
    )


def _load_polish_config() -> dict:
    config_path = get_polish_config_path()
    global _polish_config_cache, _polish_config_mtime
    global _polish_config_has_last_known_good

    try:
        mtime = config_path.stat().st_mtime
    except Exception as exc:
        _report_config_failure(exc, config_path)
        return _polish_config_cache if _polish_config_has_last_known_good else {}

    if _polish_config_mtime == mtime:
        return _polish_config_cache

    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        _report_config_failure(exc, config_path)
        return _polish_config_cache if _polish_config_has_last_known_good else {}
    if not isinstance(data, dict):
        _report_config_failure(
            ValueError("polish config root must be a mapping"), config_path
        )
        return _polish_config_cache if _polish_config_has_last_known_good else {}

    _polish_config_cache = data
    _polish_config_mtime = mtime
    _polish_config_has_last_known_good = True
    _report_config_recovered()
    return _polish_config_cache


def get_polish_config() -> dict:
    return _load_polish_config()


def reload_polish_config() -> bool:
    global _polish_config_mtime
    _polish_config_mtime = None
    get_polish_config()
    return not _polish_config_degraded
