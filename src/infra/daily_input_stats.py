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
from typing import Protocol

from src.infra.runtime_logging import application_data_directory, log_exception
from src.infra import state_db
from src.infra.text_count import count_input_units


STATE_DIRECTORY_NAME = "State"
STATE_FILE_NAME = "daily_input.json"
_LOGGER = logging.getLogger("capswriter.usage")
_last_known_counts: dict[str, int] = {}
_last_known_durations: dict[str, float] = {}
_last_known_submitted_durations: dict[str, float] = {}
_last_known_counts_lock = threading.Lock()


def _remember_count(day: str, count: int) -> int:
    safe_count = max(0, int(count))
    with _last_known_counts_lock:
        _last_known_counts[day] = safe_count
    return safe_count


def _last_known_count(day: str) -> int | None:
    with _last_known_counts_lock:
        return _last_known_counts.get(day)


def _remember_duration(day: str, duration: float) -> float:
    safe_duration = max(0.0, float(duration))
    with _last_known_counts_lock:
        _last_known_durations[day] = safe_duration
    return safe_duration


def _last_known_duration(day: str) -> float | None:
    with _last_known_counts_lock:
        return _last_known_durations.get(day)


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


def _state_for_today(path: Path, today: date) -> dict[str, int | str]:
    state = _read_state(path)
    if state.get("date") != today.isoformat():
        return {"date": today.isoformat(), "character_count": 0, "last_logged_count": 0}
    try:
        character_count = max(0, int(state.get("character_count", 0)))
        last_logged_count = max(0, int(state.get("last_logged_count", 0)))
    except (TypeError, ValueError):
        character_count = 0
        last_logged_count = 0
    return {
        "date": today.isoformat(),
        "character_count": character_count,
        "last_logged_count": last_logged_count,
    }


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


def get_today_input_usage(
    *, today: date | None = None
) -> tuple[int, float, float] | None:
    """Return today's delivered input count, original and submitted durations."""
    current_day = (today or date.today()).isoformat()
    try:
        _migrate_legacy_daily_input()
        with state_db.connection() as database:
            row = database.execute(
                "SELECT character_count, audio_duration_seconds, "
                "submitted_audio_duration_seconds "
                "FROM daily_input_stats WHERE day = ?",
                (current_day,),
            ).fetchone()
        count = _remember_count(
            current_day,
            int(row["character_count"]) if row is not None else 0,
        )
        duration = _remember_duration(
            current_day,
            float(row["audio_duration_seconds"]) if row is not None else 0.0,
        )
        submitted_duration = (
            float(row["submitted_audio_duration_seconds"]) if row is not None else 0.0
        )
        with _last_known_counts_lock:
            _last_known_submitted_durations[current_day] = submitted_duration
        return count, duration, submitted_duration
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        fallback_count = _last_known_count(current_day)
        fallback_duration = _last_known_duration(current_day)
        with _last_known_counts_lock:
            fallback_submitted = _last_known_submitted_durations.get(current_day)
        log_exception(
            _LOGGER,
            "WARNING",
            "stats.read_failed",
            "读取今日输入统计失败，保留最近已知计数",
            exc,
            day=current_day,
            last_known_count=fallback_count,
        )
        if (
            fallback_count is None
            or fallback_duration is None
            or fallback_submitted is None
        ):
            return None
        return fallback_count, fallback_duration, fallback_submitted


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
    fallback_count = _last_known_count(current_day)
    try:
        _migrate_legacy_daily_input()
        interval = max(1, int(log_interval))
        with state_db.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute(
                "SELECT character_count, last_logged_count, audio_duration_seconds, "
                "submitted_audio_duration_seconds "
                "FROM daily_input_stats "
                "WHERE day = ?",
                (current_day,),
            ).fetchone()
            previous_count = int(row["character_count"]) if row is not None else 0
            fallback_count = previous_count
            previous_logged_count = (
                int(row["last_logged_count"]) if row is not None else 0
            )
            previous_duration = (
                float(row["audio_duration_seconds"]) if row is not None else 0.0
            )
            count = previous_count + added_count
            duration = previous_duration + added_duration
            submitted_duration = (
                float(row["submitted_audio_duration_seconds"])
                if row is not None
                else 0.0
            ) + added_submitted_duration
            last_logged_count = (count // interval) * interval
            database.execute(
                "INSERT INTO daily_input_stats"
                "(day, character_count, last_logged_count, "
                "audio_duration_seconds, submitted_audio_duration_seconds, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET "
                "character_count=excluded.character_count, "
                "last_logged_count=excluded.last_logged_count, "
                "audio_duration_seconds=excluded.audio_duration_seconds, "
                "submitted_audio_duration_seconds=excluded.submitted_audio_duration_seconds, "
                "updated_at=excluded.updated_at",
                (
                    current_day,
                    count,
                    max(previous_logged_count, last_logged_count),
                    duration,
                    submitted_duration,
                    time.time(),
                ),
            )
            database.commit()
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        if fallback_count is not None:
            fallback_count = _remember_count(current_day, fallback_count)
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

    _remember_count(current_day, count)
    _remember_duration(current_day, duration)
    with _last_known_counts_lock:
        _last_known_submitted_durations[current_day] = submitted_duration

    if last_logged_count > previous_logged_count:
        event_logger = logger or logging.getLogger("capswriter.usage")
        for milestone in range(
            ((previous_logged_count // interval) + 1) * interval,
            last_logged_count + 1,
            interval,
        ):
            event_logger.info("今日累计输入达到 %d 字", milestone)
    return count
