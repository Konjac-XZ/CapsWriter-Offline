"""Persistent per-day input statistics for text successfully sent to apps."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
from datetime import date
from pathlib import Path
from typing import NamedTuple, Protocol

from src.infra.runtime_logging import application_data_directory, log_exception
from src.infra import state_db
from src.infra.text_count import count_input_units


STATE_DIRECTORY_NAME = "State"
STATE_FILE_NAME = "daily_input.json"
_LOGGER = logging.getLogger("capswriter.usage")


class DailyInputUsage(NamedTuple):
    character_count: int = 0
    audio_duration_seconds: float = 0.0
    submitted_audio_duration_seconds: float = 0.0
    delivery_count: int = 0


_last_known_usage: dict[str, DailyInputUsage] = {}
_usage_lock = threading.Lock()


def _remember_usage(day: str, usage: DailyInputUsage) -> None:
    with _usage_lock:
        _last_known_usage[day] = usage


def _last_usage(day: str) -> DailyInputUsage | None:
    with _usage_lock:
        return _last_known_usage.get(day)


def _usage_from_row(row: sqlite3.Row | None) -> DailyInputUsage:
    if row is None:
        return DailyInputUsage()
    return DailyInputUsage(
        max(0, int(row["character_count"])),
        max(0.0, float(row["audio_duration_seconds"])),
        max(0.0, float(row["submitted_audio_duration_seconds"])),
        max(0, int(row["delivery_count"])),
    )


class InfoLogger(Protocol):
    def info(self, message: str, *args: object) -> None: ...


def state_file_path() -> Path:
    """Return the daily input state path without creating it."""
    return application_data_directory() / STATE_DIRECTORY_NAME / STATE_FILE_NAME


def _read_state(path: Path) -> dict[str, int | str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _migrate_legacy_daily_input() -> None:
    if state_db.migration_completed("daily_input_json"):
        return
    path = state_file_path()
    state = _read_state(path)
    day = state.get("date")
    if isinstance(day, str):
        try:
            character_count = max(0, int(state.get("character_count", 0)))
            last_logged_count = max(0, int(state.get("last_logged_count", 0)))
        except (TypeError, ValueError):
            character_count = 0
            last_logged_count = 0
        with state_db.connection() as database:
            database.execute(
                "INSERT OR IGNORE INTO daily_input_stats"
                "(day, character_count, last_logged_count, updated_at) "
                "VALUES(?, ?, ?, ?)",
                (day, character_count, last_logged_count, time.time()),
            )
            database.commit()
    state_db.mark_migration_completed("daily_input_json")
    if path.exists() and isinstance(day, str):
        backup = path.with_suffix(f"{path.suffix}.migrated.bak")
        try:
            if not backup.exists():
                path.replace(backup)
        except OSError:
            pass


def get_today_input_usage(*, today: date | None = None) -> DailyInputUsage | None:
    """Return the totals for successful deliveries on the local calendar day."""
    current_day = (today or date.today()).isoformat()
    try:
        _migrate_legacy_daily_input()
        with state_db.connection() as database:
            row = database.execute(
                "SELECT character_count, audio_duration_seconds, "
                "submitted_audio_duration_seconds, delivery_count "
                "FROM daily_input_stats WHERE day = ?",
                (current_day,),
            ).fetchone()
        usage = _usage_from_row(row)
        _remember_usage(current_day, usage)
        return usage
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        fallback = _last_usage(current_day)
        log_exception(
            _LOGGER,
            "WARNING",
            "stats.read_failed",
            "读取今日输入统计失败，保留最近已知计数",
            exc,
            day=current_day,
            last_known_count=fallback.character_count if fallback else None,
        )
        return fallback


def get_today_input_stats(*, today: date | None = None) -> tuple[int, float] | None:
    """Return today's delivered input count and original audio duration."""
    stats = get_today_input_usage(today=today)
    return (stats[0], stats[1]) if stats is not None else None


def get_today_input_count(*, today: date | None = None) -> int | None:
    stats = get_today_input_stats(today=today)
    return stats[0] if stats is not None else None


def record_input_characters(
    text: str,
    *,
    audio_duration_seconds: float = 0.0,
    submitted_audio_duration_seconds: float | None = None,
    log_interval: int = 1000,
    today: date | None = None,
    logger: InfoLogger | None = None,
) -> int | None:
    """Add CJK characters/word groups and log each crossed interval.

    Existing stored totals retain their historical counting convention.
    """
    added_count = count_input_units(text)
    if not text:
        return get_today_input_count(today=today)

    current_date = today or date.today()
    current_day = current_date.isoformat()
    added_duration = (
        float(audio_duration_seconds)
        if math.isfinite(audio_duration_seconds) and audio_duration_seconds > 0
        else 0.0
    )
    submitted_duration = (
        audio_duration_seconds
        if submitted_audio_duration_seconds is None
        else submitted_audio_duration_seconds
    )
    added_submitted_duration = (
        float(submitted_duration)
        if math.isfinite(submitted_duration) and submitted_duration > 0
        else 0.0
    )
    previous = _last_usage(current_day)
    try:
        _migrate_legacy_daily_input()
        interval = max(1, int(log_interval))
        with state_db.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute(
                "SELECT character_count, last_logged_count, audio_duration_seconds, "
                "submitted_audio_duration_seconds, delivery_count "
                "FROM daily_input_stats "
                "WHERE day = ?",
                (current_day,),
            ).fetchone()
            previous = _usage_from_row(row)
            previous_logged_count = (
                int(row["last_logged_count"]) if row is not None else 0
            )
            count = previous.character_count + added_count
            usage = DailyInputUsage(
                count,
                previous.audio_duration_seconds + added_duration,
                previous.submitted_audio_duration_seconds + added_submitted_duration,
                previous.delivery_count + 1,
            )
            last_logged_count = (count // interval) * interval
            database.execute(
                "INSERT INTO daily_input_stats"
                "(day, character_count, last_logged_count, "
                "audio_duration_seconds, submitted_audio_duration_seconds, "
                "delivery_count, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET "
                "delivery_count=excluded.delivery_count, "
                "character_count=excluded.character_count, "
                "last_logged_count=excluded.last_logged_count, "
                "audio_duration_seconds=excluded.audio_duration_seconds, "
                "submitted_audio_duration_seconds=excluded.submitted_audio_duration_seconds, "
                "updated_at=excluded.updated_at",
                (
                    current_day,
                    count,
                    max(previous_logged_count, last_logged_count),
                    usage.audio_duration_seconds,
                    usage.submitted_audio_duration_seconds,
                    usage.delivery_count,
                    time.time(),
                ),
            )
            database.commit()
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        fallback_count = previous.character_count if previous else None
        log_exception(
            _LOGGER,
            "WARNING",
            "stats.persist_failed",
            "保存今日输入统计失败，保留最近已知计数",
            exc,
            day=current_day,
            attempted_add=added_count,
            last_known_count=fallback_count,
        )
        return fallback_count

    _remember_usage(current_day, usage)

    if last_logged_count > previous_logged_count:
        event_logger = logger or logging.getLogger("capswriter.usage")
        for milestone in range(
            ((previous_logged_count // interval) + 1) * interval,
            last_logged_count + 1,
            interval,
        ):
            event_logger.info("今日累计输入达到 %d 字", milestone)
    return count
