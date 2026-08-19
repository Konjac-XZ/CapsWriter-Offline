"""Durable storage for the recent text successfully sent to applications."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from src.infra.runtime_logging import application_data_directory, log_exception
from src.infra import state_db


STATE_DIRECTORY_NAME = "State"
STATE_FILE_NAME = "finalized_history.json"
STATE_VERSION = 3
MAX_STORED_ITEMS = 100
_LOGGER = logging.getLogger("capswriter.history")


def history_file_path() -> Path:
    """Return the per-user history path without creating it."""
    return application_data_directory() / STATE_DIRECTORY_NAME / STATE_FILE_NAME


@dataclass(slots=True)
class FinalizedHistoryItem:
    original_text: str
    current_text: str
    asr_text: str = ""
    polish_textbox_context: str | None = None
    polish_history_context: tuple[str, ...] = ()
    session_id: str | None = None
    tracking_status: str = "unchanged"
    committed_at: float = 0.0
    modified_at: float | None = None


def _safe_timestamp(value: object) -> float:
    if not isinstance(value, (int, float, str)):
        return 0.0
    try:
        return float(value)
    except ValueError:
        return 0.0


def load_finalized_history() -> list[FinalizedHistoryItem]:
    """Load a bounded SQLite history snapshot after one-time JSON migration."""
    try:
        _migrate_legacy_history()
        with state_db.connection() as database:
            rows = database.execute(
                "SELECT session_id, asr_text, polish_textbox_context, "
                "polish_history_context_json, original_text, current_text, "
                "tracking_status, committed_at, modified_at "
                "FROM finalized_history "
                "ORDER BY sequence DESC LIMIT ?",
                (MAX_STORED_ITEMS,),
            ).fetchall()
    except (OSError, sqlite3.Error) as exc:
        log_exception(
            _LOGGER,
            "WARNING",
            "history.load_failed",
            "读取最终文本历史失败，使用空快照",
            exc,
        )
        return []
    return [
        FinalizedHistoryItem(
            original_text=row["original_text"],
            current_text=row["current_text"],
            asr_text=row["asr_text"],
            polish_textbox_context=row["polish_textbox_context"],
            polish_history_context=_decode_history_context(
                row["polish_history_context_json"]
            ),
            session_id=row["session_id"],
            tracking_status=row["tracking_status"],
            committed_at=row["committed_at"],
            modified_at=row["modified_at"],
        )
        for row in reversed(rows)
    ]


def _load_legacy_items() -> list[FinalizedHistoryItem]:
    try:
        payload: Any = json.loads(history_file_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    if not isinstance(payload, dict) or payload.get("version") not in {1, 2, 3}:
        return []
    items = payload.get("items")
    if not isinstance(items, list):
        return []
    normalized: list[FinalizedHistoryItem] = []
    for item in items:
        if isinstance(item, str) and item.strip():
            text = item.strip()
            normalized.append(FinalizedHistoryItem(text, text, asr_text=text))
            continue
        if not isinstance(item, dict):
            continue
        original = item.get("original_text")
        current = item.get("current_text")
        if not isinstance(original, str) or not original.strip():
            continue
        if not isinstance(current, str):
            continue
        asr_text = item.get("asr_text")
        polish_textbox_context = item.get("polish_textbox_context")
        polish_history_context = item.get("polish_history_context")
        session_id = item.get("session_id")
        tracking_status = item.get("tracking_status")
        if not isinstance(tracking_status, str) or tracking_status not in {
            "unchanged",
            "edited",
            "deleted",
        }:
            tracking_status = "unchanged"
        normalized.append(
            FinalizedHistoryItem(
                original_text=original.strip(),
                current_text=current.strip(),
                asr_text=asr_text.strip()
                if isinstance(asr_text, str)
                else original.strip(),
                polish_textbox_context=(
                    polish_textbox_context
                    if isinstance(polish_textbox_context, str)
                    and polish_textbox_context.strip()
                    else None
                ),
                polish_history_context=_normalize_history_context(
                    polish_history_context
                ),
                session_id=session_id if isinstance(session_id, str) else None,
                tracking_status=tracking_status,
                committed_at=_safe_timestamp(item.get("committed_at")),
                modified_at=(
                    float(item["modified_at"])
                    if isinstance(item.get("modified_at"), (int, float))
                    else None
                ),
            )
        )
    return normalized[-MAX_STORED_ITEMS:]


def _migrate_legacy_history() -> None:
    if state_db.migration_completed("finalized_history_json"):
        return
    legacy_path = history_file_path()
    items = _load_legacy_items()
    if items:
        _replace_history(items)
    state_db.mark_migration_completed("finalized_history_json")
    if legacy_path.exists() and items:
        backup = legacy_path.with_suffix(f"{legacy_path.suffix}.migrated.bak")
        try:
            if not backup.exists():
                legacy_path.replace(backup)
        except OSError:
            pass


def save_finalized_history(items: Sequence[FinalizedHistoryItem | str]) -> bool:
    """Atomically persist a bounded history snapshot.

    Persistence is best-effort: recognition and text output must keep working if
    the per-user state directory is temporarily unavailable.
    """
    normalized_items = [
        item
        if isinstance(item, FinalizedHistoryItem)
        else FinalizedHistoryItem(
            str(item).strip(),
            str(item).strip(),
            asr_text=str(item).strip(),
        )
        for item in items
        if isinstance(item, FinalizedHistoryItem) or str(item).strip()
    ]
    try:
        _replace_history(normalized_items[-MAX_STORED_ITEMS:])
        return True
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        log_exception(
            _LOGGER,
            "WARNING",
            "history.persist_failed",
            "保存最终文本历史失败",
            exc,
            item_count=len(normalized_items),
        )
        return False


def _replace_history(items: Sequence[FinalizedHistoryItem]) -> None:
    with state_db.connection() as database:
        database.execute("BEGIN IMMEDIATE")
        database.execute("DELETE FROM finalized_history")
        database.executemany(
            "INSERT INTO finalized_history(session_id, asr_text, "
            "polish_textbox_context, polish_history_context_json, original_text, "
            "current_text, tracking_status, committed_at, modified_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    item.session_id,
                    item.asr_text,
                    item.polish_textbox_context,
                    _encode_history_context(item.polish_history_context),
                    item.original_text,
                    item.current_text,
                    item.tracking_status,
                    item.committed_at,
                    item.modified_at,
                )
                for item in items
            ],
        )
        database.commit()


def _normalize_history_context(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(
        text for item in value if isinstance(item, str) and (text := item.strip())
    )


def _decode_history_context(value: object) -> tuple[str, ...]:
    if not isinstance(value, str) or not value.strip():
        return ()
    try:
        return _normalize_history_context(json.loads(value))
    except json.JSONDecodeError:
        return ()


def _encode_history_context(value: object) -> str | None:
    normalized = _normalize_history_context(value)
    if not normalized:
        return None
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
